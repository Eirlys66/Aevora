"""原子记忆：权威修订存储、严格校验、不可变批次快照与心语卡挂靠。

工程契约：
- 数据库修订表（``daily_atomic_memory_revisions``）是当前正文与历史版本的唯一权威源；
  按 ``batch_id`` 落盘的快照文件仅为原始蒸馏不可变留底，不随人工编辑重写。
- 人工编辑产生新修订时，在同一短写事务内清空主表 ``absorbed_in_revision = NULL``
  并将 ``triage_status`` 重置为 ``pending``（保留 ``topic_id`` 作参考），让新版重获
  夜间审阅资格；旧版处置记录保留在带修订号的历史表中。
- 删除原子记忆不反向作废所属整理批次，已整理进度由成功冻结范围独立决定。
- 心语卡挂靠原子记忆（``daily_atomic_memory_emotion_cards``）与主题挂靠
  同事务核验“一张心语卡至多挂一个对象”的互斥约束。
"""

from __future__ import annotations

from . import daily_memory_store

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, InvalidRequest, NotFound
from ..ids import new_id

MAX_CUES = 4
MAX_CUE_CHARS = 40
MAX_ENTITIES = 12
MAX_SOURCES_PER_ATOMIC = 16
MAX_CONTENT_CHARS = 1200

VALID_DATE_PRECISIONS = ("day", "month", "year", "range", "unknown")
VALID_EPISTEMIC = ("confirmed", "reported", "suggestion", "speculation")
VALID_TRIAGE_STATUS = ("pending", "assigned", "standalone")

_RE_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_RE_MONTH = re.compile(r"^\d{4}-\d{2}$")
_RE_YEAR = re.compile(r"^\d{4}$")

# 常见的单字中文别名作为独立称呼/主语时两侧可能出现的边界字符（避免误杀“凌晨”这类词）。
_SINGLE_CJK_LEFT_BOUNDARY = r"(?:^|[\s，。！？、：；“”‘’（）()《》【】\[\]—\-·和跟与陪给对向帮让把被叫喊问说])"
_SINGLE_CJK_RIGHT_BOUNDARY = r"(?:$|[\s，。！？、：；“”‘’（）()《》【】\[\]—\-·的说问笑哭想讲聊提到决定觉得表示要去在有是又也还都就和跟与])"


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _is_cjk_char(ch: str) -> bool:
    return "\u3400" <= ch <= "\u9fff"


def validate_event_date(
    event_date: str | None,
    precision: str | None = None,
    event_date_end: str | None = None,
) -> tuple[str | None, str, str | None]:
    """校验并规范化事件日期与精度；严禁为 month/year/unknown 伪造具体日期。"""
    raw = str(event_date or "").strip() or None
    raw_end = str(event_date_end or "").strip() or None
    prec = str(precision or "").strip().lower()

    if raw is None:
        return None, "unknown", None

    if not prec or prec not in VALID_DATE_PRECISIONS:
        if raw_end:
            prec = "range"
        elif _RE_DAY.match(raw):
            prec = "day"
        elif _RE_MONTH.match(raw):
            prec = "month"
        elif _RE_YEAR.match(raw):
            prec = "year"
        else:
            return None, "unknown", None

    if prec == "unknown":
        return None, "unknown", None

    if prec == "day":
        if not _RE_DAY.match(raw):
            return None, "unknown", None
        try:
            datetime.strptime(raw, "%Y-%m-%d")
        except ValueError:
            return None, "unknown", None
        return raw, "day", None

    if prec == "month":
        if _RE_DAY.match(raw):
            raw = raw[:7]
        if not _RE_MONTH.match(raw):
            return None, "unknown", None
        month = int(raw[5:7])
        if not 1 <= month <= 12:
            return None, "unknown", None
        return raw, "month", None

    if prec == "year":
        if _RE_DAY.match(raw) or _RE_MONTH.match(raw):
            raw = raw[:4]
        if not _RE_YEAR.match(raw):
            return None, "unknown", None
        return raw, "year", None

    # Range endpoints may retain year/month precision. Compare the earliest
    # possible start with the latest possible end; never invent a stored day.
    def bounds(value):
        import calendar
        if not value or not (_RE_DAY.match(value) or _RE_MONTH.match(value) or _RE_YEAR.match(value)):
            return None
        try:
            parts = [int(part) for part in value.split("-")]
            year = parts[0]
            month = parts[1] if len(parts) > 1 else 1
            day = parts[2] if len(parts) > 2 else 1
            start = datetime(year, month, day)
            end_month = month if len(parts) > 1 else 12
            end_day = day if len(parts) > 2 else calendar.monthrange(year, end_month)[1]
            return start, datetime(year, end_month, end_day)
        except ValueError:
            return None
    start, end = bounds(raw), bounds(raw_end)
    if start is None:
        return None, "unknown", None
    if end is None or start[0] > end[1]:
        return validate_event_date(raw, None, None)
    return raw, "range", raw_end


def validate_epistemic_status(
    raw: str | None,
    *,
    source_kinds: set[str] | None = None,
) -> str:
    """校验认知事实状态；仅助手单方发言时不得自动标为 confirmed。"""
    val = str(raw or "reported").strip().lower()
    if val not in VALID_EPISTEMIC:
        val = "reported"
    if val == "confirmed" and source_kinds is not None and source_kinds == {"assistant"}:
        return "suggestion"
    return val


def _cue_contains_forbidden(cue: str, blocked_names: list[str]) -> bool:
    for name in blocked_names:
        token = name.strip()
        if not token:
            continue
        if token.isascii():
            pat = r"(?<![A-Za-z0-9_])" + re.escape(token) + r"(?![A-Za-z0-9_])"
            if re.search(pat, cue, re.I):
                return True
            continue
        if len(token) == 1 and _is_cjk_char(token):
            # 中文单字别名不做裸子串匹配，防止如“凌”误杀“凌晨被惊醒”。
            pat = _SINGLE_CJK_LEFT_BOUNDARY + re.escape(token) + _SINGLE_CJK_RIGHT_BOUNDARY
            if re.search(pat, cue):
                return True
            continue
        if token.casefold() in cue.casefold():
            return True
    return False


