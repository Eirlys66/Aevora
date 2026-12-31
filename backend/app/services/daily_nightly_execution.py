"""夜间主题巩固 · 第 2 步执行与三段式发布（Phase 2 / P2-D）。

把 ``daily_nightly_plan_items``（``planned``）里同晚同主题的计划合并后，逐主题
执行：四态覆盖核对 → 三段式摘要生成（严格引用校验）→ 三段式安全发布
（整份作废原则 + ``covered``/``absorbed``/``considered`` 三分处置）。

三段式发布（规格书 5.3.4）：
- Step A 暂存落库（``staged_artifact_json``，推进 ``artifact_ready``）；
- Step B 事务外幂等落盘（带独立 revision_id 的路径，核验 sha256）；
- Step C 短写事务正式发布（复核租约 + 基准版本 + 全部冻结材料，任一失效整份作废）。

与旧段落级 ``daily_topic_synthesis`` 分离：本模块输入是原子记忆修订，写
``daily_topic_digest_atomic_sources`` / ``daily_atomic_topic_dispositions``。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import sqlite3
import urllib.error
import urllib.request
from typing import Any

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, InvalidRequest, NotFound, ServiceUnavailable, StaleReference
from ..ids import new_id
from ..model_profiles import get_chat_profile
from . import memory_prompts
from . import token_count

log = logging.getLogger(__name__)

ROLE = "nightly_processing"

# 摘要软上限（字符）。硬上限沿用 topic_digest_body_chars。
SOFT_BODY_CHARS = 3000
# 领取计划单后的租约时长（分钟）。
LEASE_MINUTES = 30
# 单个计划单最大尝试次数（首次 1 + 重试 2 = 3）。
MAX_ATTEMPTS = 3

_VERDICTS = ("covered", "new", "conflict", "unclear")


class InvalidArtifact(ServiceUnavailable):
    """A saved plan/artifact violates the material contract; retry cannot repair it."""


def _require_refs(refs):
    if not refs:
        raise InvalidArtifact("夜间计划缺少冻结原子记忆，禁止生成或发布空材料主题")


def _validate_citations(refs, cited, *, require_citation):
    _require_refs(refs)
    allowed = {r["atomic_memory_id"] for r in refs}
    if not isinstance(cited, list) or any(not isinstance(c, str) for c in cited):
        raise ServiceUnavailable("cited_atomic_ids 必须是字符串数组")
    if len(set(cited)) != len(cited) or any(c not in allowed for c in cited):
        raise ServiceUnavailable("cited_atomic_ids 含重复或冻结集合之外的引用")
    if require_citation and not cited:
        raise ServiceUnavailable("新主题摘要必须引用至少一条冻结原子记忆，不能发布无来源占位正文")


def _base_has_sources(conn, persona_id, topic_id, revision_id):
    """A historical body alone cannot qualify a source-free placeholder as evidence."""
    return bool(revision_id and conn.execute(
        "SELECT 1 FROM daily_topic_digest_revisions r WHERE r.id=? AND r.persona_id=? "
        "AND r.topic_id=? AND (EXISTS (SELECT 1 FROM daily_topic_digest_atomic_sources s "
        "WHERE s.digest_revision_id=r.id AND s.persona_id=r.persona_id AND s.topic_id=r.topic_id))",
        (revision_id, persona_id, topic_id),
    ).fetchone())


def _raw_cosine(left: list[float], right: list[float]) -> float:
    if len(left) != len(right) or not left:
        return 0.0
    dot = sum(a * b for a, b in zip(left, right))
    ln = math.sqrt(sum(v * v for v in left))
    rn = math.sqrt(sum(v * v for v in right))
    if ln == 0 or rn == 0:
        return 0.0
    return dot / (ln * rn)


# ── 同晚同主题合并（规格书 5.3.1）─────────────────────────────────


def merge_same_topic_items(settings: Settings, run_id: str) -> dict[str, Any]:
    """同 run_id 内多条 planned 指向同一 target_topic_id → 合并到唯一执行单元。"""
    conn = connect(settings.db_path)
    try:
        rows = conn.execute(
            "SELECT id, target_topic_id, atomic_refs_json, status FROM daily_nightly_plan_items "
            "WHERE run_id=? AND status='planned' ORDER BY created_at, id",
            (run_id,),
        ).fetchall()
        by_topic: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            by_topic.setdefault(str(r["target_topic_id"]), []).append(dict(r))

        now = utcnow_iso()
        merged = 0
        with tx(conn):
            for tid, items in by_topic.items():
                if len(items) <= 1:
                    continue
                keeper = items[0]
                keeper_refs = _load_refs(keeper["atomic_refs_json"])
                for other in items[1:]:
                    other_refs = _load_refs(other["atomic_refs_json"])
                    keeper_refs = _merge_refs(keeper_refs, other_refs)
                    conn.execute(
                        "UPDATE daily_nightly_plan_items SET status='merged', "
                        "merged_into_item_id=?, updated_at=? WHERE id=?",
                        (keeper["id"], now, other["id"]),
                    )
                    merged += 1
                conn.execute(
                    "UPDATE daily_nightly_plan_items SET atomic_refs_json=?, updated_at=? WHERE id=?",
                    (json.dumps(keeper_refs, ensure_ascii=False), now, keeper["id"]),
                )
        return {"merged": merged}
    finally:
        conn.close()


def _load_refs(raw: str | None) -> list[dict[str, Any]]:
    try:
        value = json.loads(raw or "[]")
        return value if isinstance(value, list) else []
    except json.JSONDecodeError:
        return []


def _merge_refs(a: list[dict[str, Any]], b: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for ref in a + b:
        key = f"{ref.get('atomic_memory_id')}@{ref.get('revision_id')}"
        if key in seen:
            continue
        seen.add(key)
        out.append(ref)
    return out


# ── 四态覆盖核对（规格书 5.3.2）───────────────────────────────────


def check_coverage_atomic(
    settings: Settings, persona_id: str, topic_id: str, *, atomic_refs: list[dict[str, Any]],
    base_body: str,
) -> dict[str, Any]:
    """对冻结原子记忆修订跑四态核对：covered / new / conflict / unclear。

    这里只做**结构校验**：``covered`` 的依据句必须逐字出现在基准摘要正文里；
    ``conflict`` 必须有 ``conflict_kind``（correction / state_change）。
    """
    conn = connect(settings.db_path)
    try:
        results: list[dict[str, Any]] = []
        for ref in atomic_refs:
            mid = str(ref.get("atomic_memory_id"))
            rev = str(ref.get("revision_id"))
            row = conn.execute(
                "SELECT r.content, r.event_date, r.event_date_precision, "
                "       r.epistemic_status, r.importance "
                "FROM daily_atomic_memory_revisions r "
                "JOIN daily_atomic_memories m ON m.id = r.atomic_memory_id "
                "WHERE r.id=? AND r.atomic_memory_id=? AND m.persona_id=?",
                (rev, mid, persona_id),
            ).fetchone()
            content = str(row["content"]) if row else ""
            results.append({
                "atomic_memory_id": mid, "revision_id": rev, "content": content,
                "event_date": row["event_date"] if row else None,
                "event_date_precision": row["event_date_precision"] if row else "unknown",
                "epistemic_status": row["epistemic_status"] if row else "reported",
                "verdict": None, "basis": "", "conflict_kind": None, "reason": "",
            })
        # 四态判定由模型在摘要生成阶段给出；这里返回冻结材料与基准正文，供模型判定。
        return {"atomic_refs": results, "base_body": base_body}
    finally:
        conn.close()


def _normalize(text: str) -> str:
    return " ".join(str(text or "").split())


def finalize_verdicts(parsed: list[dict[str, Any]], *, base_body: str, atomic_refs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把模型返回的逐条判定收口成可落库结论（结构校验）。

    - verdict 不认识/缺失 → ``unclear``；
    - ``covered`` 没给依据或依据句不在基准正文里 → ``unclear``；
    - ``conflict`` 缺 ``conflict_kind`` 或取值非法 → ``unclear``。
    """
    by_key = {f"{r['atomic_memory_id']}@{r['revision_id']}": r for r in atomic_refs}
    out: list[dict[str, Any]] = []
    norm_base = _normalize(base_body)
    for item in parsed:
        key = f"{item.get('atomic_memory_id')}@{item.get('revision_id')}"
        ref = by_key.get(key)
        if ref is None:
            continue
        verdict = str(item.get("verdict") or "").strip().lower()
        notes: list[str] = []
        if verdict not in _VERDICTS:
            notes.append(f"取值不可用：{item.get('verdict')!r}")
            verdict = "unclear"
        basis = str(item.get("basis") or "").strip()
        conflict_kind = item.get("conflict_kind")
        if verdict == "covered":
            if not basis:
                notes.append("covered 没有给出摘要原句")
                verdict = "unclear"
            elif _normalize(basis) not in norm_base:
                notes.append("covered 的依据句不在当前摘要正文里")
                verdict = "unclear"
        elif verdict == "conflict":
            if conflict_kind not in ("correction", "state_change"):
                notes.append("conflict 缺少合法 conflict_kind")
                verdict = "unclear"
        reason = str(item.get("reason") or "").strip()
        if notes:
            reason = (reason + "；" if reason else "") + "；".join(notes)
        out.append({
            "atomic_memory_id": ref["atomic_memory_id"],
            "revision_id": ref["revision_id"],
            "verdict": verdict,
            "basis": basis[:300],
            "conflict_kind": conflict_kind if verdict == "conflict" else None,
            "reason": reason[:300],
        })
    return out


