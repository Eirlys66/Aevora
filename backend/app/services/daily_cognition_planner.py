"""月度认知整理：模型规划层。

把「已经在批里的条目」交给模型，换回一张动作表；再按动作补正文。
确定性的事（封批、执行、计数）全在 ``daily_cognition_review``，这里只做两件：

* **一次规划**：全部条目一次送进去，输出动作表。不逐条调，省调用也省上下文。
* **按动作补正文**：只有 merge / promote 需要新正文，各自单独一次调用。
  正文必须在 ``apply_batch`` 之前全部备齐——执行阶段只做确定性写入，
  不在写入过程中再调模型。

输入上限来自模型档案的 ``max_input_tokens``，保守折算后供字符规划使用：开批时的预算已按它留了
余量，这里再实测一次 prompt 长度，超了就压正文；压到下限仍超，整批作废
（保留证据），不偷偷截断条目。
"""

from __future__ import annotations

from . import daily_persona_activity as activity_gate
from . import memory_prompts

from . import token_count

from ..model_profiles import character_capacity

import json
import logging
import re
import threading
import urllib.error
import urllib.request
from typing import Any

from ..config import Settings
from ..db import connect
from ..errors import Conflict, InvalidRequest, ServiceUnavailable
from ..model_profiles import get_chat_profile
from . import daily_self_awareness
from . import daily_background_settings, daily_cognition_context
from . import daily_cognition_review as review

log = logging.getLogger(__name__)

ROLE = "cognition_processing"
PROMPT_VERSION = "cognition-review-v3"

_SYSTEM_PROMPT = memory_prompts.builtin('cognition_plan').render()

_FILL_PROMPT = memory_prompts.builtin('cognition_body').render()

_JSON_FENCE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)
_MIN_BODY_CHARS = 200
_PROMPT_RESERVE_CHARS = 2000


# ── 模型调用 ──────────────────────────────────────────────────────