def validate_cues(
    raw_cues: Any,
    *,
    forbidden_names: list[str] | tuple[str, ...] = (),
) -> list[str]:
    """过滤并校验 0～4 条 ≤40 字线索，参照 Serein 禁名规则且防单字中文误杀。"""
    if not isinstance(raw_cues, list):
        return []
    blocked: list[str] = ["User", "AI"]
    for item in forbidden_names:
        val = str(item or "").strip()
        if val and val not in blocked:
            blocked.append(val)
    result: list[str] = []
    for raw in raw_cues:
        if not isinstance(raw, str):
            continue
        cue = " ".join(raw.split()).strip()
        if len(cue) < 2 or len(cue) > MAX_CUE_CHARS:
            continue
        if _cue_contains_forbidden(cue, blocked):
            continue
        if cue not in result:
            result.append(cue)
        if len(result) >= MAX_CUES:
            break
    return result


def validate_entities(
    raw_entities: Any,
    *,
    content: str,
    source_texts: list[str] | tuple[str, ...] = (),
) -> list[str]:
    """逐字核对实体必须在原子记忆正文或对应 T0 原话中真实出现，否则剔除。"""
    if not isinstance(raw_entities, list):
        return []
    haystack = "\n".join([content, *[str(t or "") for t in source_texts]])
    haystack_fold = haystack.casefold()
    result: list[str] = []
    for raw in raw_entities:
        if not isinstance(raw, str):
            continue
        ent = " ".join(raw.split()).strip()
        if not ent or len(ent) > 64:
            continue
        if ent not in haystack and ent.casefold() not in haystack_fold:
            continue
        if ent not in result:
            result.append(ent)
        if len(result) >= MAX_ENTITIES:
            break
    return result


def validate_source_refs(
    raw_refs: Any,
    *,
    frozen_messages: list[dict[str, Any]],
) -> list[dict[str, str]]:
    """严格校验来源引用：必须属于本批冻结范围且区分 user / assistant 类型。

    允许模型输入 ``{"kind": "user"|"assistant", "message_id": "..."}`` 或纯字符串 ID。
    """
    by_id: dict[str, dict[str, Any]] = {}
    for item in frozen_messages:
        mid = str(item.get("message_id") or "").strip()
        if mid:
            by_id[mid] = item

    if not isinstance(raw_refs, list):
        raise ValueError("原子记忆来源引用必须是数组")
    seen: set[tuple[str, str]] = set()
    validated: list[dict[str, str]] = []
    for raw in raw_refs:
        if isinstance(raw, dict):
            mid = str(raw.get("message_id") or raw.get("id") or "").strip()
            declared_kind = str(raw.get("kind") or "").strip().lower() or None
        elif isinstance(raw, str):
            mid = raw.strip()
            declared_kind = None
        else:
            raise ValueError("原子记忆来源引用格式无效")
        if not mid or mid not in by_id:
            raise ValueError(f"原子记忆引用了不在本批冻结范围内的来源：{mid or '<empty>'}")
        frozen = by_id[mid]
        actual_kind = str(frozen.get("kind") or "").strip().lower()
        if actual_kind not in ("user", "assistant"):
            raise ValueError(f"原子记忆来源类型无效：{mid}")
        if declared_kind is not None and declared_kind != actual_kind:
            raise ValueError(f"原子记忆来源类型与冻结范围不匹配：{mid} ({declared_kind} != {actual_kind})")
        key = (actual_kind, mid)
        if key in seen:
            continue
        seen.add(key)
        validated.append({
            "kind": actual_kind,
            "message_id": mid,
            "content_sha256": str(
                frozen.get("content_sha256") or _sha256_text(str(frozen.get("content") or ""))
            ),
            "turn_id": str(frozen.get("turn_id") or ""),
        })
        if len(validated) >= MAX_SOURCES_PER_ATOMIC:
            break
    return validated


def batch_snapshot_relpath(persona_id: str, batch_id: str) -> str:
    return f"{persona_id}/atomic_batches/{batch_id}.json"


def materialize_batch_snapshot(
    settings: Settings,
    *,
    persona_id: str,
    batch_id: str,
    payload: dict[str, Any],
) -> tuple[str, str]:
    """在数据库写事务外幂等落盘不可变批次蒸馏快照，返回 (relative_path, sha256)。"""
    rel = batch_snapshot_relpath(persona_id, batch_id)
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    sha = _sha256_text(text)
    daily_memory_store._atomic_write(daily_memory_store._memory_root(settings), rel, text, sha)
    return rel, sha