# ── 三段式摘要生成（严格引用校验）─────────────────────────────────


def _request(profile: dict[str, Any], messages: list[dict[str, Any]], *, timeout: int = 180) -> str:
    base = str(profile["base_url"]).rstrip("/")
    endpoint = base if base.endswith("/chat/completions") else base + "/chat/completions"
    from .model_reasoning import request_options
    from . import model_sampling
    payload = json.dumps({"model": profile["model"], "messages": messages, "stream": False, **request_options(profile, background=True),
                          **model_sampling.request_options(profile, background=True)},
                         ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if profile.get("api_key"):
        headers["Authorization"] = f"Bearer {profile['api_key']}"
    req = urllib.request.Request(endpoint, data=payload, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            try:
                token_count.calibrate(messages, None, (data.get("usage") or {}).get("prompt_tokens"))
            except OSError:
                pass
    except urllib.error.HTTPError as exc:
        if exc.code in {400, 422} and profile.get("temperature") is not None and "temperature" in exc.read(8192).decode(errors="replace").lower():
            raise ServiceUnavailable(model_sampling.TEMPERATURE_REJECTED) from None
        raise ServiceUnavailable(f"主题巩固模型返回 HTTP {exc.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ServiceUnavailable("无法连接主题巩固模型或请求超时") from None
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ServiceUnavailable("主题巩固模型返回无效响应") from None
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ServiceUnavailable("主题巩固模型响应没有可读文本") from None
    if not isinstance(content, str) or not content.strip():
        raise ServiceUnavailable("主题巩固模型返回空正文")
    return content.strip()


def generate_digest_body(
    settings: Settings, persona_id: str, topic_name: str, *, atomic_refs: list[dict[str, Any]],
    base_body: str, verdicts: list[dict[str, Any]],
) -> dict[str, Any]:
    """三段式摘要生成 + 严格引用校验。

    返回 ``{body, cited_atomic_ids, scope_desc, new_aliases}``。
    ``cited_atomic_ids`` 必须全部来自本次送入的冻结集合。
    """
    from . import daily_worldbook

    _require_refs(atomic_refs)
    if any(not str(r.get("content") or "").strip() for r in atomic_refs):
        raise StaleReference("冻结原子记忆正文缺失，不能生成主题摘要")
    profile = get_chat_profile(settings, ROLE)
    # 同一次 load 同时取渲染正文与修订号：发布时 prompt_version 记录的必须是
    # 本次生成实际用的提示词修订，而不是发布时刻的当前版。
    digest_prompt = memory_prompts.load(settings, "nightly_digest")
    system = digest_prompt.render()
    identity_block = daily_worldbook.render_background_identity(settings, persona_id)
    if identity_block:
        system = identity_block + "\n\n" + system
    user = json.dumps({
        "topic_name": topic_name,
        "base_body": base_body,
        "verdicts": verdicts,
        "atomic_refs": [{"atomic_memory_id": r["atomic_memory_id"], "content": r["content"],
                         "event_date": r.get("event_date"),
                         "event_date_precision": r.get("event_date_precision"),
                         "epistemic_status": r.get("epistemic_status")}
                        for r in atomic_refs],
    }, ensure_ascii=False)
    raw = _request(profile, [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ])
    parsed = _parse_json(raw)
    body = str(parsed.get("body") or "").strip()
    cited = parsed.get("cited_atomic_ids", [])
    _validate_citations(atomic_refs, cited, require_citation=not base_body.strip())
    # No adoption does not authorize rewriting the old body or metadata.
    if not cited and base_body.strip():
        body = base_body
    hard = int(settings.topic_digest_body_chars)
    if len(body) > hard:
        raise ServiceUnavailable(f"摘要正文超过硬上限 {hard} 字符")
    if not body:
        raise ServiceUnavailable("主题巩固模型返回空摘要")
    return {
        "body": body,
        "cited_atomic_ids": sorted(cited),
        "scope_desc": str(parsed.get("scope_desc") or "")[:40],
        "new_aliases": [str(a) for a in (parsed.get("new_aliases") or [])][:10],
        # 仅代表生成摘要正文用的提示词修订；不代表覆盖核对、人格背景或固定协议版本。
        "prompt_revision": digest_prompt.revision,
    }


def _parse_json(raw: str) -> dict[str, Any]:
    import re
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, re.S)
    body = m.group(1) if m else raw
    start, end = body.find("{"), body.rfind("}")
    if start < 0 or end <= start:
        raise ServiceUnavailable("主题巩固模型没有返回 JSON")
    try:
        value = json.loads(body[start:end + 1])
    except json.JSONDecodeError as exc:
        raise ServiceUnavailable("主题巩固模型返回的 JSON 无法解析") from exc
    return value if isinstance(value, dict) else {}


# ── 三段式发布（整份作废 + 三分处置）──────────────────────────────


def _digest_path(persona_id: str, topic_id: str, revision_id: str) -> str:
    return f"personas/{persona_id}/topic-digests/{topic_id}/revisions/{revision_id}.md"


def stage_artifact(
    settings: Settings, item_id: str, *, body: str, cited: list[str],
    scope_desc: str, new_aliases: list[str], verdicts: list[dict[str, Any]],
    lease_token: str | None = None, prompt_revision: str = "",
) -> dict[str, Any]:
    """Step A：暂存落库，推进 ``artifact_ready``（不落盘、不发布）。

    必须校验租约所有权：只有持有当前有效租约（``lease_token`` 与库内当前令牌
    一致且未过期）的执行者才能暂存。令牌由领取（``_claim``）产生并一路传递，
    不在此处重新读取库内令牌来认领身份。
    """
    conn = connect(settings.db_path)
    try:
        now = utcnow_iso()
        sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
        staged = {
            "body": body, "sha256": _staged_hash(sha, str(prompt_revision or "")), "cited": cited, "scope_desc": scope_desc,
            "new_aliases": new_aliases, "verdicts": verdicts,
            "prompt_revision": str(prompt_revision or ""),
        }
        with tx(conn):
            row = conn.execute(
                "SELECT status, lease_token, lease_until FROM daily_nightly_plan_items WHERE id=?",
                (item_id,),
            ).fetchone()
            if row is None:
                raise NotFound("计划单不存在")
            if row["status"] != "running":
                return {"status": "lost", "reason": "not_running"}
            # 持有令牌必须与库内当前令牌一致且未过期，否则本次暂存作废。
            if lease_token and lease_token != row["lease_token"]:
                return {"status": "lost", "reason": "lease_replaced"}
            if lease_token and _lease_expired(row["lease_until"]):
                return {"status": "lost", "reason": "lease_expired"}
            conn.execute(
                "UPDATE daily_nightly_plan_items SET status='artifact_ready', "
                "staged_artifact_json=?, updated_at=? WHERE id=?",
                (json.dumps(staged, ensure_ascii=False), now, item_id),
            )
        return {"status": "staged", "item_id": item_id, "sha256": sha}
    finally:
        conn.close()


def _staged_hash(body_sha: str, revision: str) -> str:
    # 暂存校验绑定正文和修订号，正式文件及索引仍使用纯正文哈希。
    payload = json.dumps([body_sha, revision], separators=(",", ":"))
    return "v2:" + hashlib.sha256(payload.encode("ascii")).hexdigest()


def _lease_valid(lease_token: str | None, lease_until: str | None) -> bool:
    """租约仍有效：令牌存在且未过期。"""
    if not lease_token or not lease_until:
        return False
    return lease_until > utcnow_iso()


def _lease_expired(lease_until: str | None) -> bool:
    if not lease_until:
        return True
    return lease_until <= utcnow_iso()


def publish_artifact(
    settings: Settings, item_id: str, *, run_id: str, persona_id: str,
    lease_token: str | None = None,
) -> dict[str, Any]:
    """Step B + C：落盘 → 短写事务发布（整份作废 + 三分处置 + 来源沿革）。

    ``lease_token`` 是执行者自领取（``_claim``）持有的令牌，一路传递到这里；
    落盘后复核它是否仍与库内当前令牌一致，而非重新读取库内令牌认领身份。
    """
    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            "SELECT * FROM daily_nightly_plan_items WHERE id=?", (item_id,)
        ).fetchone()
        if row is None:
            raise NotFound("计划单不存在")
        item = dict(row)
        if item["status"] != "artifact_ready":
            return {"status": "not_ready", "item_id": item_id, "state": item["status"]}
        staged = json.loads(item["staged_artifact_json"] or "{}")
        body = staged.get("body", "")
        saved_hash = staged.get("sha256", "")
        cited = staged.get("cited", [])
        scope_desc = staged.get("scope_desc", "")
        new_aliases = staged.get("new_aliases", [])
        verdicts = staged.get("verdicts", [])

        target_topic_id = str(item["target_topic_id"])
        _reject_locked_topic(conn, target_topic_id)
        refs = _load_refs(item["atomic_refs_json"])
        base_rev = item.get("base_digest_revision_id")
        # Recovery may reuse artifacts written by old code. Validate before file I/O;
        # invalid saved artifacts are terminal, rather than retried forever.
        try:
            _validate_citations(refs, cited, require_citation=item["action"] == "create_topic" or not base_rev)
            if (not isinstance(body, str) or not body.strip()
                    or len(body) > int(settings.topic_digest_body_chars)):
                raise ServiceUnavailable("暂存摘要正文为空、超限或哈希不符")
            prompt_revision = staged.get("prompt_revision")
            if prompt_revision is not None and (not isinstance(prompt_revision, str)
                                                or len(prompt_revision) > 160):
                raise ServiceUnavailable("暂存摘要的提示词修订字段无效")
            sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
            # 旧暂存只保存正文哈希，可能尚无修订号。
            if saved_hash != sha and (prompt_revision is None or
                                      saved_hash != _staged_hash(sha, prompt_revision)):
                raise ServiceUnavailable("暂存摘要正文或提示词修订哈希不符")
        except ServiceUnavailable as exc:
            raise InvalidArtifact(str(exc)) from None
        if not cited:
            # Includes recovery of old artifact_ready rows. Do not create a file,
            # revision, aliases, index job or source lineage from an uncited draft.
            _mark_no_change(settings, item_id, persona_id, verdicts, base_rev,
                            lease_token=lease_token or item.get("lease_token"), adopt_none=True)
            return {"status": "no_change", "item_id": item_id, "topic_id": target_topic_id,
                    "revision_id": base_rev, "reason": "no_material_adopted"}

        # 稳定 revision id：复用已落盘的产物路径，避免重试时反复生成新版本。
        staged_rev = staged.get("revision_id")
        if staged_rev:
            revision_id = staged_rev
        else:
            revision_id = new_id("digestrev")
            # 回写进 staged，供重试复用。
            staged["revision_id"] = revision_id
            with tx(conn):
                conn.execute(
                    "UPDATE daily_nightly_plan_items SET staged_artifact_json=? WHERE id=?",
                    (json.dumps(staged, ensure_ascii=False), item_id),
                )
        relative_path = _digest_path(persona_id, target_topic_id, revision_id)
        # 执行者持有的令牌（自领取一路传递），落盘后复核是否仍为当前令牌。
        expected_token = lease_token if lease_token else item.get("lease_token")

        from . import daily_digest_store
        from .daily_nightly_planning import _normalize_name
        # Step B：事务外幂等落盘（同一 revision_id 路径，重复写结果一致）。
        daily_digest_store._write_digest_file(settings, relative_path, body)

        # Step C：短写事务正式发布。落盘后复核租约、基准版本、冻结材料，任一失效整份作废。
        now = utcnow_iso()
        with tx(conn):
            # 复核 1：租约仍在本人手上（落盘期间可能被接管/撤销）。
            cur = conn.execute(
                "SELECT status, lease_token, lease_until FROM daily_nightly_plan_items WHERE id=?",
                (item_id,),
            ).fetchone()
            if cur is None or cur["status"] not in ("artifact_ready", "running"):
                raise Conflict("计划单状态在落盘期间被改变，本次发布作废")
            if expected_token and cur["lease_token"] != expected_token:
                raise Conflict("租约在落盘期间被替换，本次发布作废")
            if expected_token and _lease_expired(cur["lease_until"]):
                raise Conflict("租约已过期，本次发布作废")

            # 复核 2：基准版本未被人工/其他任务更新。
            if base_rev:
                _verify_base_unchanged(conn, target_topic_id, base_rev)

            # 复核 3：冻结材料全部仍有效（修订未变、人格/域/状态一致）。
            _verify_frozen(conn, persona_id, refs, target_topic_id)

            # 建主题或推进版本。
            topic = conn.execute(
                "SELECT id, name FROM daily_topics WHERE id=?", (target_topic_id,)
            ).fetchone()
            if item["action"] == "create_topic" and topic is not None:
                raise InvalidArtifact(
                    f"新建主题目标 {target_topic_id} 已存在，禁止作为新主题重复发布"
                )
            topic_title = str(topic["name"]) if topic else str(item["proposed_title"] or "主题")
            if topic is None:
                conn.execute(
                    "INSERT INTO daily_topics (id,persona_id,domain_id,name,normalized_name,"
                    "status,origin,"
                    "aliases_json,scope_desc,topic_embedding,created_at,updated_at) "
                    "VALUES (?,?,?,?,?,'active','model',?,?,?,?,?)",
                    (target_topic_id, persona_id, item["domain_id"],
                     topic_title, _normalize_name(topic_title),
                     json.dumps(new_aliases, ensure_ascii=False),
                     scope_desc, item.get("topic_embedding"), now, now),
                )
            else:
                # 别名追加去重，不覆盖旧别名；scope_desc 有值才更新。
                merged_aliases = _merge_aliases(conn, target_topic_id, new_aliases)
                if merged_aliases is not None or scope_desc:
                    fields, params = [], []
                    if merged_aliases is not None:
                        fields.append("aliases_json=?")
                        params.append(json.dumps(merged_aliases, ensure_ascii=False))
                    if scope_desc:
                        fields.append("scope_desc=?")
                        params.append(scope_desc)
                    fields.append("updated_at=?")
                    params.append(now)
                    params.append(target_topic_id)
                    conn.execute(
                        f"UPDATE daily_topics SET {', '.join(fields)} WHERE id=?",
                        params,
                    )

            # 摘要版本。
            digest = conn.execute(
                "SELECT id FROM daily_topic_digests WHERE topic_id=?", (target_topic_id,)
            ).fetchone()
            if digest is None:
                digest_id = new_id("digest")
                conn.execute(
                    "INSERT INTO daily_topic_digests (id,persona_id,topic_id,current_revision_id,"
                    "status,created_at,updated_at) VALUES (?,?,?,NULL,'ok',?,?)",
                    (digest_id, persona_id, target_topic_id, now, now),
                )
            else:
                digest_id = str(digest["id"])

            prev_no = 0
            if base_rev:
                prev = conn.execute(
                    "SELECT revision_no FROM daily_topic_digest_revisions WHERE id=?", (base_rev,)
                ).fetchone()
                prev_no = int(prev["revision_no"]) if prev else 0
                conn.execute(
                    "UPDATE daily_topic_digest_revisions SET state='superseded' WHERE id=?",
                    (base_rev,),
                )
            if not base_rev and conn.execute(
                "SELECT 1 FROM daily_topic_digest_revisions WHERE digest_id=? LIMIT 1",
                (digest_id,),
            ).fetchone() is not None:
                raise InvalidArtifact(
                    f"主题 {target_topic_id} 已有摘要版本但计划单缺少基准版本，禁止覆盖写入 v1"
                )
            rev_no = prev_no + 1
            conn.execute(
                "INSERT INTO daily_topic_digest_revisions "
                "(id,digest_id,persona_id,topic_id,revision_no,title,relative_path,sha256,"
                "body_chars,state,model_role,prompt_version,created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,'current',?,?,?)",
                (revision_id, digest_id, persona_id, target_topic_id, rev_no,
                 topic_title, relative_path, sha, len(body),
                 ROLE, str(prompt_revision or "").strip() or "nightly-v1", now),
            )
            conn.execute("UPDATE daily_topic_digest_revisions SET edit_actor='nightly' WHERE id=?", (revision_id,))
            conn.execute(
                "UPDATE daily_topic_digests SET current_revision_id=?, updated_at=? WHERE id=?",
                (revision_id, now, digest_id),
            )

            # 继承上一版来源沿革（若有基准版本）。
            if base_rev:
                for src in conn.execute(
                    "SELECT atomic_memory_id, atomic_revision_id, disposition, coverage_basis "
                    "FROM daily_topic_digest_atomic_sources WHERE digest_revision_id=?",
                    (base_rev,),
                ).fetchall():
                    conn.execute(
                        "INSERT INTO daily_topic_digest_atomic_sources "
                        "(id,digest_revision_id,persona_id,topic_id,atomic_memory_id,"
                        "atomic_revision_id,disposition,carried_from_revision_id,"
                        "coverage_basis,created_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (new_id("atomsrc"), revision_id, persona_id, target_topic_id,
                         src["atomic_memory_id"], src["atomic_revision_id"],
                         src["disposition"], base_rev, src["coverage_basis"], now),
                    )

            # 三分处置 + 来源登记 + 回填 topic_id。
            verdict_map = {f"{v['atomic_memory_id']}@{v['revision_id']}": v for v in verdicts}
            for ref in refs:
                mid = str(ref.get("atomic_memory_id"))
                rev = str(ref.get("revision_id"))
                v = verdict_map.get(f"{mid}@{rev}", {})
                verdict = v.get("verdict", "unclear")
                if verdict == "covered":
                    # covered：依据句指向基准摘要，而非新摘要。
                    basis = v.get("basis", "")
                    _write_disposition(conn, persona_id, mid, rev, target_topic_id,
                                       run_id, item_id, "covered", base_rev, basis, now)
                    _write_atomic_source(conn, revision_id, persona_id, target_topic_id,
                                         mid, rev, "covered", base_rev, basis, now)
                    conn.execute(
                        "UPDATE daily_atomic_memories SET triage_status='assigned', "
                        "absorbed_in_revision=?, updated_at=? WHERE id=? AND persona_id=?",
                        (base_rev, now, mid, persona_id),
                    )
                elif mid in cited:
                    # 实际被引用 → absorbed，回填 topic_id（以引用为准，不看 verdict）。
                    outcome = "absorbed"
                    _write_disposition(conn, persona_id, mid, rev, target_topic_id,
                                       run_id, item_id, "absorbed", revision_id, "", now)
                    _write_atomic_source(conn, revision_id, persona_id, target_topic_id,
                                         mid, rev, "cited", None, "", now)
                    conn.execute(
                        "UPDATE daily_atomic_memories SET triage_status='assigned', "
                        "topic_id=?, absorbed_in_revision=?, updated_at=? WHERE id=? AND persona_id=?",
                        (target_topic_id, revision_id, now, mid, persona_id),
                    )
                else:
                    # considered：看过未采用，不填 absorbed_in_revision/topic_id。
                    _write_disposition(conn, persona_id, mid, rev, target_topic_id,
                                       run_id, item_id, "considered", None, "", now)
                    conn.execute(
                        "UPDATE daily_atomic_memories SET triage_status='assigned', "
                        "nightly_reviewed_revision_id=?, nightly_reviewed_at=?, updated_at=? "
                        "WHERE id=? AND persona_id=?",
                        (rev, now, now, mid, persona_id),
                    )

            # 计划单置 succeeded。
            conn.execute(
                "UPDATE daily_nightly_plan_items SET status='succeeded', "
                "result_topic_id=?, result_digest_revision_id=?, created_topic=?, updated_at=? WHERE id=?",
                (target_topic_id, revision_id, int(topic is None), now, item_id),
            )

            # 召回索引任务登记。
            from . import daily_recall_index
            daily_recall_index.enqueue_for_digest(
                conn, settings, persona_id=persona_id, topic_id=target_topic_id,
                digest_id=digest_id, revision_id=revision_id, body_sha256=sha,
            )

        return {"status": "published", "item_id": item_id, "topic_id": target_topic_id,
                "revision_id": revision_id}
    finally:
        conn.close()