def _request(profile: dict[str, Any], messages: list[dict[str, Any]], *,
             timeout: int = 120) -> str:
    base = str(profile["base_url"]).rstrip("/")
    endpoint = base if base.endswith("/chat/completions") else base + "/chat/completions"
    from .model_reasoning import request_options
    from . import model_sampling
    sampling = model_sampling.request_options(profile, background=True)
    payload = json.dumps(
        {"model": profile["model"], "messages": messages, "stream": False, **request_options(profile, background=True), **sampling},
        ensure_ascii=False,
    ).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if profile.get("api_key"):
        headers["Authorization"] = f"Bearer {profile['api_key']}"
    request = urllib.request.Request(endpoint, data=payload, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
            try:
                token_count.calibrate(messages, None, (data.get("usage") or {}).get("prompt_tokens"))
            except OSError:
                pass  # 校准存储失败不丢弃已经收到的模型响应。
    except urllib.error.HTTPError as exc:
        if exc.code in {400, 422} and "temperature" in sampling and "temperature" in exc.read(8192).decode(errors="replace").lower():
            raise ServiceUnavailable(model_sampling.TEMPERATURE_REJECTED) from None
        raise ServiceUnavailable(f"认知整理模型返回 HTTP {exc.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ServiceUnavailable("无法连接认知整理模型或请求超时") from None
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ServiceUnavailable("认知整理模型返回了无效响应") from None
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ServiceUnavailable("认知整理模型响应里没有可读文本") from None
    if not isinstance(content, str) or not content.strip():
        raise ServiceUnavailable("认知整理模型返回空正文")
    return content.strip()


def _extract_json(text: str) -> dict[str, Any]:
    fenced = _JSON_FENCE.search(text)
    raw = fenced.group(1) if fenced else text
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        raise ServiceUnavailable("认知整理模型没有返回 JSON")
    try:
        value = json.loads(raw[start:end + 1])
    except json.JSONDecodeError as exc:
        raise ServiceUnavailable("认知整理模型返回的 JSON 无法解析") from exc
    if not isinstance(value, dict):
        raise ServiceUnavailable("认知整理模型返回的 JSON 不是对象")
    return value


# ── 批次内容 ──────────────────────────────────────────────────────


def batch_entries(settings: Settings, run_id: str) -> list[dict[str, Any]]:
    """本批条目：id、标题、正文、组号。组从当前连线表算，只作提示用。"""
    conn = connect(settings.db_path)
    try:
        run = conn.execute(
            "SELECT persona_id FROM daily_cognition_review_runs WHERE id=?", (run_id,)
        ).fetchone()
        if run is None:
            raise Conflict("整理批次不存在")
        persona_id = str(run["persona_id"])
        rows = [dict(row) for row in conn.execute(
            "SELECT item.t3_id,sa.title,revision.relative_path,revision.sha256 "
            "FROM daily_cognition_review_items item "
            "JOIN daily_self_awareness sa ON sa.id=item.t3_id "
            "JOIN daily_self_awareness_revisions revision ON revision.id=sa.current_revision_id "
            "WHERE item.run_id=? ORDER BY item.id",
            (run_id,),
        ).fetchall()]
        groups, _unreadable = review._group_entries(settings, conn, persona_id)  # noqa: SLF001
    finally:
        conn.close()

    group_of: dict[str, int] = {}
    for index, group in enumerate(groups, start=1):
        for entry in group:
            group_of[str(entry["t3_id"])] = index

    result: list[dict[str, Any]] = []
    for row in rows:
        t3_id = str(row["t3_id"])
        try:
            body = daily_self_awareness._read_body(settings, row)  # noqa: SLF001
        except ServiceUnavailable:
            body = ""
        result.append({"t3_id": t3_id, "title": str(row["title"]), "body": body,
                       "group": group_of.get(t3_id, 0)})
    return result


def _entry_lines(entries: list[dict[str, Any]], body_limit: int | None = None) -> str:
    lines: list[str] = []
    for entry in entries:
        body = entry["body"] if body_limit is None else entry["body"][:body_limit]
        suffix = f"（同组 {entry['group']}）" if entry.get("group") else ""
        lines.append(f"- id={entry['t3_id']}｜{entry['title']}{suffix}\n  {body}")
    return "\n".join(lines)


def _fit_entries(entries: list[dict[str, Any]], profile: dict[str, Any], *, system_len: int | None = None) -> list[dict[str, Any]]:
    """把条目压进模型输入上限。

    先整段送；超限就把正文按比例压，压到下限仍超就抛——不静默丢条目，
    也不假装这一批能跑。
    """
    ceiling = character_capacity(profile) - _PROMPT_RESERVE_CHARS
    if ceiling <= 0:
        return entries
    base_len = len(memory_prompts.current("cognition_plan")) if system_len is None else system_len
    if base_len + len(_entry_lines(entries)) + 400 <= ceiling:
        return entries
    overhead = base_len + 400 + sum(len(entry["title"]) + 60 for entry in entries)
    share = max((ceiling - overhead) // max(len(entries), 1), _MIN_BODY_CHARS)
    fitted = [{**entry, "body": entry["body"][:share]} for entry in entries]
    if base_len + len(_entry_lines(fitted)) + 400 > ceiling:
        raise ServiceUnavailable(
            f"本批 {len(entries)} 条压到 {share} 字正文仍超模型输入上限，"
            f"批次作废；调小 AEVORA_COGNITION_BATCH_CHARS 后重跑"
        )
    return fitted


# ── 规划 ──────────────────────────────────────────────────────────


def _fill_content(profile: dict[str, Any], kind: str,
                  entries: list[dict[str, Any]], *, settings: Settings | None = None,
                  background: str = "") -> dict[str, str]:
    body_prompt = (memory_prompts.load(settings, "cognition_body") if settings is not None
                   else memory_prompts.builtin("cognition_body")).render(kind=kind)
    messages = [
        {"role": "system", "content": (background + "\n\n" if background else "") + body_prompt},
        {"role": "user", "content": _entry_lines(entries)},
    ]
    ceiling = character_capacity(profile) - _PROMPT_RESERVE_CHARS
    if ceiling > 0 and sum(len(str(m["content"])) for m in messages) > ceiling:
        raise ServiceUnavailable("认知正文生成的提示词与材料超过模型容量；请缩短整理要求或调整容量")
    memory_prompts.check_capacity(profile, messages)
    value = _extract_json(_request(profile, messages))
    title = str(value.get("title") or "").strip()
    body = str(value.get("body") or "").strip()
    if not title or not body:
        raise ServiceUnavailable(f"{kind}正文缺少标题或内容")
    return {"title": title[:120], "body": body}


def _normalize_merges(decisions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把合并声明归一成「组」：一组产出一条新条目。

    模型可能写成 A→B、A→[B,C]、A→B 且 B→C，语义没有区别——都表示"这几条讲的
    是同一件事"。按无向边取连通分量作组，组内每个成员补一条 merge 声明（环形
    指向），执行层按组造一条新条目。合并不限条数，只要多于一条就成立。

    成员若还声明 promote/sink/link，视为自相矛盾，整批作废；只声明 keep 的以
    merge 为准（合并本来就会带走它）。
    """
    edges: dict[str, set[str]] = {}
    reasons: dict[tuple[str, str], str] = {}

    def link(a: str, b: str, reason: str) -> None:
        edges.setdefault(a, set()).add(b)
        edges.setdefault(b, set()).add(a)
        reasons.setdefault(tuple(sorted((a, b))), reason)

    for item in decisions:
        if item["action"] != "merge":
            continue
        first = item["t3_id"]
        raw = item.get("target_t3_ids") or []
        if isinstance(raw, str):
            raw = [raw]
        targets = [str(target) for target in raw if str(target) and str(target) != first]
        single = str(item.get("target_t3_id") or "")
        if single and single != first and single not in targets:
            targets.append(single)
        if not targets:
            raise ServiceUnavailable(f"合并缺少有效对象：{first}")
        for second in targets:
            link(first, second, str(item.get("reason") or ""))

    if not edges:
        return list(decisions)

    parent: dict[str, str] = {}

    def find(node: str) -> str:
        parent.setdefault(node, node)
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    for first, neighbours in edges.items():
        for second in neighbours:
            left, right = find(first), find(second)
            if left != right:
                parent[right] = left

    buckets: dict[str, list[str]] = {}
    for node in edges:
        buckets.setdefault(find(node), []).append(node)
    groups = [sorted(members) for members in buckets.values() if len(members) > 1]

    merged_ids = {member for group in groups for member in group}
    kept: list[dict[str, Any]] = []
    for item in decisions:
        if item["t3_id"] in merged_ids:
            if item["action"] not in {"merge", "keep"}:
                raise ServiceUnavailable(
                    f"条目 {item['t3_id']} 既被合并又声明了 {item['action']}，无法判断"
                )
            continue
        kept.append(item)

    completed: list[dict[str, Any]] = []
    for group in groups:
        for index, member in enumerate(group):
            following = group[(index + 1) % len(group)]
            reason = reasons.get(tuple(sorted((member, following))), "")
            if not reason:
                for other in group:
                    if other != member and reasons.get(tuple(sorted((member, other)))):
                        reason = reasons[tuple(sorted((member, other)))]
                        break
            completed.append({"t3_id": member, "action": "merge",
                              "target_t3_id": following, "reason": reason})
    return kept + completed


@memory_prompts.scoped("cognition_plan")
def plan_batch(settings: Settings, run_id: str, token: str) -> dict[str, Any]:
    """规划一批：一次动作表调用 + 每个合并/升格补一次正文。"""
    profile = get_chat_profile(settings, ROLE)
    entries = batch_entries(settings, run_id)
    if not entries:
        raise InvalidRequest("本批没有可整理的条目")
    conn = connect(settings.db_path)
    try:
        run_row = conn.execute(
            "SELECT persona_id FROM daily_cognition_review_runs WHERE id=?", (run_id,)
        ).fetchone()
    finally:
        conn.close()
    background = (
        daily_cognition_context.build_background(settings, str(run_row["persona_id"]))
        if run_row is not None else ""
    )
    system_content = (background + "\n\n" if background else "") + memory_prompts.current("cognition_plan")
    fitted = _fit_entries(entries, profile, system_len=len(system_content))
    messages = [
        {"role": "system", "content": system_content},
        {"role": "user", "content": _entry_lines(fitted)},
    ]
    memory_prompts.check_capacity(profile, messages)
    value = _extract_json(_request(profile, messages))
    raw = value.get("decisions")
    if not isinstance(raw, list) or not raw:
        raise ServiceUnavailable("认知整理模型没有给出任何决策")

    by_id = {entry["t3_id"]: entry for entry in fitted}
    decisions: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise ServiceUnavailable("动作表里有非对象项")
        t3_id = str(item.get("t3_id") or "")
        if t3_id not in by_id:
            # 模型编了一个不在批里的 id：整批作废，不猜它想指谁
            raise ServiceUnavailable(f"动作表引用了不在本批的条目：{t3_id}")
        action = str(item.get("action") or "")
        target = item.get("target_t3_id")
        raw_targets = item.get("target_t3_ids") or []
        if isinstance(raw_targets, str):
            raw_targets = [raw_targets]
        decisions.append({
            "t3_id": t3_id, "action": action,
            "target_t3_id": str(target) if target else None,
            "target_t3_ids": [str(one) for one in raw_targets if str(one)],
            "reason": str(item.get("reason") or "")[:200],
        })

    declared = [item["t3_id"] for item in decisions]
    if len(set(declared)) != len(declared):
        raise ServiceUnavailable("动作表重复声明条目，请重新规划")
    decisions = _normalize_merges(decisions)
    # 模型没提到的条目按「保留不动」补齐——遗漏与显式保留一样 +1，是定好的计数
    # 口径。不能整批报错：模型偶尔漏一条就让这轮永远跑不完，而且漏掉的条目反而
    # 永远攒不到 miss、沉淀不掉，等于被"保护"起来。被 _fit_entries 裁掉的条目
    # 也在这里补上，不然执行层会因为动作表不完整而拒收。
    declared_ids = {item["t3_id"] for item in decisions}
    for entry in entries:
        if entry["t3_id"] in declared_ids:
            continue
        decisions.append({
            "t3_id": entry["t3_id"], "action": "keep", "target_t3_id": None,
            "target_t3_ids": [], "reason": "模型未提及，按保留不动处理",
        })

    # 正文按动作备齐：同一个合并组只写一次（组可能三条以上）
    contents: dict[str, dict[str, str]] = {}
    for group in review._merge_groups(decisions):
        missing = [member for member in group if member not in by_id]
        if missing:
            raise ServiceUnavailable(f"合并引用了不在本批的条目：{','.join(missing)}")
        contents[review._merge_key(group)] = _fill_content(
            profile, "合并", [by_id[member] for member in group], settings=settings, background=background,
        )
    for decision in decisions:
        if decision["action"] == "promote":
            contents[f"promote:{decision['t3_id']}"] = _fill_content(
                profile, "升格", [by_id[decision["t3_id"]]], settings=settings, background=background,
            )

    recorded = review.record_plan(settings, run_id, token, decisions)
    return {"run_id": run_id, "decisions": decisions, "contents": contents,
            "by_action": recorded["by_action"], "planned": recorded["planned"],
            "entries": len(entries), "prompt_version": PROMPT_VERSION}


# ── 一整轮 ────────────────────────────────────────────────────────


def _persona_ids(settings: Settings, persona_id: str | None) -> list[str]:
    if persona_id:
        return [persona_id]
    conn = connect(settings.db_path)
    try:
        return [str(row[0]) for row in conn.execute(
            "SELECT id FROM daily_personas ORDER BY created_at, id"
        ).fetchall()]
    finally:
        conn.close()


def run_round(
    settings: Settings, persona_id: str | None = None, *, force: bool = False,
) -> dict[str, Any]:
    """跑到没有可装的条目为止。上一批 ``done`` 之前 open_batch 会拦住下一批。"""
    if not force and not daily_background_settings.get(settings)["cognition_review_enabled"]:
        return {"enabled": False, "reason": "未启用（AEVORA_COGNITION_REVIEW=1 才跑）"}

    rounds: list[dict[str, Any]] = []
    aborted = 0
    for pid in _persona_ids(settings, persona_id):
        with activity_gate.activity(settings, pid, "review") as allowed:
            if not allowed:
                continue
            batches: list[dict[str, Any]] = []
            while True:
                opened = review.open_batch(settings, pid, force=force)
                status = str(opened.get("status") or "")
                if status != "opened":
                    batches.append({"status": status, **{
                        key: opened[key] for key in ("month", "next_due_at", "run_id") if key in opened
                    }})
                    break
                run_id, token = str(opened["run_id"]), str(opened["token"])
                applied = None
                try:
                    planned = plan_batch(settings, run_id, token)
                    applied = review.apply_batch(settings, run_id, token, planned["contents"])
                    closed = review.close_batch(
                        settings, run_id, token,
                        summary={"batch_no": opened.get("batch_no"),
                                 "by_action": planned["by_action"],
                                 "prompt_version": PROMPT_VERSION,
                                 "entries": planned["entries"],
                                 "skipped_links": applied.get("skipped_links", [])},
                    )
                except Exception as exc:  # noqa: BLE001 — 一批坏掉不能带倒其它人格
                    if applied is not None:
                        log.warning("认知整理批次 %s 已执行，等待恢复收尾：%s", run_id, exc)
                        batches.append({"status": "applied", "run_id": run_id, "reason": str(exc)})
                        break
                    aborted += 1
                    try:
                        review.abort_batch(settings, run_id, token, f"{type(exc).__name__}: {exc}")
                    except Exception:  # noqa: BLE001 — 租约过期等：批次已被别处作废
                        log.exception("认知整理批次 %s 作废时再失败", run_id)
                    log.warning("认知整理批次 %s 作废：%s", run_id, exc)
                    batches.append({"status": "aborted", "run_id": run_id, "reason": str(exc)})
                    break
                batches.append({"status": "done", "run_id": run_id,
                                "by_action": planned["by_action"], "closed": closed})
                # 不在这里停：继续让 open_batch 判定"本月候选已全部覆盖"，
                # 由它的 empty 分支封月（推进 next_due_at）。提前 break 会让
                # 状态停在本月，下一次轮询把同一批"保留不动"再送审一遍。
            rounds.append({"persona_id": pid, "batches": batches})
    return {"enabled": True, "personas": len(rounds), "aborted": aborted, "rounds": rounds}


class CognitionReviewLoop:
    """月度整理的常驻线程。到期判断在 ``open_batch`` 里，这里只负责别睡死。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.interval = max(float(settings.cognition_review_interval_seconds), 300.0)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_summary: dict[str, Any] | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="cognition-review", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=max(self.interval, 5.0))

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.last_summary = run_round(self.settings)
                if self.last_summary.get("rounds"):
                    log.info("认知整理轮次：%s", self.last_summary)
            except Exception:  # noqa: BLE001
                log.exception("认知整理轮次失败")