def insert_batch_atomic_memories_tx(
    conn,
    settings: Settings,
    *,
    batch_id: str,
    persona_id: str,
    conversation_id: str,
    items: list[dict[str, Any]],
    frozen_assets_by_turn: dict[str, list[dict[str, Any]]] | None = None,
    now: str | None = None,
    enqueue_index: bool = True,
) -> list[dict[str, Any]]:
    """在调用方已开启的短写事务中幂等写入一批原子记忆（含修订、来源、图片与索引登记）。"""
    stamp = now or utcnow_iso()
    created: list[dict[str, Any]] = []
    assets_map = frozen_assets_by_turn or {}

    for ordinal, item in enumerate(items):
        existing = conn.execute(
            "SELECT id, current_revision_id FROM daily_atomic_memories "
            "WHERE batch_id=? AND item_ordinal=?",
            (batch_id, ordinal),
        ).fetchone()
        if existing is not None:
            created.append({
                "id": str(existing["id"]),
                "revision_id": str(existing["current_revision_id"]),
                "item_ordinal": ordinal,
            })
            continue

        content = str(item["content"]).strip()
        if not content:
            raise InvalidRequest(f"原子记忆第 {ordinal} 条正文为空")
        if len(content) > MAX_CONTENT_CHARS:
            raise InvalidRequest(
                f"原子记忆第 {ordinal} 条正文 {len(content)} 字超过 {MAX_CONTENT_CHARS} 字上限，拒绝截断发布"
            )
        content_sha = _sha256_text(content)

        domain_id = str(item["domain_id"]).strip()
        spoken_at = str(item.get("spoken_at") or stamp)
        event_date, precision, event_date_end = validate_event_date(
            item.get("event_date"),
            item.get("event_date_precision"),
            item.get("event_date_end"),
        )
        source_refs = list(item.get("sources") or [])
        source_kinds = {str(ref["kind"]) for ref in source_refs if ref.get("kind")}
        epistemic = validate_epistemic_status(
            item.get("epistemic_status"), source_kinds=source_kinds or None,
        )
        cues = list(item.get("cues") or [])[:MAX_CUES]
        entities = list(item.get("entities") or [])[:MAX_ENTITIES]
        importance = float(item.get("importance", 0.5))
        importance = max(0.0, min(1.0, importance))

        atomic_id = new_id("atom")
        rev_id = new_id("atomrev")

        conn.execute(
            "INSERT INTO daily_atomic_memories "
            "(id,batch_id,item_ordinal,persona_id,conversation_id,status,"
            "current_revision_id,domain_id,spoken_at,unresolved,topic_id,"
            "absorbed_in_revision,triage_status,nightly_reviewed_revision_id,"
            "nightly_reviewed_at,created_at,updated_at) "
            "VALUES (?,?,?,?,?,'active',?,?,?,0,NULL,NULL,'pending',NULL,NULL,?,?)",
            (atomic_id, batch_id, ordinal, persona_id, conversation_id,
             rev_id, domain_id, spoken_at, stamp, stamp),
        )
        conn.execute(
            "INSERT INTO daily_atomic_memory_revisions "
            "(id,atomic_memory_id,persona_id,revision_no,state,content,content_sha256,"
            "event_date,event_date_precision,event_date_end,epistemic_status,"
            "cues_json,entities_json,importance,edit_origin,created_at) "
            "VALUES (?,?,?,1,'current',?,?,?,?,?,?,?,?,?,'distill',?)",
            (
                rev_id, atomic_id, persona_id, content, content_sha,
                event_date, precision, event_date_end, epistemic,
                json.dumps(cues, ensure_ascii=False),
                json.dumps(entities, ensure_ascii=False),
                importance, stamp,
            ),
        )

        referenced_keys: set[str] = set()
        for src_idx, ref in enumerate(source_refs[:MAX_SOURCES_PER_ATOMIC]):
            kind = str(ref["kind"])
            mid = str(ref["message_id"])
            src_sha = str(ref["content_sha256"])
            user_mid = mid if kind == "user" else None
            asst_mid = mid if kind == "assistant" else None
            conn.execute(
                "INSERT INTO daily_atomic_memory_sources "
                "(atomic_memory_id,revision_id,persona_id,ordinal,"
                "source_user_message_id,source_assistant_message_id,"
                "source_content_sha256,created_at) VALUES (?,?,?,?,?,?,?,?)",
                (atomic_id, rev_id, persona_id, src_idx, user_mid, asst_mid, src_sha, stamp),
            )
            if ref.get("turn_id"):
                referenced_keys.add(f"turn:{ref['turn_id']}")
            referenced_keys.add(f"msg:{mid}")

        # 冻结图片附件精确绑定（asset_id + sha256 + extraction_version）。
        seen_assets: set[str] = set()
        for rkey in referenced_keys:
            for asset in assets_map.get(rkey, assets_map.get(rkey.removeprefix("turn:"), ())):
                aid = str(asset.get("asset_id") or asset.get("id") or "").strip()
                asha = str(asset.get("sha256") or "").strip()
                if not aid or len(asha) != 64 or aid in seen_assets:
                    continue
                seen_assets.add(aid)
                conn.execute(
                    "INSERT INTO daily_atomic_memory_assets "
                    "(atomic_memory_id,revision_id,persona_id,asset_id,asset_sha256,"
                    "extraction_version,created_at) VALUES (?,?,?,?,?,?,?)",
                    (atomic_id, rev_id, persona_id, aid, asha,
                     str(asset.get("extraction_version") or ""), stamp),
                )

        if enqueue_index:
            from . import daily_recall_index
            daily_recall_index.enqueue_for_atomic_memory(conn, settings, atomic_id)

        created.append({
            "id": atomic_id,
            "revision_id": rev_id,
            "item_ordinal": ordinal,
            "content_sha256": content_sha,
        })
    return created


def _load_cognition_introspect_map(
    conn, persona_id: str, rows: list[Any]
) -> dict[str, dict[str, Any]]:
    """Batch-load nightly cognition introspect screening & linked T3 status for atomic memories."""
    if not rows:
        return {}
    atomic_ids = [str(r["id"]) for r in rows]
    rev_by_id = {str(r["id"]): str(r["revision_id"]) for r in rows}
    placeholders = ",".join("?" for _ in atomic_ids)
    screened_at_map: dict[str, str] = {}
    t3_links_map: dict[str, list[tuple[str, str]]] = {aid: [] for aid in atomic_ids}
    try:
        for sr in conn.execute(
            f"SELECT atomic_memory_id, revision_id, screened_at "
            f"FROM daily_cognition_screened_atoms "
            f"WHERE persona_id=? AND atomic_memory_id IN ({placeholders})",
            (persona_id, *atomic_ids),
        ):
            aid = str(sr["atomic_memory_id"])
            if str(sr["revision_id"]) == rev_by_id.get(aid):
                screened_at_map[aid] = str(sr["screened_at"])
    except Exception:
        pass
    try:
        for lr in conn.execute(
            f"SELECT sas.atomic_memory_id, sa.id AS t3_id, sa.title AS t3_title "
            f"FROM daily_self_awareness_atomic_sources sas "
            f"JOIN daily_self_awareness sa ON sa.id = sas.self_awareness_id "
            f"WHERE sa.persona_id=? AND sa.status='active' "
            f"AND sas.atomic_memory_id IN ({placeholders}) "
            f"ORDER BY sa.updated_at DESC, sa.id ASC",
            (persona_id, *atomic_ids),
        ):
            aid = str(lr["atomic_memory_id"])
            pair = (str(lr["t3_id"]), str(lr["t3_title"]))
            if aid in t3_links_map and pair not in t3_links_map[aid]:
                t3_links_map[aid].append(pair)
    except Exception:
        pass

    result: dict[str, dict[str, Any]] = {}
    for aid in atomic_ids:
        links = t3_links_map.get(aid, [])
        screened_at = screened_at_map.get(aid)
        if links:
            status_val = "linked_t3"
        elif screened_at:
            status_val = "screened"
        else:
            status_val = "unscreened"
        result[aid] = {
            "cognition_introspect_status": status_val,
            "cognition_screened_at": screened_at,
            "cognition_t3_ids": [p[0] for p in links],
            "cognition_t3_titles": [p[1] for p in links],
        }
    return result