def _merge_aliases(conn, topic_id: str, new_aliases: list[str]) -> list[str] | None:
    """追加去重别名；无新增则返回 None（不覆盖旧别名）。"""
    if not new_aliases:
        return None
    row = conn.execute(
        "SELECT aliases_json FROM daily_topics WHERE id=?", (topic_id,)
    ).fetchone()
    existing = json.loads(row["aliases_json"] or "[]") if row else []
    merged = list(existing)
    for a in new_aliases:
        if a and a not in merged:
            merged.append(a)
    if merged == existing:
        return None
    return merged


def _verify_base_unchanged(conn, topic_id: str, base_rev: str) -> None:
    """复核基准版本仍是该主题当前版本（未被人工或其他任务更新）。"""
    row = conn.execute(
        "SELECT current_revision_id FROM daily_topic_digests WHERE topic_id=?", (topic_id,)
    ).fetchone()
    if row is None or str(row["current_revision_id"]) != base_rev:
        raise StaleReference(f"基准摘要已被更新（当前 {row and row['current_revision_id']}），本次作废")


def _reject_locked_topic(conn, topic_id):
    locked = conn.execute('SELECT nightly_locked FROM daily_topics WHERE id=?', (topic_id,)).fetchone()
    if locked and locked['nightly_locked']:
        raise StaleReference('导入主题永久排除夜间整理，本次计划作废')


