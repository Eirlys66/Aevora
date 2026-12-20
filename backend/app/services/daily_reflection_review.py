"""用户整理：反思心语卡 → 认知条目。

和月度整理是两条线，别混：

* **月度整理**（``daily_cognition_review``）：每月一次、批次任务、对全部活跃
  T3 做合并/连线/升格/保留/沉淀，会推进 ``review_miss_count``。
* **用户整理**（本模块）：用户攒够若干反思卡后手动勾选，一次提交交给模型判断
  这批卡能不能形成认知。不推 miss、不动月度名单、不产生批次。

一次提交只调一次模型：卡片正文 + 现有活跃 T3 摘要一起送进去，换回一张动作表
（new / merge / skip），然后确定性执行。模型漏掉的卡按 skip 收口——跟月度整理
同一个口径：漏掉不等于搁置，要留下结论。
"""

from __future__ import annotations

from . import daily_cognition_context, daily_memory_store

from . import memory_prompts

from . import token_count

from ..model_profiles import character_capacity

import hashlib
import json
import logging
import re
import time
import urllib.error
import urllib.request
from typing import Any

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, InvalidRequest, NotFound, ServiceUnavailable
from ..ids import new_id
from ..model_profiles import get_chat_profile
from . import daily_self_awareness as awareness

log = logging.getLogger(__name__)

ROLE = "cognition_processing"
PROMPT_VERSION = "reflection-review-v1"

# 待整理攒到这么多张就该提醒用户了；一次最多送这么多张（多了模型判断会散）。
REMIND_THRESHOLD = 10
MAX_BATCH_CARDS = 10
# 现有认知只做"要不要并进去"的判断，给标题 + 正文摘要就够，不必全文。
_T3_SUMMARY_CHARS = 240
_PROMPT_RESERVE_CHARS = 3000
# 上游偶发 5xx 的重试参数：实测 500/503/成功交替，两次退避能盖住绝大多数波动。
_MAX_ATTEMPTS = 3
_RETRY_DELAYS = (2.0, 5.0)
_MAX_TITLE = 200
_MAX_BODY = 2000

_SYSTEM_PROMPT = memory_prompts.builtin('reflection').render()

_JSON_FENCE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)


# ── 模型调用 ──────────────────────────────────────────────────────