def _row_to_atomic(conn, row, *, sources=None, assets=None, cognition: dict[str, Any] | None = None) -> dict[str, Any]:
    atomic_id = str(row["id"])
    rev_id = str(row["revision_id"])
    if sources is None:
        sources = conn.execute(
            "SELECT ordinal, source_user_message_id, source_assistant_message_id, source_content_sha256 "
            "FROM daily_atomic_memory_sources WHERE revision_id=? ORDER BY ordinal ASC",
            (rev_id,),
        ).fetchall()
    if assets is None:
        assets = conn.execute(
            "SELECT asset_id, asset_sha256, extraction_version "
            "FROM daily_atomic_memory_assets WHERE revision_id=? ORDER BY id ASC",
            (rev_id,),
        ).fetchall()
    return {
        "id": atomic_id,
        "batch_id": None if row["batch_id"] is None else str(row["batch_id"]),
        "item_ordinal": row["item_ordinal"],
        "persona_id": str(row["persona_id"]),
        "conversation_id": None if row["conversation_id"] is None else str(row["conversation_id"]),
        "status": str(row["status"]),
        "domain_id": str(row["domain_id"]),
        "domain_name": str(row["domain_name"]),
        "domain_system_key": None if row["domain_system_key"] is None else str(row["domain_system_key"]),
        "spoken_at": str(row["spoken_at"]),
        "topic_id": None if row["topic_id"] is None else str(row["topic_id"]),
        "absorbed_in_revision": None if row["absorbed_in_revision"] is None else str(row["absorbed_in_revision"]),
        "triage_status": str(row["triage_status"]),
        "revision_id": rev_id,
        "revision_no": int(row["revision_no"]),
        "revision_state": str(row["revision_state"]),
        "content": str(row["content"]),
        "content_sha256": str(row["content_sha256"]),
        "event_date": None if row["event_date"] is None else str(row["event_date"]),
        "event_date_precision": str(row["event_date_precision"]),
        "event_date_end": None if row["event_date_end"] is None else str(row["event_date_end"]),
        "epistemic_status": str(row["epistemic_status"]),
        "cues": json.loads(str(row["cues_json"] or "[]")),
        "entities": json.loads(str(row["entities_json"] or "[]")),
        "importance": float(row["importance"]),
        "edit_origin": str(row["edit_origin"]),
        "sources": [
            {
                "ordinal": int(s["ordinal"]),
                "kind": "user" if s["source_user_message_id"] is not None else "assistant",
                "message_id": str(s["source_user_message_id"] or s["source_assistant_message_id"]),
                "content_sha256": str(s["source_content_sha256"]),
            }
            for s in sources
        ],
        "assets": [
            {
                "asset_id": str(a["asset_id"]),
                "asset_sha256": str(a["asset_sha256"]),
                "extraction_version": str(a["extraction_version"]),
            }
            for a in assets
        ],
        "cognition_introspect_status": (cognition or {}).get("cognition_introspect_status", "unscreened"),
        "cognition_screened_at": (cognition or {}).get("cognition_screened_at"),
        "cognition_t3_ids": (cognition or {}).get("cognition_t3_ids", []),
        "cognition_t3_titles": (cognition or {}).get("cognition_t3_titles", []),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }


def read_atomic_memory(
    settings: Settings,
    atomic_memory_id: str,
    *,
    persona_id: str | None = None,
    revision_id: str | None = None,
) -> dict[str, Any]:
    conn = connect(settings.db_path)
    try:
        if revision_id is None:
            sql = (
                "SELECT m.*, d.name AS domain_name, d.system_key AS domain_system_key, "
                "r.id AS revision_id, r.revision_no, r.state AS revision_state, "
                "r.content, r.content_sha256, r.event_date, r.event_date_precision, "
                "r.event_date_end, r.epistemic_status, r.cues_json, r.entities_json, "
                "r.importance, r.edit_origin "
                "FROM daily_atomic_memories m "
                "JOIN daily_domains d ON d.id = m.domain_id "
                "JOIN daily_atomic_memory_revisions r ON r.id = m.current_revision_id "
                "WHERE m.id=?"
            )
            params: list[Any] = [atomic_memory_id]
        else:
            sql = (
                "SELECT m.*, d.name AS domain_name, d.system_key AS domain_system_key, "
                "r.id AS revision_id, r.revision_no, r.state AS revision_state, "
                "r.content, r.content_sha256, r.event_date, r.event_date_precision, "
                "r.event_date_end, r.epistemic_status, r.cues_json, r.entities_json, "
                "r.importance, r.edit_origin "
                "FROM daily_atomic_memories m "
                "JOIN daily_domains d ON d.id = m.domain_id "
                "JOIN daily_atomic_memory_revisions r ON r.id = ? AND r.atomic_memory_id = m.id "
                "WHERE m.id=?"
            )
            params = [revision_id, atomic_memory_id]
        if persona_id is not None:
            sql += " AND m.persona_id=?"
            params.append(persona_id)
        row = conn.execute(sql, tuple(params)).fetchone()
        if row is None:
            raise NotFound("原子记忆或指定修订不存在")
        cog_map = _load_cognition_introspect_map(conn, str(row["persona_id"]), [row])
        return _row_to_atomic(conn, row, cognition=cog_map.get(str(row["id"])))
    finally:
        conn.close()