def _verify_frozen(conn, persona_id: str, refs: list[dict[str, Any]], topic_id: str) -> None:
    """复核全部冻结材料仍有效（修订未变、人格/域一致）；任一失效整份作废。"""
    _reject_locked_topic(conn, topic_id)
    for ref in refs:
        mid = str(ref.get("atomic_memory_id"))
        rev = str(ref.get("revision_id"))
        row = conn.execute(
            "SELECT current_revision_id FROM daily_atomic_memories "
            "WHERE id=? AND persona_id=? AND status='active'",
            (mid, persona_id),
        ).fetchone()
        if row is None or str(row["current_revision_id"]) != rev:
            raise StaleReference(f"冻结材料已失效：{mid}")


def _write_disposition(
    conn, persona_id: str, mid: str, rev: str, topic_id: str, run_id: str,
    item_id: str, outcome: str, digest_revision_id: str | None, basis: str, now: str,
) -> None:
    conn.execute(
        "INSERT INTO daily_atomic_topic_dispositions "
        "(id,persona_id,atomic_memory_id,atomic_revision_id,topic_id,run_id,plan_item_id,"
        "outcome,digest_revision_id,coverage_basis,created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (new_id("atomdisp"), persona_id, mid, rev, topic_id, run_id, item_id,
         outcome, digest_revision_id, basis or None, now),
    )