def _request(profile: dict[str, Any], messages: list[dict[str, Any]], *,
             timeout: int = 180) -> str:
    """调一次模型，偶发的 5xx/网络错误自动重试（上游波动实测 500/503 交替）。

    只重试"服务端临时故障"：参数错误、响应不可读这类不会自愈的失败直接抛，
    让整轮作废（界面会看到明确错误）。
    """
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

    last_http_error: urllib.error.HTTPError | None = None
    for attempt in range(_MAX_ATTEMPTS):
        if attempt:
            time.sleep(_RETRY_DELAYS[min(attempt - 1, len(_RETRY_DELAYS) - 1)])
        request = urllib.request.Request(endpoint, data=payload, method="POST",
                                         headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                data = json.loads(response.read().decode("utf-8"))
                try:
                    token_count.calibrate(messages, None, (data.get("usage") or {}).get("prompt_tokens"))
                except OSError:
                    pass  # 校准存储失败不丢弃已经收到的模型响应。
            break
        except urllib.error.HTTPError as exc:
            if exc.code in {400, 422} and "temperature" in sampling and "temperature" in exc.read(8192).decode(errors="replace").lower():
                raise ServiceUnavailable(model_sampling.TEMPERATURE_REJECTED) from None
            if exc.code < 500:
                raise ServiceUnavailable(f"心语卡整理模型返回 HTTP {exc.code}") from None
            last_http_error = exc
            continue
        except (urllib.error.URLError, TimeoutError, OSError):
            continue
    else:
        if last_http_error is not None:
            raise ServiceUnavailable(
                f"心语卡整理模型持续返回 HTTP {last_http_error.code}") from None
        raise ServiceUnavailable("无法连接心语卡整理模型或请求超时") from None

    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise ServiceUnavailable("心语卡整理模型响应里没有可读文本") from None
    if not isinstance(content, str) or not content.strip():
        raise ServiceUnavailable("心语卡整理模型返回空正文")
    return content.strip()


def _extract_json(text: str) -> dict[str, Any]:
    fenced = _JSON_FENCE.search(text)
    raw = fenced.group(1) if fenced else text
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        raise ServiceUnavailable("心语卡整理模型没有返回 JSON")
    try:
        value = json.loads(raw[start:end + 1])
    except json.JSONDecodeError:
        raise ServiceUnavailable("心语卡整理模型返回的 JSON 无法解析") from None
    if not isinstance(value, dict):
        raise ServiceUnavailable("心语卡整理模型返回的 JSON 不是对象")
    return value


# ── 读取卡片 ──────────────────────────────────────────────────────


def _card_body(settings: Settings, row) -> str:
    try:
        path = daily_memory_store._resolve_memory_path(  # noqa: SLF001
            daily_memory_store._memory_root(settings), str(row["relative_path"]),  # noqa: SLF001
        )
        data = path.read_bytes()
    except (OSError, daily_memory_store.PathSecurityError) as exc:
        raise ServiceUnavailable("心语卡正文文件缺失或路径不安全") from exc
    if hashlib.sha256(data).hexdigest() != str(row["sha256"]):
        raise ServiceUnavailable("心语卡正文与索引校验值不一致")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise ServiceUnavailable("心语卡正文不是有效 UTF-8") from None


_PENDING_SQL = """
SELECT card.id,card.title,card.created_at,card.updated_at,
       revision.id AS revision_id,revision.revision_no,revision.relative_path,revision.sha256
FROM daily_emotion_cards card
JOIN daily_emotion_card_revisions revision
  ON revision.id=card.current_revision_id AND revision.state='current'
WHERE card.persona_id=? AND card.status='active' AND card.card_type='reflection'
  AND NOT EXISTS (
    SELECT 1 FROM daily_reflection_review_items item
    JOIN daily_reflection_reviews review ON review.id=item.review_id
    WHERE item.card_id=card.id AND item.card_revision_id=revision.id
      AND review.status='done')
ORDER BY card.created_at,card.id
"""


def pending_cards(
    settings: Settings, persona_id: str, *, limit: int = 50,
) -> list[dict[str, Any]]:
    """还没有被任何一轮整理看过的反思卡（卡片改过就重新算待整理）。"""
    if type(limit) is not int or not 1 <= limit <= 200:
        raise InvalidRequest("待整理卡片数量范围无效")
    conn = connect(settings.db_path)
    try:
        rows = conn.execute(_PENDING_SQL + " LIMIT ?", (persona_id, limit)).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def pending_count(settings: Settings, persona_id: str) -> int:
    conn = connect(settings.db_path)
    try:
        return int(conn.execute(
            "SELECT COUNT(*) FROM (" + _PENDING_SQL + ")", (persona_id,),
        ).fetchone()[0])
    finally:
        conn.close()


_REVIEWED_SQL = """
SELECT card.id,card.title,card.updated_at,
       item.action,item.reason,item.produced_t3_id,item.target_t3_id,
       item.created_at AS reviewed_at,item.review_id
FROM daily_reflection_review_items item
JOIN daily_reflection_reviews review ON review.id=item.review_id AND review.status='done'
JOIN daily_emotion_cards card ON card.id=item.card_id
WHERE item.persona_id=? AND item.card_revision_id=card.current_revision_id
  AND item.created_at = (
    SELECT MAX(inner_item.created_at) FROM daily_reflection_review_items inner_item
    JOIN daily_reflection_reviews inner_review
      ON inner_review.id=inner_item.review_id AND inner_review.status='done'
    WHERE inner_item.card_id=item.card_id)
ORDER BY item.created_at DESC,card.id LIMIT ?
"""


def reviewed_cards(
    settings: Settings, persona_id: str, *, limit: int = 50,
) -> list[dict[str, Any]]:
    """已经整理过的反思卡（只认当前版本上的结论；改过卡的重新算待整理）。"""
    if type(limit) is not int or not 1 <= limit <= 200:
        raise InvalidRequest("已整理卡片数量范围无效")
    conn = connect(settings.db_path)
    try:
        rows = [dict(row) for row in conn.execute(
            _REVIEWED_SQL, (persona_id, limit),
        ).fetchall()]
        produced_ids = sorted({str(row["produced_t3_id"]) for row in rows
                               if row.get("produced_t3_id")})
        titles: dict[str, str] = {}
        if produced_ids:
            marks = ",".join("?" for _ in produced_ids)
            for t3_id, title in conn.execute(
                f"SELECT id,title FROM daily_self_awareness WHERE id IN ({marks})",
                produced_ids,
            ).fetchall():
                titles[str(t3_id)] = str(title)
        for row in rows:
            produced = row.get("produced_t3_id")
            row["produced_t3_title"] = titles.get(str(produced)) if produced else None
        return rows
    finally:
        conn.close()


def overview(settings: Settings, persona_id: str) -> dict[str, Any]:
    """给界面用的概览：待整理数量、要不要提醒、最近几轮。"""
    count = pending_count(settings, persona_id)
    return {
        "pending_count": count,
        "remind_threshold": REMIND_THRESHOLD,
        "should_remind": count >= REMIND_THRESHOLD,
        "max_batch_cards": MAX_BATCH_CARDS,
        "reviews": list_reviews(settings, persona_id, limit=5),
    }


def list_reviews(settings: Settings, persona_id: str, *, limit: int = 10) -> list[dict[str, Any]]:
    if type(limit) is not int or not 1 <= limit <= 50:
        raise InvalidRequest("整理记录数量范围无效")
    conn = connect(settings.db_path)
    try:
        rows = conn.execute(
            "SELECT id,status,card_count,model,prompt_version,error,started_at,finished_at "
            "FROM daily_reflection_reviews WHERE persona_id=? ORDER BY started_at DESC,id DESC LIMIT ?",
            (persona_id, limit),
        ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            counts = conn.execute(
                "SELECT action,COUNT(*) FROM daily_reflection_review_items "
                "WHERE review_id=? GROUP BY action", (item["id"],),
            ).fetchall()
            item["by_action"] = {str(action): int(number) for action, number in counts}
            result.append(item)
        return result
    finally:
        conn.close()


def read_review(settings: Settings, review_id: str) -> dict[str, Any]:
    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            "SELECT * FROM daily_reflection_reviews WHERE id=?", (review_id,),
        ).fetchone()
        if row is None:
            raise NotFound("整理记录不存在")
        items = [dict(item) for item in conn.execute(
            "SELECT item.card_id,item.card_revision_id,item.action,item.target_t3_id,"
            "item.produced_t3_id,item.reason,item.created_at,card.title AS card_title "
            "FROM daily_reflection_review_items item "
            "LEFT JOIN daily_emotion_cards card ON card.id=item.card_id "
            "WHERE item.review_id=? ORDER BY item.created_at,item.card_id",
            (review_id,),
        ).fetchall()]
        produced_ids = sorted({str(item["produced_t3_id"]) for item in items
                               if item.get("produced_t3_id")})
        titles: dict[str, str] = {}
        if produced_ids:
            marks = ",".join("?" for _ in produced_ids)
            for t3_id, title in conn.execute(
                f"SELECT id,title FROM daily_self_awareness WHERE id IN ({marks})",
                produced_ids,
            ).fetchall():
                titles[str(t3_id)] = str(title)
        for item in items:
            produced = item.get("produced_t3_id")
            item["produced_t3_title"] = titles.get(str(produced)) if produced else None
        result = dict(row)
        result["items"] = items
        return result
    finally:
        conn.close()


# ── 模型输入 ──────────────────────────────────────────────────────


def _active_t3_rows(settings: Settings, persona_id: str, *, limit: int = 200) -> list[dict[str, Any]]:
    conn = connect(settings.db_path)
    try:
        return [dict(row) for row in conn.execute(
            "SELECT sa.id,sa.title,sa.current_revision_id,revision.relative_path,revision.sha256 "
            "FROM daily_self_awareness sa "
            "JOIN daily_self_awareness_revisions revision "
            "ON revision.id=sa.current_revision_id AND revision.state='current' "
            "WHERE sa.persona_id=? AND sa.status='active' "
            "ORDER BY sa.updated_at DESC,sa.id LIMIT ?",
            (persona_id, limit),
        ).fetchall()]
    finally:
        conn.close()


def _t3_lines(settings: Settings, rows: list[dict[str, Any]], body_limit: int) -> str:
    lines: list[str] = []
    for row in rows:
        try:
            body = (awareness._read_body(settings, row) or "").strip()  # noqa: SLF001
        except ServiceUnavailable:
            body = ""
        lines.append(f"- id={row['id']}｜{row['title']}\n  {body[:body_limit]}")
    return "\n".join(lines) if lines else "（还没有任何认知条目）"


def _t3_text(settings: Settings, rows: list[dict[str, Any]], ceiling: int, *, system_len: int | None = None) -> str:
    """现有认知太长就按比例压摘要，而不是把整批顶死。"""
    base_len = len(memory_prompts.current("reflection")) if system_len is None else system_len
    limit = _T3_SUMMARY_CHARS
    while True:
        text = _t3_lines(settings, rows, limit)
        if ceiling <= 0 or len(text) + base_len + 2000 <= ceiling or limit <= 40:
            return text
        limit //= 2


def _card_lines(cards: list[dict[str, Any]], body_limit: int | None = None) -> str:
    lines: list[str] = []
    for card in cards:
        body = card["body"] if body_limit is None else card["body"][:body_limit]
        lines.append(f"- id={card['card_id']}｜{card['title']}（{card['created_at'][:10]}）\n  {body}")
    return "\n".join(lines)


def _fit_cards(
    cards: list[dict[str, Any]], t3_text: str, profile: dict[str, Any], *, system_len: int | None = None,
) -> list[dict[str, Any]]:
    """把卡片正文压进模型输入上限；压到下限仍超就拒绝，不静默丢卡。"""
    ceiling = character_capacity(profile) - _PROMPT_RESERVE_CHARS
    if ceiling <= 0:
        return cards
    base_len = len(memory_prompts.current("reflection")) if system_len is None else system_len
    overhead = base_len + len(t3_text) + 600
    if overhead + len(_card_lines(cards)) <= ceiling:
        return cards
    share = max((ceiling - overhead) // max(len(cards), 1), 200)
    fitted = [{**card, "body": card["body"][:share]} for card in cards]
    if overhead + len(_card_lines(fitted)) > ceiling:
        raise ServiceUnavailable(
            f"{len(cards)} 张卡压到 {share} 字仍超模型输入上限；请少选几张再提交"
        )
    return fitted


def _normalize(
    decisions: list[dict[str, Any]], cards: list[dict[str, Any]], t3_ids: set[str],
) -> list[dict[str, Any]]:
    """把模型输出收敛成"每张卡恰好一个决定"。"""
    known = {card["card_id"] for card in cards}
    seen: set[str] = set()
    result: list[dict[str, Any]] = []
    for item in decisions:
        if not isinstance(item, dict):
            raise ServiceUnavailable("动作表里有非对象项")
        raw_ids = item.get("card_ids")
        if isinstance(raw_ids, str):
            raw_ids = [raw_ids]
        if not isinstance(raw_ids, list) or not raw_ids:
            raise ServiceUnavailable("动作表里有决定没有指明卡片")
        card_ids = [str(one) for one in raw_ids]
        unknown = [one for one in card_ids if one not in known]
        if unknown:
            raise ServiceUnavailable(f"动作表引用了不在本批的卡片：{','.join(unknown)}")
        duplicated = [one for one in card_ids if one in seen]
        if duplicated:
            raise ServiceUnavailable(f"同一张卡被重复判断：{','.join(duplicated)}")
        action = str(item.get("action") or "")
        if action not in {"new", "merge", "skip"}:
            raise ServiceUnavailable(f"动作 {action or '(空)'} 不在 new/merge/skip 之内")
        entry: dict[str, Any] = {
            "card_ids": card_ids, "action": action,
            "reason": str(item.get("reason") or "")[:200],
            "title": None, "body": None, "target_t3_id": None,
        }
        if action in {"new", "merge"}:
            title = " ".join(str(item.get("title") or "").split()).strip()
            body = str(item.get("body") or "").strip()
            if not title or len(title) > _MAX_TITLE:
                raise ServiceUnavailable("模型给出的认知标题为空或过长")
            if not body or len(body) > _MAX_BODY:
                raise ServiceUnavailable("模型给出的认知正文为空或过长")
            entry["title"], entry["body"] = title, body
        if action == "merge":
            target = str(item.get("target_t3_id") or "")
            if target not in t3_ids:
                raise ServiceUnavailable(f"合并目标不在现有认知里：{target or '(空)'}")
            entry["target_t3_id"] = target
        seen.update(card_ids)
        result.append(entry)
    for card in cards:
        if card["card_id"] not in seen:
            result.append({
                "card_ids": [card["card_id"]], "action": "skip",
                "reason": "模型未给出结论，按不值得形成认知处理",
                "title": None, "body": None, "target_t3_id": None,
            })
    return result


# ── 执行 ──────────────────────────────────────────────────────────


def _target_chat_source(conn, entity_id: str, revision_id: str) -> str | None:
    row = conn.execute(
        "SELECT source_user_message_id FROM daily_self_awareness_chat_sources "
        "WHERE self_awareness_id=? AND revision_id=? ORDER BY source_user_message_id LIMIT 1",
        (entity_id, revision_id),
    ).fetchone()
    return None if row is None else str(row[0])




@memory_prompts.scoped("reflection")
def run_review(
    settings: Settings, persona_id: str, card_ids: list[str], *,
    now: str | None = None,
) -> dict[str, Any]:
    """跑一轮用户整理：选卡 → 一次模型判断 → 落结论与产物。"""
    if not isinstance(card_ids, list) or not card_ids:
        raise InvalidRequest("请先选择要整理的反思卡")
    ordered = list(dict.fromkeys(str(one) for one in card_ids))
    if len(ordered) != len(card_ids):
        raise InvalidRequest("同一张卡不能重复提交")
    if len(ordered) > MAX_BATCH_CARDS:
        raise InvalidRequest(f"一次最多整理 {MAX_BATCH_CARDS} 张反思卡")

    conn = connect(settings.db_path)
    try:
        marks = ",".join("?" for _ in ordered)
        rows = conn.execute(
            "SELECT card.id,card.title,card.created_at,card.card_type,card.status,"
            "revision.id AS revision_id,revision.relative_path,revision.sha256 "
            "FROM daily_emotion_cards card "
            "JOIN daily_emotion_card_revisions revision "
            "ON revision.id=card.current_revision_id AND revision.state='current' "
            f"WHERE card.id IN ({marks}) AND card.persona_id=?",
            (*ordered, persona_id),
        ).fetchall()
        found = {str(row["id"]): row for row in rows}
        missing = [card_id for card_id in ordered if card_id not in found]
        if missing:
            raise NotFound(f"心语卡不存在或不属于当前人格：{','.join(missing)}")
        for card_id in ordered:
            row = found[card_id]
            if str(row["card_type"]) != "reflection":
                raise InvalidRequest(f"心语卡 {card_id} 不是反思卡，不参与认知整理")
            if str(row["status"]) != "active":
                raise InvalidRequest(f"心语卡 {card_id} 状态不允许整理")

        cards: list[dict[str, Any]] = []
        for card_id in ordered:
            row = found[card_id]
            cards.append({
                "card_id": card_id,
                "title": str(row["title"]),
                "created_at": str(row["created_at"]),
                "card_revision_id": str(row["revision_id"]),
                "body": _card_body(settings, row),
            })
        revisions = {card["card_id"]: card["card_revision_id"] for card in cards}

        review_id = new_id("reflrev")
        conn.execute(
            "INSERT INTO daily_reflection_reviews "
            "(id,persona_id,status,card_count,model,prompt_version,started_at) "
            "VALUES (?,?,'running',?,?,?,?)",
            (review_id, persona_id, len(cards), "", PROMPT_VERSION, now or utcnow_iso()),
        )
        conn.commit()
    finally:
        conn.close()

    try:
        profile = get_chat_profile(settings, ROLE)
        background = daily_cognition_context.build_background(settings, persona_id)
        system_content = (background + "\n\n" if background else "") + memory_prompts.current("reflection")
        ceiling = character_capacity(profile) - _PROMPT_RESERVE_CHARS
        t3_rows = _active_t3_rows(settings, persona_id)
        t3_text = _t3_text(settings, t3_rows, ceiling, system_len=len(system_content))
        fitted = _fit_cards(cards, t3_text, profile, system_len=len(system_content))
        messages = [
            {"role": "system", "content": system_content},
            {"role": "user", "content":
                "## 待整理的反思心语卡\n" + _card_lines(fitted) +
                "\n\n## 已有认知（可 merge 进其中一条）\n" + t3_text},
        ]
        memory_prompts.check_capacity(profile, messages)
        value = _extract_json(_request(profile, messages))
        raw = value.get("decisions")
        if not isinstance(raw, list) or not raw:
            raise ServiceUnavailable("模型没有给出任何结论")
        decisions = _normalize(raw, cards, {str(row["id"]) for row in t3_rows})

        prepared = {
            index: daily_memory_store.prepare_revision(
                settings, persona_id, 't3', decision['title'], decision['body'],
                entity_id=decision['target_t3_id'] if decision['action']=='merge' else None)
            for index,decision in enumerate(decisions) if decision['action'] in {'new','merge'}
        }
        expected_targets = {row['id']:row['current_revision_id'] for row in t3_rows}
        conn = connect(settings.db_path)
        try:
            with tx(conn):
                # 模型跑的过程中用户可能改了卡：结论基于旧正文的，改成 skip 留痕，
                # 不计为整理过（items 里的 revision 与当前不符，下次仍会进待整理）。
                latest = {str(row[0]): (str(row[1]), str(row[2])) for row in conn.execute(
                    "SELECT id,current_revision_id,status FROM daily_emotion_cards "
                    f"WHERE id IN ({','.join('?' for _ in cards)}) AND persona_id=?",
                    (*[card["card_id"] for card in cards], persona_id),
                ).fetchall()}
                for index, decision in enumerate(decisions):
                    drifted = [
                        card_id for card_id in decision["card_ids"]
                        if latest.get(card_id) != (revisions[card_id], "active")
                    ]
                    if drifted:
                        decisions[index] = {
                            **decision, "action": "skip", "title": None, "body": None,
                            "target_t3_id": None,
                            "reason": "卡片在整理期间被修改，本轮不作判断",
                        }

                for index, decision in enumerate(decisions):
                    produced_id: str | None = None
                    if decision["action"] == "new":
                        key = "reflrev-" + hashlib.sha256(
                            f"{review_id}:new:{index}".encode()).hexdigest()
                        created = awareness._save_revision(  # noqa: SLF001
                            settings, persona_id, decision["title"], decision["body"], key,
                            entity_id=None, expected_revision_id=None,
                            origin="reflection",
                            card_source_ids=decision["card_ids"],
                            _prepared=prepared[index], _conn=conn,
                        )
                        produced_id = str(created["id"])
                    elif decision["action"] == "merge":
                        target_id = str(decision["target_t3_id"])
                        target = conn.execute(
                            "SELECT origin,status,current_revision_id FROM daily_self_awareness "
                            "WHERE id=? AND persona_id=?", (target_id, persona_id),
                        ).fetchone()
                        if target is None or str(target["status"]) != "active":
                            raise Conflict("合并目标已不可用，请重新提交")
                        target_origin = str(target["origin"])
                        target_revision = str(target["current_revision_id"])
                        if target_revision != expected_targets[target_id]:
                            raise Conflict('合并目标在整理期间已更新，请重新提交')
                        chat_source = (_target_chat_source(conn, target_id, target_revision)
                                       if target_origin == "chat" else None)
                        if target_origin == "chat" and not chat_source:
                            raise Conflict("合并目标缺少对话出处，无法并入")
                        key = "reflrev-" + hashlib.sha256(
                            f"{review_id}:merge:{index}".encode()).hexdigest()
                        updated = awareness._save_revision(  # noqa: SLF001
                            settings, persona_id, decision["title"], decision["body"], key,
                            entity_id=target_id, expected_revision_id=target_revision,
                            origin=target_origin,
                            chat_source_user_message_id=chat_source,
                            card_source_ids=decision["card_ids"],
                            _prepared=prepared[index], _conn=conn,
                        )
                        produced_id = str(updated["id"])
                        expected_targets[target_id] = updated['revision_id']

                    for card_id in decision["card_ids"]:
                        conn.execute(
                            "INSERT INTO daily_reflection_review_items "
                            "(review_id,persona_id,card_id,card_revision_id,action,"
                            "target_t3_id,produced_t3_id,reason,created_at) "
                            "VALUES (?,?,?,?,?,?,?,?,?)",
                            (review_id, persona_id, card_id, revisions[card_id],
                             decision["action"], decision["target_t3_id"],
                             produced_id, decision["reason"], utcnow_iso()),
                        )
                conn.execute(
                    "UPDATE daily_reflection_reviews SET status='done',model=?,finished_at=? "
                    "WHERE id=? AND status='running'",
                    (str(profile.get("model") or ""), utcnow_iso(), review_id),
                )
        finally:
            conn.close()
    except Exception as exc:
        conn = connect(settings.db_path)
        try:
            with tx(conn):
                conn.execute(
                    "UPDATE daily_reflection_reviews SET status='aborted',error=?,finished_at=? "
                    "WHERE id=? AND status='running'",
                    (str(exc)[:500], utcnow_iso(), review_id),
                )
        finally:
            conn.close()
        raise

    return read_review(settings, review_id)