def list_atomic_memories(
    settings: Settings,
    persona_id: str,
    *,
    domain_id: str | None = None,
    status: str = "active",
    triage_status: str | None = None,
    cognition_status: str | None = None,
    q: str = "",
    offset: int = 0,
    limit: int = 25,
) -> dict[str, Any]:
    conn = connect(settings.db_path)
    try:
        where = ["m.persona_id=?"]
        params: list[Any] = [persona_id]
        if status:
            where.append("m.status=?")
            params.append(status)
        if domain_id:
            where.append("m.domain_id=?")
            params.append(domain_id)
        if triage_status:
            where.append("m.triage_status=?")
            params.append(triage_status)
        if cognition_status == "linked_t3":
            where.append(
                "EXISTS (SELECT 1 FROM daily_self_awareness_atomic_sources sas "
                "JOIN daily_self_awareness sa ON sa.id = sas.self_awareness_id "
                "WHERE sas.atomic_memory_id = m.id AND sa.persona_id = m.persona_id AND sa.status = 'active')"
            )
        elif cognition_status == "screened":
            where.append(
                "(EXISTS (SELECT 1 FROM daily_cognition_screened_atoms cs "
                "WHERE cs.persona_id = m.persona_id AND cs.atomic_memory_id = m.id AND cs.revision_id = m.current_revision_id) "
                "OR EXISTS (SELECT 1 FROM daily_self_awareness_atomic_sources sas "
                "JOIN daily_self_awareness sa ON sa.id = sas.self_awareness_id "
                "WHERE sas.atomic_memory_id = m.id AND sa.persona_id = m.persona_id AND sa.status = 'active'))"
            )
        elif cognition_status == "unscreened":
            where.append(
                "NOT EXISTS (SELECT 1 FROM daily_cognition_screened_atoms cs "
                "WHERE cs.persona_id = m.persona_id AND cs.atomic_memory_id = m.id AND cs.revision_id = m.current_revision_id) "
                "AND NOT EXISTS (SELECT 1 FROM daily_self_awareness_atomic_sources sas "
                "JOIN daily_self_awareness sa ON sa.id = sas.self_awareness_id "
                "WHERE sas.atomic_memory_id = m.id AND sa.persona_id = m.persona_id AND sa.status = 'active')"
            )
        query_text = q.strip()
        if query_text:
            where.append("(r.content LIKE ? OR r.cues_json LIKE ? OR r.entities_json LIKE ?)")
            like = f"%{query_text}%"
            params.extend([like, like, like])
        clause = " AND ".join(where)
        total = int(conn.execute(
            f"SELECT COUNT(*) FROM daily_atomic_memories m "
            f"JOIN daily_atomic_memory_revisions r ON r.id = m.current_revision_id "
            f"WHERE {clause}",
            tuple(params),
        ).fetchone()[0])
        rows = conn.execute(
            f"SELECT m.*, d.name AS domain_name, d.system_key AS domain_system_key, "
            f"r.id AS revision_id, r.revision_no, r.state AS revision_state, "
            f"r.content, r.content_sha256, r.event_date, r.event_date_precision, "
            f"r.event_date_end, r.epistemic_status, r.cues_json, r.entities_json, "
            f"r.importance, r.edit_origin "
            f"FROM daily_atomic_memories m "
            f"JOIN daily_domains d ON d.id = m.domain_id "
            f"JOIN daily_atomic_memory_revisions r ON r.id = m.current_revision_id "
            f"WHERE {clause} "
            f"ORDER BY m.spoken_at DESC, m.id DESC LIMIT ? OFFSET ?",
            tuple([*params, max(1, min(limit, 100)), max(0, offset)]),
        ).fetchall()
        sources_by_revision = {str(r["revision_id"]): [] for r in rows}
        assets_by_revision = {str(r["revision_id"]): [] for r in rows}
        if rows:
            ids = tuple(sources_by_revision)
            placeholders = ",".join("?" for _ in ids)
            for source in conn.execute(
                f"SELECT * FROM daily_atomic_memory_sources WHERE revision_id IN ({placeholders}) "
                "ORDER BY ordinal ASC", ids,
            ):
                sources_by_revision[str(source["revision_id"])].append(source)
            for asset in conn.execute(
                f"SELECT * FROM daily_atomic_memory_assets WHERE revision_id IN ({placeholders}) "
                "ORDER BY id ASC", ids,
            ):
                assets_by_revision[str(asset["revision_id"])].append(asset)
        cog_map = _load_cognition_introspect_map(conn, persona_id, rows)
        return {"total": total, "items": [
            _row_to_atomic(conn, r, sources=sources_by_revision[str(r["revision_id"])],
                           assets=assets_by_revision[str(r["revision_id"])],
                           cognition=cog_map.get(str(r["id"]))) for r in rows
        ]}
    finally:
        conn.close()


def list_atomic_memory_revisions(
    settings: Settings, persona_id: str, atomic_memory_id: str,
) -> list[dict[str, Any]]:
    conn = connect(settings.db_path)
    try:
        exists = conn.execute(
            "SELECT 1 FROM daily_atomic_memories WHERE id=? AND persona_id=?",
            (atomic_memory_id, persona_id),
        ).fetchone()
        if exists is None:
            raise NotFound("原子记忆不存在或不属于该人格")
        rows = conn.execute(
            "SELECT id, revision_no, state, content, content_sha256, event_date, "
            "event_date_precision, event_date_end, epistemic_status, cues_json, "
            "entities_json, importance, edit_origin, created_at "
            "FROM daily_atomic_memory_revisions "
            "WHERE atomic_memory_id=? AND persona_id=? ORDER BY revision_no DESC",
            (atomic_memory_id, persona_id),
        ).fetchall()
        return [
            {
                "revision_id": str(r["id"]),
                "revision_no": int(r["revision_no"]),
                "state": str(r["state"]),
                "content": str(r["content"]),
                "content_sha256": str(r["content_sha256"]),
                "event_date": r["event_date"],
                "event_date_precision": str(r["event_date_precision"]),
                "event_date_end": r["event_date_end"],
                "epistemic_status": str(r["epistemic_status"]),
                "cues": json.loads(str(r["cues_json"] or "[]")),
                "entities": json.loads(str(r["entities_json"] or "[]")),
                "importance": float(r["importance"]),
                "edit_origin": str(r["edit_origin"]),
                "created_at": str(r["created_at"]),
            }
            for r in rows
        ]
    finally:
        conn.close()