def _write_atomic_source(
    conn, revision_id: str, persona_id: str, topic_id: str, mid: str, rev: str,
    disposition: str, carried_from: str | None, basis: str, now: str,
) -> None:
    conn.execute(
        "INSERT INTO daily_topic_digest_atomic_sources "
        "(id,digest_revision_id,persona_id,topic_id,atomic_memory_id,atomic_revision_id,"
        "disposition,carried_from_revision_id,coverage_basis,created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (new_id("atomsrc"), revision_id, persona_id, topic_id, mid, rev,
         disposition, carried_from, basis or None, now),
    )


# ── 第 2 步主入口 ──────────────────────────────────────────────────


def execute_step2(settings: Settings, persona_id: str, run_id: str) -> dict[str, Any]:
    """第 2 步主入口：合并同主题 → 逐计划单执行（覆盖核对 → 摘要 → 发布）。

    断点恢复：``artifact_ready`` 直接复用已暂存产物重试发布（不再调模型）；
    ``running`` 且租约过期 → 接管重跑；``planned`` → 新领任务。
    文件落盘失败时保留 ``artifact_ready``（产物仍在暂存），后续自动重试。
    """
    merge_same_topic_items(settings, run_id)
    conn = connect(settings.db_path)
    try:
        rows = conn.execute(
            "SELECT id, action, target_topic_id, atomic_refs_json, base_digest_revision_id, "
            "proposed_title, domain_id, status, lease_token, lease_until, staged_artifact_json, attempts "
            "FROM daily_nightly_plan_items WHERE run_id=? "
            "AND status IN ('planned','running','artifact_ready') "
            "ORDER BY created_at, id",
            (run_id,),
        ).fetchall()
    finally:
        conn.close()

    results: list[dict[str, Any]] = []
    executed = 0
    for r in rows:
        item = dict(r)
        item_id = str(item["id"])
        token: str | None = None
        phase = "claim"
        try:
            if item["status"] == "artifact_ready":
                # 断点恢复：已暂存产物。若租约已过期则重新领取，否则沿用原租约直接发布。
                token = item.get("lease_token")
                if not token or _lease_expired(item.get("lease_until")):
                    reclaimed = _reclaim(settings, item_id)
                    if reclaimed.get("status") == "invalidated":
                        results.append(reclaimed)
                        continue
                    token = reclaimed["lease_token"]
                phase = "publish_recovery"
                pub = publish_artifact(settings, item_id, run_id=run_id, persona_id=persona_id,
                                       lease_token=token)
                results.append({"item_id": item_id, **pub})
                if pub.get("status") in ("published", "no_change"):
                    executed += 1
                continue

            # 领任务 → running（生成租约并一路传递）。
            lease = _claim(settings, item_id)
            if lease.get("status") == "invalidated":
                results.append(lease)
                continue
            token = lease["lease_token"]
            phase = "materials"
            refs = _load_refs(item["atomic_refs_json"])
            _require_refs(refs)
            base_body = _load_base_body(settings, item["base_digest_revision_id"])
            conn = connect(settings.db_path)
            try:
                supported_base = bool(base_body.strip()) and _base_has_sources(
                    conn, persona_id, item["target_topic_id"], item["base_digest_revision_id"])
            finally:
                conn.close()
            coverage = check_coverage_atomic(
                settings, persona_id, str(item["target_topic_id"]),
                atomic_refs=refs, base_body=base_body,
            )
            if any(not str(ref.get("content") or "").strip() for ref in coverage["atomic_refs"]):
                raise StaleReference("冻结原子记忆正文缺失，不能生成主题摘要")
            phase = "coverage"
            verdicts = finalize_verdicts(
                _model_verdicts(settings, {**coverage, "persona_id": persona_id}), base_body=base_body,
                atomic_refs=coverage["atomic_refs"],
            )
            if not supported_base:
                verdicts = [
                    {**v, "verdict": "unclear", "basis": "", "reason": "原摘要缺少有效来源，不能确认为 covered"}
                    if v["verdict"] == "covered" else v for v in verdicts
                ]
            log.info("nightly_item_coverage run=%s item=%s domain=%s refs=%d verdicts=%d",
                     run_id, item_id, item["domain_id"], len(refs), len(verdicts))
            topic_name = item.get("proposed_title") or str(item["target_topic_id"])
            if item["action"] == "assign_existing":
                conn = connect(settings.db_path)
                try:
                    topic = conn.execute("SELECT name FROM daily_topics WHERE id=? AND persona_id=?",
                                         (item["target_topic_id"], persona_id)).fetchone()
                    if topic:
                        topic_name = str(topic["name"])
                finally:
                    conn.close()

            # 全部 covered → 不生成新摘要，标记 no_change（零模型摘要调用）。
            # 必须覆盖全部冻结材料且全部为 covered，且判定的材料集合与冻结集合
            # 完全一致（防止模型对同一条材料重复返回多条 covered 而漏掉其它材料）。
            frozen_keys = {f"{r['atomic_memory_id']}@{r['revision_id']}"
                           for r in coverage["atomic_refs"]}
            verdict_keys = {f"{v['atomic_memory_id']}@{v['revision_id']}" for v in verdicts}
            if (supported_base and verdicts and verdict_keys == frozen_keys
                    and all(v["verdict"] == "covered" for v in verdicts)):
                _mark_no_change(settings, item_id, persona_id, verdicts,
                                item["base_digest_revision_id"], lease_token=token)
                results.append({"item_id": item_id, "status": "no_change"})
                executed += 1
                continue

            phase = "generate"
            gen = generate_digest_body(
                settings, persona_id, topic_name,
                atomic_refs=coverage["atomic_refs"], base_body=base_body, verdicts=verdicts,
            )
            if not gen["cited_atomic_ids"] and not supported_base:
                raise ServiceUnavailable("无来源的原摘要不能作为无变更基准；请引用本批有效材料重新生成摘要")
            phase = "stage"
            staged = stage_artifact(settings, item_id, body=gen["body"], cited=gen["cited_atomic_ids"],
                                    scope_desc=gen["scope_desc"], new_aliases=gen["new_aliases"],
                                    verdicts=verdicts, lease_token=token,
                                    prompt_revision=gen.get("prompt_revision", ""))
            if staged.get("status") == "lost":
                results.append({"item_id": item_id, "status": "lost", "reason": staged.get("reason")})
                continue
            phase = "publish"
            pub = publish_artifact(settings, item_id, run_id=run_id, persona_id=persona_id,
                                   lease_token=token)
            results.append({"item_id": item_id, **pub})
            if pub.get("status") in ("published", "no_change"):
                executed += 1
            log.info("nightly_item_result run=%s item=%s domain=%s phase=%s refs=%d verdicts=%d citations=%d status=%s",
                     run_id, item_id, item["domain_id"], phase, len(refs), len(verdicts),
                     len(gen["cited_atomic_ids"]), pub.get("status"))
        except StaleReference as exc:
            # 冻结引用失效（材料被人工/其他任务修订，或基准摘要被更新）→ 产物已基于
            # 旧版本数据，不可发布。标 invalidated 并释放租约，保留新版记忆待后续处理。
            log.info("夜间执行计划单 %s 冻结引用失效，标 invalidated：%s", item_id, exc)
            _mark_invalidated(settings, item_id, exc, lease_token=token)
            results.append({"item_id": item_id, "status": "invalidated", "reason": str(exc)})
        except Conflict as exc:
            # 被其他执行者持有（租约未过期）→ 跳过，不误伤他人任务。
            log.info("夜间执行计划单 %s 已被他人持有，跳过：%s", item_id, exc)
            results.append({"item_id": item_id, "status": "skipped", "reason": str(exc)})
        except Exception as exc:  # noqa: BLE001 — 单主题故障隔离，不拖垮其它
            log.warning("nightly_item_failed run=%s item=%s domain=%s phase=%s error=%s",
                        run_id, item_id, item["domain_id"], phase, type(exc).__name__)
            _mark_failed(settings, item_id, exc, lease_token=token)
            results.append({"item_id": item_id, "status": "failed", "reason": str(exc)})
    return {"run_id": run_id, "executed": executed, "results": results}


