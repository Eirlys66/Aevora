"""列车读书室第四期 D：阅读活动统计、共同阅读日历与双方完成记录。

严格区分：
- 人类有效阅读（active_seconds / deep_read_chapters）
- 人格精读与略读处理（deep_read_chars / paragraphs / latency_ms / skimmed_count）
- 后台整理（reading_processing_records.engagement_kind='organized'），绝不计入共同阅读
- 共同读完日期保留跨轮次历史首次共同完成记录，重读不会抹去历史纪念事实；无排名、无打卡要求。
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from ..clock import utcnow, utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Forbidden, InvalidRequest, NotFound
from ..ids import new_id
from .reading_door import assert_door_open_for_persona
from .reading_permissions import ReaderIdentity, assert_space_access
from .reading_traces import partner_traces_for_persona_conn, partner_traces_for_space_conn


def _local_date(tz_name: str, moment: datetime | None = None) -> str:
    try:
        tz = ZoneInfo(tz_name or "Asia/Shanghai")
    except Exception:
        tz = ZoneInfo("UTC")
    return (moment or utcnow()).astimezone(tz).strftime("%Y-%m-%d")


def record_reading_activity(
    settings: Settings,
    space_id: str,
    *,
    actor_kind: str,
    actor_id: str,
    engagement_kind: str,
    active_seconds: int = 0,
    chars_processed: int = 0,
    paragraphs_processed: int = 0,
    latency_ms: int = 0,
    chapter_index: int | None = None,
) -> dict[str, Any]:
    if actor_kind not in {"user", "persona"}:
        raise InvalidRequest("actor_kind 不合法")
    if engagement_kind not in {"deep_read", "skimmed"}:
        raise InvalidRequest("engagement_kind 仅支持 deep_read / skimmed（后台整理请勿计入共同阅读）")
    now = utcnow_iso()
    local_day = _local_date(settings.owner_timezone)
    rec_id = new_id("ract")
    with closing(connect(settings.db_path)) as conn, tx(conn):
        sp = conn.execute(
            "SELECT id, book_id, persona_id, status FROM reading_spaces WHERE id = ?",
            (space_id,),
        ).fetchone()
        if sp is None:
            raise NotFound("未找到对应的阅读空间")
        conn.execute(
            "INSERT INTO reading_activity_sessions "
            "(id, space_id, book_id, persona_id, actor_kind, actor_id, local_date, engagement_kind, "
            " active_seconds, chars_processed, paragraphs_processed, latency_ms, chapter_index, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                rec_id, space_id, sp["book_id"], sp["persona_id"], actor_kind, actor_id, local_day,
                engagement_kind, max(0, int(active_seconds)), max(0, int(chars_processed)),
                max(0, int(paragraphs_processed)), max(0, int(latency_ms)), chapter_index, now,
            ),
        )
    return {"id": rec_id, "space_id": space_id, "local_date": local_day, "engagement_kind": engagement_kind}


def _completion_summary(rows: list[sqlite3.Row]) -> dict[str, Any]:
    user_rec = next((dict(r) for r in rows if r["reader_kind"] == "user"), None)
    persona_rec = next((dict(r) for r in rows if r["reader_kind"] == "persona"), None)
    joint_completed = bool(user_rec and persona_rec)
    joint_at = max(str(user_rec["completed_at"]), str(persona_rec["completed_at"])) if joint_completed else None
    return {
        "joint_completed": joint_completed,
        "joint_completed_at": joint_at,
        "user_completed_at": str(user_rec["completed_at"]) if user_rec else None,
        "persona_completed_at": str(persona_rec["completed_at"]) if persona_rec else None,
        "user_note": str(user_rec["evidence_note"]) if user_rec else "",
        "persona_note": str(persona_rec["evidence_note"]) if persona_rec else "",
    }


def _historical_completion_summary_conn(
    conn: sqlite3.Connection,
    space_id: str,
    current_round: int,
) -> dict[str, Any]:
    return completion_summaries_conn(conn, {space_id: current_round})[space_id]


def completion_summaries_conn(conn, rounds: dict[str, int]) -> dict[str, dict[str, Any]]:
    """只查已通过可见性筛选的空间。旧轮次只需要完成时间和顺序。"""
    if not rounds:
        return {}
    grouped = {sid: [] for sid in rounds}
    for row in conn.execute(
        """SELECT r.space_id, r.rowid, r.round_number, r.reader_kind, r.completed_at,
                  CASE WHEN r.round_number = selected.value THEN r.evidence_note END AS evidence_note
             FROM json_each(?) selected
             JOIN reading_completion_records r ON r.space_id = selected.key
             ORDER BY r.rowid""", (json.dumps(rounds),),
    ):
        grouped[row["space_id"]].append(row)
    return {sid: _historical_completion_summary(grouped[sid], rnd) for sid, rnd in rounds.items()}


def _historical_completion_summary(all_rows, current_round):
    current = _completion_summary([r for r in all_rows if r["round_number"] == current_round])
    by_round: dict[int, dict[str, tuple[str, int]]] = {}
    for r in all_rows:
        rn = int(r["round_number"] or 1)
        by_round.setdefault(rn, {})[str(r["reader_kind"])] = (str(r["completed_at"]), int(r["rowid"]))
    completed_rounds: list[int] = []
    round_joint_keys: list[tuple[str, int]] = []
    for rn in sorted(by_round.keys()):
        pair = by_round[rn]
        if "user" in pair and "persona" in pair:
            completed_rounds.append(rn)
            round_joint_keys.append(max(pair["user"], pair["persona"]))
    earliest = min(round_joint_keys) if round_joint_keys else None
    earliest_joint_at = earliest[0] if earliest else None
    earliest_joint_rowid = earliest[1] if earliest else 0
    return {
        "joint_completed": bool(completed_rounds),
        "joint_completed_at": earliest_joint_at,
        "first_joint_completed_at": earliest_joint_at,
        "first_joint_rowid": earliest_joint_rowid,
        "ever_joint_completed": bool(completed_rounds),
        "completed_rounds": completed_rounds,
        "current_round": current_round,
        "current_round_joint_completed": bool(current["joint_completed"]),
        "user_completed_at": current["user_completed_at"],
        "persona_completed_at": current["persona_completed_at"],
        "user_note": current["user_note"],
        "persona_note": current["persona_note"],
    }


def has_historical_joint_completion_conn(conn: sqlite3.Connection, space_id: str) -> bool:
    rows = conn.execute(
        "SELECT round_number, COUNT(DISTINCT reader_kind) AS cnt FROM reading_completion_records "
        "WHERE space_id = ? AND reader_kind IN ('user', 'persona') "
        "GROUP BY round_number HAVING cnt >= 2 LIMIT 1",
        (space_id,),
    ).fetchone()
    return rows is not None


def mark_reader_completed(
    settings: Settings,
    space_id: str,
    reader: ReaderIdentity,
    *,
    evidence_note: str = "",
) -> dict[str, Any]:
    now = utcnow_iso()
    note = (evidence_note or "").strip()[:500]
    with closing(connect(settings.db_path)) as conn, tx(conn):
        if reader.kind == "persona":
            assert_door_open_for_persona(conn)
        sp = assert_space_access(conn, space_id, reader)
        book = conn.execute("SELECT current_version_id, deleted_at FROM reading_books WHERE id = ?", (sp["book_id"],)).fetchone()
        if book is None or book["deleted_at"] is not None:
            raise NotFound("书籍不存在或已在回收站")
        ver_id = str(book["current_version_id"] or "")
        rnd = int(sp["current_round"] or 1)
        existing = conn.execute(
            "SELECT id FROM reading_completion_records "
            "WHERE space_id = ? AND round_number = ? AND reader_kind = ? AND reader_id = ?",
            (space_id, rnd, reader.kind, reader.reader_id),
        ).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO reading_completion_records "
                "(id, space_id, book_id, version_id, round_number, reader_kind, reader_id, completed_at, evidence_note) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (new_id("rcmp"), space_id, sp["book_id"], ver_id, rnd, reader.kind, reader.reader_id, now, note),
            )
        elif note:
            conn.execute(
                "UPDATE reading_completion_records SET evidence_note = ? WHERE id = ?",
                (note, existing["id"]),
            )
        summary = _historical_completion_summary_conn(conn, space_id, rnd)
        if summary["current_round_joint_completed"]:
            conn.execute(
                "UPDATE reading_spaces SET reading_status = 'finished', updated_at = ? WHERE id = ?",
                (now, space_id),
            )
        return {"space_id": space_id, "round_number": rnd, **summary}


def _collect_completed_books_conn(conn: sqlite3.Connection, persona_id: str | None) -> list[dict[str, Any]]:
    clauses = ["s.space_kind = 'coread'", "b.deleted_at IS NULL", "s.status = 'active'"]
    params: list[Any] = []
    if persona_id:
        clauses.append("s.persona_id = ?")
        params.append(persona_id)
    spaces = conn.execute(
        "SELECT s.id, s.book_id, s.persona_id, s.current_round, b.title, b.author "
        f"FROM reading_spaces s JOIN reading_books b ON b.id = s.book_id WHERE {' AND '.join(clauses)}",
        params,
    ).fetchall()
    completed: list[dict[str, Any]] = []
    summaries = completion_summaries_conn(conn, {sp["id"]: sp["current_round"] for sp in spaces})
    for sp in spaces:
        cs = summaries[sp["id"]]
        if cs["joint_completed"]:
            completed.append({
                "space_id": str(sp["id"]),
                "book_id": str(sp["book_id"]),
                "persona_id": sp["persona_id"],
                "title": str(sp["title"] or ""),
                "author": str(sp["author"] or ""),
                **cs,
            })
    completed.sort(key=lambda x: (str(x["joint_completed_at"] or ""), int(x.get("first_joint_rowid") or 0), str(x["space_id"])))
    for idx, item in enumerate(completed):
        item["is_first_joint_book"] = idx == 0
    return completed


def _aggregate_activity_rows(rows: list[sqlite3.Row]) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    human_sec = 0
    human_sessions = 0
    human_chapters: set[tuple[str, int]] = set()
    persona_chars = 0
    persona_paras = 0
    persona_skimmed = 0
    persona_deep = 0
    latencies: list[int] = []
    days: dict[str, dict[str, Any]] = {}

    for r in rows:
        day = str(r["local_date"])
        bucket = days.setdefault(day, {"date": day, "user_active_seconds": 0, "persona_chars": 0, "is_joint_day": False})
        if r["actor_kind"] == "user":
            sec = int(r["active_seconds"] or 0)
            human_sec += sec
            human_sessions += 1
            if r["chapter_index"] is not None:
                human_chapters.add((str(r["space_id"]), int(r["chapter_index"])))
            bucket["user_active_seconds"] += sec
        elif r["engagement_kind"] == "deep_read":
            persona_deep += 1
            ch = int(r["chars_processed"] or 0)
            persona_chars += ch
            persona_paras += int(r["paragraphs_processed"] or 0)
            bucket["persona_chars"] += ch
            if int(r["latency_ms"] or 0) > 0:
                latencies.append(int(r["latency_ms"]))
        else:
            persona_skimmed += 1

    calendar_days: list[dict[str, Any]] = []
    for day in sorted(days.keys(), reverse=True):
        b = days[day]
        b["is_joint_day"] = bool(b["user_active_seconds"] > 0 and b["persona_chars"] > 0)
        calendar_days.append(b)

    human_stats = {
        "active_seconds_total": human_sec,
        "active_sessions": human_sessions,
        "deep_read_chapters": len(human_chapters),
    }
    persona_stats = {
        "deep_read_chars": persona_chars,
        "deep_read_paragraphs": persona_paras,
        "skimmed_count": persona_skimmed,
        "deep_read_sessions": persona_deep,
        "avg_latency_ms": round(sum(latencies) / len(latencies)) if latencies else 0,
    }
    return human_stats, persona_stats, calendar_days


def get_reading_stats(
    settings: Settings,
    *,
    persona_id: str | None = None,
    space_id: str | None = None,
    viewer_reader: ReaderIdentity | None = None,
) -> dict[str, Any]:
    with closing(connect(settings.db_path)) as conn:
        conn.execute("BEGIN")
        return reading_stats_conn(conn, persona_id=persona_id, space_id=space_id, viewer_reader=viewer_reader)


def reading_stats_conn(conn, *, persona_id=None, space_id=None, viewer_reader=None):
    """读取调用方的同一快照，先确定首本标记再裁剪结果。"""
    if viewer_reader and viewer_reader.kind == "persona":
        assert_door_open_for_persona(conn)
        if persona_id and persona_id != viewer_reader.reader_id:
            raise Forbidden("无权查看其他人格的阅读统计")
        persona_id = viewer_reader.reader_id
        if space_id:
            assert_space_access(conn, space_id, viewer_reader)
    if space_id is not None:
        space = conn.execute("SELECT persona_id FROM reading_spaces WHERE id=?", (space_id,)).fetchone()
        if not space:
            raise NotFound("阅读空间不存在")
        if persona_id is not None and space["persona_id"] != persona_id:
            raise InvalidRequest("阅读空间与人格不匹配")
    if persona_id is not None and not persona_id.strip():
        raise InvalidRequest("人格标识不能为空")

    human_stats, persona_stats, calendar_days = activity_stats_conn(conn, space_id, persona_id)
    org_clauses = ["engagement_kind = 'organized'"]
    org_params: list[Any] = []
    if space_id:
        org_clauses.append("space_id = ?")
        org_params.append(space_id)
    elif persona_id:
        org_clauses.append("space_id IN (SELECT id FROM reading_spaces WHERE persona_id = ?)")
        org_params.append(persona_id)
    org_cnt = int(
        conn.execute(
            f"SELECT COUNT(*) FROM reading_processing_records WHERE {' AND '.join(org_clauses)}",
            org_params,
        ).fetchone()[0] or 0
    )
    out: dict[str, Any] = {
        "scope": {"persona_id": persona_id, "space_id": space_id},
        "human": human_stats,
        "persona": persona_stats,
        "background_organize": {
            "organized_records_count": org_cnt,
            "counted_as_joint_reading": False,
        },
        "calendar_days": calendar_days,
        "completed_books": [
            item for item in _collect_completed_books_conn(conn, persona_id)
            if space_id is None or item["space_id"] == space_id
        ],
    }
    if viewer_reader is None or viewer_reader.kind == "user":
        if space_id:
            out["partner_traces"] = partner_traces_for_space_conn(conn, space_id)
        elif persona_id:
            out["book_traces"] = partner_traces_for_persona_conn(conn, persona_id)
    return out


def activity_stats_conn(conn, space_id, persona_id):
    """按已验证的阅读范围汇总日历，纪念详情不必重建已读书目。"""
    clauses: list[str] = ["b.deleted_at IS NULL"]
    params: list[Any] = []
    if space_id:
        clauses.append("a.space_id = ?")
        params.append(space_id)
    if persona_id:
        clauses.append("a.persona_id = ?")
        params.append(persona_id)
    where = "WHERE " + " AND ".join(clauses)
    rows = conn.execute(
        f"SELECT a.* FROM reading_activity_sessions a JOIN reading_books b ON b.id = a.book_id {where} "
        "ORDER BY a.local_date DESC, a.created_at DESC",
        params,
    ).fetchall()
    return _aggregate_activity_rows(rows)