def revise_atomic_memory(
    settings: Settings,
    persona_id: str,
    atomic_memory_id: str,
    *,
    content: str,
    expected_revision_id: str | None = None,
    expected_sha256: str | None = None,
    domain_id: str | None = None,
    event_date: str | None = None,
    event_date_precision: str | None = None,
    event_date_end: str | None = None,
    epistemic_status: str | None = None,
    cues: list[str] | None = None,
    entities: list[str] | None = None,
    importance: float | None = None,
    enqueue_index: bool = True,
) -> dict[str, Any]:
    """人工编辑原子记忆：提交栅栏校验 + 写入新修订 + 清空旧吸收标记 + 重置 pending。"""
    cleaned = str(content or "").strip()
    if not cleaned:
        raise InvalidRequest("原子记忆正文不能为空")
    if len(cleaned) > MAX_CONTENT_CHARS:
        raise InvalidRequest(f"原子记忆正文不得超过 {MAX_CONTENT_CHARS} 字")
    new_sha = _sha256_text(cleaned)
    now = utcnow_iso()

    conn = connect(settings.db_path)
    try:
        with tx(conn):
            row = conn.execute(
                "SELECT m.*, r.id AS cur_rev_id, r.revision_no, r.content_sha256, "
                "r.event_date, r.event_date_precision, r.event_date_end, "
                "r.epistemic_status, r.cues_json, r.entities_json, r.importance "
                "FROM daily_atomic_memories m "
                "JOIN daily_atomic_memory_revisions r ON r.id = m.current_revision_id "
                "WHERE m.id=? AND m.persona_id=?",
                (atomic_memory_id, persona_id),
            ).fetchone()
            if row is None:
                raise NotFound("原子记忆不存在或不属于该人格")
            if str(row["status"]) == "deleted":
                raise Conflict("已删除的原子记忆不能修订")
            cur_rev_id = str(row["cur_rev_id"])
            cur_sha = str(row["content_sha256"])
            if expected_revision_id is not None and expected_revision_id != cur_rev_id:
                raise Conflict("原子记忆版本已变化，请刷新后再提交")
            if expected_sha256 is not None and expected_sha256 != cur_sha:
                raise Conflict("原子记忆内容哈希不匹配，请刷新后再提交")

            target_domain = str(row["domain_id"])
            if domain_id is not None and domain_id != target_domain:
                dom = conn.execute(
                    "SELECT id FROM daily_domains WHERE id=? AND persona_id=? AND status='active'",
                    (domain_id, persona_id),
                ).fetchone()
                if dom is None:
                    raise InvalidRequest("目标域不存在或不属于当前人格")
                target_domain = domain_id

            if event_date is not None or event_date_precision is not None or event_date_end is not None:
                ed, ep, ed_end = validate_event_date(
                    event_date if event_date is not None else row["event_date"],
                    event_date_precision if event_date_precision is not None else row["event_date_precision"],
                    event_date_end if event_date_end is not None else row["event_date_end"],
                )
                requested_precision = event_date_precision if event_date_precision is not None else row["event_date_precision"]
                if (requested_precision == "range" and ep != "range") or (
                    requested_precision in {"day", "month", "year"} and ep == "unknown"
                ):
                    raise InvalidRequest("事件日期无效：请检查日历日期及范围起止顺序")
            else:
                ed, ep, ed_end = row["event_date"], str(row["event_date_precision"]), row["event_date_end"]

            new_epi = (
                validate_epistemic_status(epistemic_status)
                if epistemic_status is not None else str(row["epistemic_status"])
            )
            new_cues = (
                [c.strip()[:MAX_CUE_CHARS] for c in cues if str(c).strip()][:MAX_CUES]
                if cues is not None else json.loads(str(row["cues_json"] or "[]"))
            )
            new_entities = (
                [e.strip()[:64] for e in entities if str(e).strip()][:MAX_ENTITIES]
                if entities is not None else json.loads(str(row["entities_json"] or "[]"))
            )
            new_imp = (
                max(0.0, min(1.0, float(importance)))
                if importance is not None else float(row["importance"])
            )

            next_no = int(row["revision_no"]) + 1
            new_rev_id = new_id("atomrev")

            conn.execute(
                "UPDATE daily_atomic_memory_revisions SET state='superseded' "
                "WHERE id=? AND state='current'",
                (cur_rev_id,),
            )
            conn.execute(
                "INSERT INTO daily_atomic_memory_revisions "
                "(id,atomic_memory_id,persona_id,revision_no,state,content,content_sha256,"
                "event_date,event_date_precision,event_date_end,epistemic_status,"
                "cues_json,entities_json,importance,edit_origin,created_at) "
                "VALUES (?,?,?,?,'current',?,?,?,?,?,?,?,?,?,'human',?)",
                (
                    new_rev_id, atomic_memory_id, persona_id, next_no,
                    cleaned, new_sha, ed, ep, ed_end, new_epi,
                    json.dumps(new_cues, ensure_ascii=False),
                    json.dumps(new_entities, ensure_ascii=False),
                    new_imp, now,
                ),
            )
            # 沿革复制来源与冻结图片附件到新修订。
            old_sources = conn.execute(
                "SELECT ordinal, source_user_message_id, source_assistant_message_id, source_content_sha256 "
                "FROM daily_atomic_memory_sources WHERE revision_id=? ORDER BY ordinal ASC",
                (cur_rev_id,),
            ).fetchall()
            for s in old_sources:
                conn.execute(
                    "INSERT INTO daily_atomic_memory_sources "
                    "(atomic_memory_id,revision_id,persona_id,ordinal,"
                    "source_user_message_id,source_assistant_message_id,"
                    "source_content_sha256,created_at) VALUES (?,?,?,?,?,?,?,?)",
                    (atomic_memory_id, new_rev_id, persona_id, s["ordinal"],
                     s["source_user_message_id"], s["source_assistant_message_id"],
                     s["source_content_sha256"], now),
                )
            old_assets = conn.execute(
                "SELECT asset_id, asset_sha256, extraction_version "
                "FROM daily_atomic_memory_assets WHERE revision_id=? ORDER BY id ASC",
                (cur_rev_id,),
            ).fetchall()
            for a in old_assets:
                conn.execute(
                    "INSERT INTO daily_atomic_memory_assets "
                    "(atomic_memory_id,revision_id,persona_id,asset_id,asset_sha256,"
                    "extraction_version,created_at) VALUES (?,?,?,?,?,?,?)",
                    (atomic_memory_id, new_rev_id, persona_id, a["asset_id"],
                     a["asset_sha256"], a["extraction_version"], now),
                )

            # v5 硬规则：修订后清空当前版吸收标记并重置 triage_status='pending'（保留 topic_id 作参考）。
            conn.execute(
                "UPDATE daily_atomic_memories "
                "SET current_revision_id=?, domain_id=?, absorbed_in_revision=NULL, "
                "triage_status='pending', updated_at=? "
                "WHERE id=? AND persona_id=?",
                (new_rev_id, target_domain, now, atomic_memory_id, persona_id),
            )

            if enqueue_index:
                from . import daily_recall_index
                daily_recall_index.enqueue_for_atomic_memory(conn, settings, atomic_memory_id)

        return read_atomic_memory(settings, atomic_memory_id, persona_id=persona_id)
    finally:
        conn.close()


def delete_atomic_memory(settings: Settings, persona_id: str, atomic_memory_id: str) -> dict[str, Any]:
    """软删除原子记忆：不反向作废所属整理批次，已整理进度保持不变。"""
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            row = conn.execute(
                "SELECT id, status FROM daily_atomic_memories WHERE id=? AND persona_id=?",
                (atomic_memory_id, persona_id),
            ).fetchone()
            if row is None:
                raise NotFound("原子记忆不存在或不属于该人格")
            if str(row["status"]) != "deleted":
                conn.execute(
                    "UPDATE daily_atomic_memories SET status='deleted', updated_at=? "
                    "WHERE id=? AND persona_id=?",
                    (now, atomic_memory_id, persona_id),
                )
                # 同步使派生召回索引失效（段落、FTS、线索向量三处派生数据）。
                conn.execute(
                    "UPDATE daily_recall_passages SET state='superseded' "
                    "WHERE source_kind='atomic_memory' AND entity_id=? AND state='active'",
                    (atomic_memory_id,),
                )
                conn.execute(
                    "DELETE FROM daily_recall_fts "
                    "WHERE source_kind='atomic_memory' AND entity_id=?",
                    (atomic_memory_id,),
                )
                conn.execute(
                    "DELETE FROM daily_recall_cue_embeddings WHERE atomic_memory_id=?",
                    (atomic_memory_id,),
                )
                conn.execute(
                    "UPDATE daily_recall_index_jobs SET status='superseded', updated_at=? "
                    "WHERE source_kind='atomic_memory' AND entity_id=? "
                    "AND status IN ('pending', 'retry')",
                    (now, atomic_memory_id),
                )
        return {"id": atomic_memory_id, "status": "deleted"}
    finally:
        conn.close()