def _mark_no_change(
    settings: Settings, item_id: str, persona_id: str,
    verdicts: list[dict[str, Any]], base_rev: str | None, *, lease_token: str | None = None,
    adopt_none: bool = False,
) -> None:
    """No new revision: covered, or explicitly considered without adoption.

    与正常发布同级的完整性/版本校验：复核租约所有权、基准摘要仍为当前版本、
    冻结材料当前修订未变（否则用户刚改的新版记忆会被旧覆盖结论误标成已吸收）。
    """
    if not isinstance(verdicts, list) or any(not isinstance(v, dict) for v in verdicts):
        raise InvalidArtifact("暂存覆盖判定格式无效，不能标记 no_change")
    base_body = _load_base_body(settings, base_rev)
    if not base_body.strip():
        raise InvalidArtifact("无有效原摘要，不能标记 no_change")
    conn = connect(settings.db_path)
    try:
        now = utcnow_iso()
        with tx(conn):
            item = conn.execute(
                "SELECT target_topic_id, run_id, atomic_refs_json, lease_token, lease_until, status "
                "FROM daily_nightly_plan_items WHERE id=? AND persona_id=?",
                (item_id, persona_id),
            ).fetchone()
            if item is None:
                raise NotFound("计划单不存在或不属于该人格")
            topic_id = str(item["target_topic_id"])
            run_id = str(item["run_id"]) if item["run_id"] else ""
            if item["status"] not in ("running", "artifact_ready"):
                raise Conflict("计划单不在活动状态，不能标记 no_change")
            # 复核租约：持有令牌必须仍为库内当前令牌且未过期。
            if lease_token and lease_token != item["lease_token"]:
                raise Conflict("租约在核对期间被替换，本次作废")
            if lease_token and _lease_expired(item["lease_until"]):
                raise Conflict("租约已过期，本次作废")
            # 复核基准摘要仍为当前版本。
            if base_rev:
                _verify_base_unchanged(conn, topic_id, base_rev)
            if not _base_has_sources(conn, persona_id, topic_id, base_rev):
                raise InvalidArtifact("原摘要没有来源，不能作为 no_change 基准")
            # 复核冻结材料当前修订未变（含域/人格/active）。
            refs = _load_refs(item["atomic_refs_json"])
            _require_refs(refs)
            _verify_frozen(conn, persona_id, refs, topic_id)
            verdicts = finalize_verdicts(verdicts, base_body=base_body, atomic_refs=refs)
            # 复核判定覆盖的冻结材料集合与冻结集合完全一致（防止模型重复回答同一条
            # 材料多条 covered 而漏掉其它材料，误把"部分覆盖"当成"全部已覆盖"）。
            ref_keys = {f"{r['atomic_memory_id']}@{r['revision_id']}" for r in refs}
            verdict_keys = {f"{v['atomic_memory_id']}@{v['revision_id']}" for v in verdicts}
            if not adopt_none and (verdict_keys != ref_keys or any(v.get("verdict") != "covered" for v in verdicts)):
                raise Conflict("覆盖判定未逐条对应全部冻结材料，本次 no_change 作废")
            # Missing/malformed coverage is never promoted to 'covered'.
            decisions = {f"{v['atomic_memory_id']}@{v['revision_id']}": v for v in verdicts}
            for ref in refs:
                v = decisions.get(f"{ref['atomic_memory_id']}@{ref['revision_id']}", {})
                if adopt_none and v.get("verdict") != "covered":
                    _write_disposition(conn, persona_id, ref["atomic_memory_id"], ref["revision_id"], topic_id,
                                       run_id, item_id, "considered", None, "", now)
                    conn.execute(
                        "UPDATE daily_atomic_memories SET triage_status='assigned', nightly_reviewed_revision_id=?, "
                        "nightly_reviewed_at=?, updated_at=? WHERE id=? AND persona_id=?",
                        (ref["revision_id"], now, now, ref["atomic_memory_id"], persona_id))
                    continue
                mid = str(v["atomic_memory_id"])
                rev = str(v["revision_id"])
                basis = v.get("basis", "")
                _write_disposition(conn, persona_id, mid, rev, topic_id,
                                   run_id, item_id, "covered", base_rev, basis, now)
                conn.execute(
                    "UPDATE daily_atomic_memories SET triage_status='assigned', "
                    "absorbed_in_revision=?, updated_at=? WHERE id=? AND persona_id=?",
                    (base_rev, now, mid, persona_id),
                )
            conn.execute(
                "UPDATE daily_nightly_plan_items SET status='no_change', lease_token=NULL, lease_until=NULL, updated_at=? WHERE id=?",
                (now, item_id),
            )
    finally:
        conn.close()