def list_recent_atomic_titles(
    conn, persona_id: str, *, days: int = 3, limit: int = 15, now: str | None = None,
) -> list[dict[str, str]]:
    """返回近 N 天刚抽出的原子记忆摘要标题（首句截断）作为跨批整理轻参考。"""
    base_str = now or utcnow_iso()
    base = datetime.fromisoformat(base_str.replace("Z", "+00:00"))
    if base.tzinfo is None:
        base = base.replace(tzinfo=timezone.utc)
    cutoff = (base - timedelta(days=days)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    rows = conn.execute(
        "SELECT m.id, d.name AS domain_name, r.event_date, r.content "
        "FROM daily_atomic_memories m "
        "JOIN daily_domains d ON d.id = m.domain_id "
        "JOIN daily_atomic_memory_revisions r ON r.id = m.current_revision_id "
        "WHERE m.persona_id=? AND m.status='active' "
        "AND COALESCE(d.system_key,'')<>'private' AND m.created_at>=? "
        "ORDER BY m.spoken_at DESC, m.id DESC LIMIT ?",
        (persona_id, cutoff, max(1, limit)),
    ).fetchall()
    return [
        {
            "id": str(r["id"]),
            "domain": str(r["domain_name"]),
            "event_date": str(r["event_date"] or ""),
            "summary": str(r["content"]).strip()[:60],
        }
        for r in rows
    ]


def link_emotion_card_to_atomic_memory(
    settings: Settings,
    persona_id: str,
    atomic_memory_id: str,
    card_id: str,
    *,
    link_source: str = "live_dialogue",
) -> dict[str, Any]:
    """将心语卡挂靠到原子记忆：同事务核验一张卡至多挂一个对象（原子记忆 / 主题）。"""
    if link_source not in ("live_dialogue", "daily_archive"):
        raise InvalidRequest("无效的挂靠来源")
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            atom = conn.execute(
                "SELECT id, status FROM daily_atomic_memories WHERE id=? AND persona_id=?",
                (atomic_memory_id, persona_id),
            ).fetchone()
            if atom is None or str(atom["status"]) == "deleted":
                raise NotFound("原子记忆不存在或已删除")
            card = conn.execute(
                "SELECT id, status FROM daily_emotion_cards WHERE id=? AND persona_id=?",
                (card_id, persona_id),
            ).fetchone()
            if card is None or str(card["status"]) == "deleted":
                raise NotFound("心语卡不存在或已删除")

            # 幂等：若已挂同一原子记忆直接返回。
            existing_same = conn.execute(
                "SELECT 1 FROM daily_atomic_memory_emotion_cards "
                "WHERE atomic_memory_id=? AND card_id=?",
                (atomic_memory_id, card_id),
            ).fetchone()
            if existing_same is not None:
                return {"atomic_memory_id": atomic_memory_id, "card_id": card_id, "linked": True}

            # 互斥核验：不可同时挂在其他原子记忆或主题摘要上。
            if conn.execute(
                "SELECT 1 FROM daily_atomic_memory_emotion_cards WHERE card_id=? LIMIT 1",
                (card_id,),
            ).fetchone() is not None:
                raise Conflict("心语卡已挂靠其他原子记忆，不能重复挂靠")
            if conn.execute(
                "SELECT 1 FROM daily_topic_emotion_cards WHERE card_id=? LIMIT 1",
                (card_id,),
            ).fetchone() is not None:
                raise Conflict("心语卡已挂靠主题摘要，不能再挂原子记忆")

            conn.execute(
                "INSERT INTO daily_atomic_memory_emotion_cards "
                "(persona_id,atomic_memory_id,card_id,created_at,link_source) "
                "VALUES (?,?,?,?,?)",
                (persona_id, atomic_memory_id, card_id, now, link_source),
            )
        return {"atomic_memory_id": atomic_memory_id, "card_id": card_id, "linked": True}
    finally:
        conn.close()


def list_atomic_memory_emotion_cards(
    settings: Settings,
    persona_id: str,
    atomic_memory_id: str,
    *,
    offset: int = 0,
    limit: int = 5,
) -> dict[str, Any]:
    """列出挂靠到某条原子记忆的心语卡目录。"""
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 20:
        raise InvalidRequest("心语卡列表范围无效")
    conn = connect(settings.db_path)
    try:
        exists = conn.execute(
            "SELECT 1 FROM daily_atomic_memories WHERE id=? AND persona_id=?",
            (atomic_memory_id, persona_id),
        ).fetchone()
        if exists is None:
            raise NotFound("当前人格下没有这条原子记忆")
        total = int(conn.execute(
            "SELECT COUNT(*) FROM daily_atomic_memory_emotion_cards link "
            "JOIN daily_emotion_cards card ON card.id = link.card_id "
            "WHERE link.atomic_memory_id=? AND link.persona_id=? AND card.status='active'",
            (atomic_memory_id, persona_id),
        ).fetchone()[0])
        rows = conn.execute(
            "SELECT card.id, rev.id AS revision_id, rev.revision_no, rev.title, link.created_at "
            "FROM daily_atomic_memory_emotion_cards link "
            "JOIN daily_emotion_cards card ON card.id = link.card_id "
            "JOIN daily_emotion_card_revisions rev ON rev.id = card.current_revision_id "
            "WHERE link.atomic_memory_id=? AND link.persona_id=? AND card.status='active' "
            "ORDER BY link.created_at DESC, card.id DESC LIMIT ? OFFSET ?",
            (atomic_memory_id, persona_id, limit, offset),
        ).fetchall()
        return {
            "total": total,
            "items": [
                {
                    "card_id": str(r["id"]),
                    "revision_id": str(r["revision_id"]),
                    "revision_no": int(r["revision_no"]),
                    "title": str(r["title"]),
                    "linked_at": str(r["created_at"]),
                }
                for r in rows
            ],
        }
    finally:
        conn.close()


def read_atomic_source_messages(
    settings: Settings,
    atomic_memory_id: str,
    persona_id: str,
    revision_id: str,
    source_refs: list[int] | None = None,
    *,
    query: str | None = None,
    context_sentences: int = 2,
    offset: int = 0,
    limit: int = 10,
    max_chars: int = 60000,
) -> dict[str, Any]:
    """Read an atomic memory revision's original messages via revision-local integer refs."""
    from . import daily_source_lookup

    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 20:
        raise InvalidRequest("来源查询分页无效；每页最多 20 组")
    if type(context_sentences) is not int or not 0 <= context_sentences <= 3:
        raise InvalidRequest("原文搜索前后文范围必须为 0 至 3 句")
    if type(max_chars) is not int or not 0 <= max_chars <= 60000:
        raise InvalidRequest("原文读取预算无效")
    if query is not None:
        if not isinstance(query, str) or not query.strip() or len(query) > 500:
            raise InvalidRequest("原文搜索问题或关键词必须为 1 至 500 字符")
        if source_refs is not None:
            raise InvalidRequest("query 搜索与 source_refs 整条读取请分开调用")
        query = query.strip()

    conn = connect(settings.db_path)
    try:
        revision = conn.execute(
            "SELECT r.id, r.state FROM daily_atomic_memory_revisions r "
            "JOIN daily_atomic_memories m ON m.id=r.atomic_memory_id AND m.persona_id=r.persona_id "
            "JOIN daily_domains d ON d.id=m.domain_id AND d.persona_id=m.persona_id "
            "WHERE r.id=? AND r.atomic_memory_id=? AND r.persona_id=? AND m.status='active' "
            "AND COALESCE(d.system_key,'')<>'private' "
            "AND r.state IN ('current','superseded')",
            (revision_id, atomic_memory_id, persona_id),
        ).fetchone()
        if revision is None:
            raise NotFound("人格下的原子记忆版本不存在或不可读取")

        rows = conn.execute(
            "SELECT src.ordinal,'user' AS role,s.id,s.content,s.attachments,s.created_at,"
            "s.conversation_id,t.seq AS turn_seq "
            "FROM daily_atomic_memory_sources src "
            "JOIN daily_visible_inputs s ON s.id=src.source_user_message_id "
            "JOIN daily_conversations c ON c.id=s.conversation_id "
            "JOIN daily_turns t ON t.id=s.turn_id "
            "WHERE src.atomic_memory_id=? AND src.revision_id=? AND src.persona_id=? "
            "UNION ALL "
            "SELECT src.ordinal,'assistant' AS role,m.id,m.content,'[]' AS attachments,m.created_at,"
            "m.conversation_id,t.seq AS turn_seq "
            "FROM daily_atomic_memory_sources src "
            "JOIN daily_visible_replies m ON m.id=src.source_assistant_message_id "
            "JOIN daily_conversations c ON c.id=m.conversation_id "
            "JOIN daily_turns t ON t.id=m.turn_id "
            "WHERE src.atomic_memory_id=? AND src.revision_id=? AND src.persona_id=? "
            "ORDER BY ordinal",
            (atomic_memory_id, revision_id, persona_id, atomic_memory_id, revision_id, persona_id),
        ).fetchall()
    finally:
        conn.close()

    indexed = [dict(row) | {"ref": int(row["ordinal"]) + 1} for row in rows]
    identity = {"memory_id": atomic_memory_id, "revision_id": revision_id}
    if query is not None:
        return identity | daily_source_lookup.search_sources(
            indexed, query, context_sentences=context_sentences,
            offset=offset, limit=limit, max_chars=max_chars,
        )
    if source_refs is None:
        return identity | daily_source_lookup.source_groups(indexed, offset=offset, limit=limit)
    if (
        not isinstance(source_refs, list) or not source_refs or len(source_refs) > 20
        or any(type(ref) is not int or ref < 1 for ref in source_refs)
        or len(set(source_refs)) != len(source_refs)
    ):
        raise InvalidRequest("一次最多读取 20 条且不可重复的来源编号")
    by_ref = {row["ref"]: row for row in indexed}
    if any(ref not in by_ref for ref in source_refs):
        raise InvalidRequest("来源编号不属于指定原子记忆版本")
    selected = [by_ref[ref] for ref in source_refs]
    if sum(len(str(row["content"])) for row in selected) > max_chars:
        raise InvalidRequest("所选原文超过可用读取预算；请缩小来源范围")
    return identity | {
        "messages": [
            {
                "ref": row["ref"], "role": row["role"], "created_at": row["created_at"],
                "conversation_id": row["conversation_id"], "content": row["content"],
                "attachments": json.loads(row["attachments"]),
                "source_id": row["id"],
            }
            for row in selected
        ],
    }


def list_atomic_sources_for_ui(
    settings: Settings, persona_id: str, atomic_memory_id: str, *, revision_id: str | None = None,
) -> list[dict[str, Any]]:
    """返回原子记忆关联的原始消息全文列表，供记忆中心前端展开查看。"""
    detail = read_atomic_memory(settings, atomic_memory_id, persona_id=persona_id, revision_id=revision_id)
    target_rev = detail["revision_id"]
    conn = connect(settings.db_path)
    try:
        rows = conn.execute(
            "SELECT src.ordinal,'user' AS role,s.id,s.content,s.created_at,"
            "s.conversation_id "
            "FROM daily_atomic_memory_sources src "
            "JOIN daily_visible_inputs s ON s.id=src.source_user_message_id "
            "JOIN daily_conversations c ON c.id=s.conversation_id "
            "WHERE src.atomic_memory_id=? AND src.revision_id=? AND src.persona_id=? "
            "UNION ALL "
            "SELECT src.ordinal,'assistant' AS role,m.id,m.content,m.created_at,"
            "m.conversation_id "
            "FROM daily_atomic_memory_sources src "
            "JOIN daily_visible_replies m ON m.id=src.source_assistant_message_id "
            "JOIN daily_conversations c ON c.id=m.conversation_id "
            "WHERE src.atomic_memory_id=? AND src.revision_id=? AND src.persona_id=? "
            "ORDER BY ordinal",
            (atomic_memory_id, target_rev, persona_id, atomic_memory_id, target_rev, persona_id),
        ).fetchall()
        return [
            {
                "ordinal": int(r["ordinal"]),
                "role": str(r["role"]),
                "message_id": str(r["id"]),
                "conversation_id": str(r["conversation_id"]),
                "content": str(r["content"]),
                "created_at": str(r["created_at"]),
            }
            for r in rows
        ]
    finally:
        conn.close()