def _invalidate_locked_claim(conn, item_id, now):
    """Only after verifying no live foreign lease: finish old plans without a model call."""
    target = conn.execute('SELECT target_topic_id FROM daily_nightly_plan_items WHERE id=?', (item_id,)).fetchone()
    locked = conn.execute('SELECT nightly_locked FROM daily_topics WHERE id=?', (target[0],)).fetchone()
    if not locked or not locked['nightly_locked']:
        return False
    conn.execute("UPDATE daily_nightly_plan_items SET status='invalidated',lease_token=NULL,lease_until=NULL,"
                 "error_code='imported_topic_locked',updated_at=? WHERE id=?", (now, item_id))
    return True


def _claim(settings: Settings, item_id: str) -> dict[str, Any]:
    """领取计划单：生成唯一租约令牌 + 到期时间，推进 running。

    返回租约凭据。只有 status 为 running/artifact_ready 且租约未过期时才视为
    "被他人持有"抛 Conflict（并发冲突）；planned、或租约已过期的
    running/artifact_ready 均可重新领取（发新令牌、attempts 递增）。
    """
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    conn = connect(settings.db_path)
    try:
        now = utcnow_iso()
        token = new_id("nlse")
        lease_until = (_dt.now(_tz.utc) + _td(minutes=LEASE_MINUTES)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with tx(conn):
            row = conn.execute(
                "SELECT status, lease_token, lease_until FROM daily_nightly_plan_items WHERE id=?",
                (item_id,),
            ).fetchone()
            if row is None:
                raise NotFound("计划单不存在")
            status = row["status"]
            if status not in ("planned", "running", "artifact_ready"):
                raise Conflict(f"计划单状态 {status} 不允许领取")
            # 已有未过期租约且非 planned → 被他人持有，不抢占。
            # planned 状态视为"未被领取"（残留租约忽略），无条件重新发令牌。
            if status in ("running", "artifact_ready") and row["lease_token"] \
                    and not _lease_expired(row["lease_until"]):
                raise Conflict("计划单已被其他执行者领取")
            if _invalidate_locked_claim(conn, item_id, now):
                return {'item_id': item_id, 'status': 'invalidated'}
            # 领取：发新令牌，attempts 递增。
            conn.execute(
                "UPDATE daily_nightly_plan_items SET status='running', lease_token=?, "
                "lease_until=?, attempts=attempts+1, updated_at=? WHERE id=?",
                (token, lease_until, now, item_id),
            )
        return {"item_id": item_id, "lease_token": token, "lease_until": lease_until}
    finally:
        conn.close()


def _reclaim(settings: Settings, item_id: str) -> dict[str, Any]:
    """对租约已过期的 artifact_ready 计划单重新领取（不递增 attempts）。

    断点恢复时产物已暂存，仅需重获发布资格，不视为一次新的模型尝试。
    """
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    conn = connect(settings.db_path)
    try:
        now = utcnow_iso()
        token = new_id("nlse")
        lease_until = (_dt.now(_tz.utc) + _td(minutes=LEASE_MINUTES)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with tx(conn):
            row = conn.execute(
                "SELECT status, lease_token, lease_until FROM daily_nightly_plan_items WHERE id=?",
                (item_id,),
            ).fetchone()
            if row is None:
                raise NotFound("计划单不存在")
            if row["status"] != "artifact_ready":
                raise Conflict(f"计划单状态 {row['status']} 不是 artifact_ready，不能重领")
            # 已有未过期租约则沿用，否则发新令牌（不递增 attempts）。
            if row["lease_token"] and not _lease_expired(row["lease_until"]):
                return {"item_id": item_id, "lease_token": str(row["lease_token"]),
                        "lease_until": str(row["lease_until"])}
            if _invalidate_locked_claim(conn, item_id, now):
                return {'item_id': item_id, 'status': 'invalidated'}
            conn.execute(
                "UPDATE daily_nightly_plan_items SET lease_token=?, lease_until=?, "
                "updated_at=? WHERE id=?",
                (token, lease_until, now, item_id),
            )
        return {"item_id": item_id, "lease_token": token, "lease_until": lease_until}
    finally:
        conn.close()


def _load_base_body(settings: Settings, base_revision_id: str | None) -> str:
    if not base_revision_id:
        return ""
    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            "SELECT relative_path, sha256 FROM daily_topic_digest_revisions WHERE id=?",
            (base_revision_id,),
        ).fetchone()
        if row is None:
            return ""
        from . import daily_digest_store
        return daily_digest_store._read_digest_file(
            settings, str(row["relative_path"]), str(row["sha256"]),
        )
    finally:
        conn.close()


def _model_verdicts(settings: Settings, coverage: dict[str, Any]) -> list[dict[str, Any]]:
    """调用夜间整理模型对冻结材料做四态判定（covered/new/conflict/unclear）。"""
    from . import daily_worldbook

    profile = get_chat_profile(settings, ROLE)
    system = memory_prompts.load(settings, "nightly_coverage").render()
    persona_id = str(coverage.get("persona_id") or "")
    if persona_id:
        identity_block = daily_worldbook.render_background_identity(settings, persona_id)
        if identity_block:
            system = identity_block + "\n\n" + system
    user = json.dumps(coverage, ensure_ascii=False)
    raw = _request(profile, [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ])
    parsed = _parse_json(raw)
    items = parsed.get("verdicts") or []
    return items if isinstance(items, list) else []


def _mark_failed(
    settings: Settings, item_id: str, exc: Exception, *, lease_token: str | None = None,
) -> None:
    """标记计划单失败。

    - 落盘失败（OSError/IOError）：产物已暂存，保留 artifact_ready 等下一轮重试发布；
    - 其余临时错误（模型调用等）：attempts 未达上限 → 回退 planned 以便下轮重新领取，
      不把"尚可恢复"提前终结；attempts 达上限 → 标 failed（retries_exhausted）。

    失败收尾同样复核租约所有权：仅当本次执行者持有的 ``lease_token`` 仍等于库内
    当前令牌时才允许回退/清租约。若旧执行者迟到失败时租约已被新执行者接管（令牌
    已被替换），则不得触碰状态与租约，避免清掉新执行者的在途任务。
    """
    conn = connect(settings.db_path)
    try:
        now = utcnow_iso()
        with tx(conn):
            row = conn.execute(
                "SELECT attempts, status, lease_token FROM daily_nightly_plan_items WHERE id=?",
                (item_id,),
            ).fetchone()
            if row is None:
                return
            # 统一先复核租约所有权（无论错误类型）：持有令牌必须仍为库内当前令牌，
            # 否则说明任务已被他人接管（新执行者已领新令牌甚至已成功发布），旧执行者
            # 的迟到失败（含落盘失败）不得覆盖其状态。
            if lease_token and lease_token != row["lease_token"]:
                return
            # 任务已被他人成功收尾（succeeded/no_change 等）时，任何迟到失败都不得回改。
            if row["status"] not in ("running", "artifact_ready"):
                return
            if isinstance(exc, InvalidArtifact):
                conn.execute(
                    "UPDATE daily_nightly_plan_items SET status='failed', lease_token=NULL, lease_until=NULL, "
                    "error_code='invalid_material_contract', error_detail=?, updated_at=? WHERE id=?",
                    (str(exc)[:500], now, item_id),
                )
                return
            if isinstance(exc, sqlite3.IntegrityError):
                conn.execute(
                    "UPDATE daily_nightly_plan_items SET status='failed', lease_token=NULL, lease_until=NULL, "
                    "error_code='IntegrityError', error_detail=?, updated_at=? WHERE id=?",
                    (str(exc)[:500], now, item_id),
                )
                return
            # 落盘失败：产物已暂存，保留 artifact_ready，等下一轮重试发布。
            if isinstance(exc, (OSError, IOError)):
                conn.execute(
                    "UPDATE daily_nightly_plan_items SET status='artifact_ready', "
                    "error_code=?, error_detail=?, updated_at=? WHERE id=?",
                    (type(exc).__name__, str(exc)[:500], now, item_id),
                )
                return
            # 产物已暂存（发布阶段非 I/O 失败）：保留 artifact_ready 重试发布，
            # 但累计 attempts，达到上限后终态 failed，避免确定性错误无限循环。
            if row["status"] == "artifact_ready":
                next_attempts = int(row["attempts"]) + 1
                if next_attempts >= MAX_ATTEMPTS:
                    conn.execute(
                        "UPDATE daily_nightly_plan_items SET status='failed', lease_token=NULL, lease_until=NULL, "
                        "attempts=?, error_code='retries_exhausted', error_detail=?, updated_at=? WHERE id=?",
                        (next_attempts, str(exc)[:500], now, item_id),
                    )
                else:
                    conn.execute(
                        "UPDATE daily_nightly_plan_items SET attempts=?, error_code=?, error_detail=?, "
                        "updated_at=? WHERE id=?",
                        (next_attempts, type(exc).__name__, str(exc)[:500], now, item_id),
                    )
                return
            if int(row["attempts"]) >= MAX_ATTEMPTS:
                conn.execute(
                    "UPDATE daily_nightly_plan_items SET status='failed', "
                    "error_code='retries_exhausted', error_detail=?, updated_at=? WHERE id=?",
                    (str(exc)[:500], now, item_id),
                )
            else:
                # 临时失败：回退 planned（清租约），下一轮重新领取重试。
                conn.execute(
                    "UPDATE daily_nightly_plan_items SET status='planned', "
                    "lease_token=NULL, lease_until=NULL, "
                    "error_code=?, error_detail=?, updated_at=? WHERE id=?",
                    (type(exc).__name__, str(exc)[:500], now, item_id),
                )
    finally:
        conn.close()


def _mark_invalidated(
    settings: Settings, item_id: str, exc: Exception, *, lease_token: str | None = None,
) -> None:
    """冻结引用失效时，把计划单标为 invalidated 并释放租约。

    与普通失败不同：产物本身已生成，只是基于旧版本材料/基准摘要，继续重试只会
    反复提交同一份失效产物、让运行永远停在 executing。正确做法是终结该计划单
    （invalidated），保留已修订的新版记忆 pending 待下一轮重新 inspect/规划。

    同样复核租约所有权：仅当本次执行者持有的 ``lease_token`` 仍等于库内当前令牌
    时才允许收尾，否则说明任务已被他人接管，旧执行者的迟到失效不得覆盖其状态。
    """
    conn = connect(settings.db_path)
    try:
        now = utcnow_iso()
        with tx(conn):
            row = conn.execute(
                "SELECT status, lease_token FROM daily_nightly_plan_items WHERE id=?",
                (item_id,),
            ).fetchone()
            if row is None:
                return
            if lease_token and lease_token != row["lease_token"]:
                return
            if row["status"] not in ("running", "artifact_ready"):
                return
            conn.execute(
                "UPDATE daily_nightly_plan_items SET status='invalidated', "
                "lease_token=NULL, lease_until=NULL, "
                "error_code='stale_reference', error_detail=?, updated_at=? WHERE id=?",
                (str(exc)[:500], now, item_id),
            )
    finally:
        conn.close()
