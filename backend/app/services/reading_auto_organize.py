"""列车读书室第三期收尾：用户显式开启的读完章节自动整理队列、状态展示与失败重试（P3-07）。"""

from __future__ import annotations

import json
import sqlite3
from bisect import bisect_right
from contextlib import closing
from itertools import groupby
from typing import Any, Callable

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, Forbidden, InvalidRequest, NotFound
from ..ids import new_id
from . import reading_incremental
from . import daily_persona_activity as activity_gate, reading_organize_jobs as job_store
from .reading_organizer import get_organizer_status, require_organizer_ready
from .reading_permissions import ReaderIdentity, assert_space_access, owner_opened
from .reading_spans import merge_read_spans
from .reading_filter import ReadableMaterialFilter


def _deep_read_spans(conn, flt):
    """只认本轮实际返回的码点。旧轨迹仅含段数，无法证明读完整段。"""
    rows = conn.execute(
        """SELECT detail_json FROM reading_processing_records
           WHERE space_id=? AND version_id=? AND round_number=? AND actor_kind='persona'
             AND actor_id=? AND engagement_kind='deep_read' AND target_kind='chapter'""",
        (flt.space_id, flt.version_id, flt.round_number, flt.persona_id),
    )
    return merge_read_spans([], [span for row in rows for span in json.loads(row[0]).get("spans", [])])


def _coverage_check(spans):
    starts = [(sp, so) for sp, so, _, _ in spans]

    def covers(para, count):
        index = bisect_right(starts, (para, 0)) - 1
        return index >= 0 and tuple(spans[index][2:]) >= (para, count)

    return covers


def _completed_candidates(conn, version_id, space_id, round_number, spans, persona_filter):
    """候选仅限已读首尾之间，保留首次开启时对历史已读章节的补扫。"""
    rows = conn.execute(
        """
        SELECT c.chapter_index, p.para_index, p.char_count
          FROM reading_chapters c
          CROSS JOIN reading_paragraphs p
         WHERE c.version_id = :version
           AND c.paragraph_start <= :last_para
           AND c.paragraph_start + c.paragraph_count > :first_para
           AND NOT EXISTS (
               SELECT 1 FROM reading_organize_jobs j WHERE j.space_id=:space
               AND j.version_id=c.version_id AND j.round_number=:round AND j.chapter_index=c.chapter_index)
           AND NOT EXISTS (
               SELECT 1 FROM reading_chapter_summaries s WHERE s.space_id=:space
               AND s.version_id=c.version_id AND s.round_number=:round AND s.chapter_index=c.chapter_index
               AND s.is_stale=0)
           AND p.version_id=c.version_id AND p.chapter_index=c.chapter_index AND p.char_count>0
           AND NOT (p.chapter_para_index=0 AND p.block_type IN ('h1','h2','h3') AND p.text=c.title)
         ORDER BY c.chapter_index
        """,
        {"version": version_id, "space": space_id, "round": round_number,
         "first_para": spans[0][0], "last_para": spans[-1][2]},
    )
    saved = _coverage_check(spans)
    fetched = _coverage_check(_deep_read_spans(conn, persona_filter)) if persona_filter else None

    def covered(row):
        para, count = row["para_index"], row["char_count"]
        if not saved(para, count):
            return False
        if persona_filter is None:
            return True
        return (persona_filter.is_chapter_opened(row["chapter_index"])
                and persona_filter.is_pos_readable(para, count, inclusive_end=True)
                and fetched(para, count))

    return [chapter for chapter, group in groupby(rows, key=lambda row: row["chapter_index"])
            if all(covered(row) for row in group)]


def detect_and_enqueue_completed_chapters_tx(
    conn: sqlite3.Connection,
    space: dict[str, Any],
    *,
    read_spans: list[list[int]],
    version_id: str,
    round_number: int,
    persona_filter: ReadableMaterialFilter | None = None,
) -> list[int]:
    """在 update_progress 事务内检测读完的章节并写入 queued 任务（绝不在进度保存中调用模型）。"""
    if int(space.get("auto_organize_enabled") or 0) != 1 or not read_spans:
        return []
    space_id = str(space["space_id"])
    book_id = str(space["book_id"])
    norm_spans = merge_read_spans([], read_spans)
    if not norm_spans:
        return []
    queued = _completed_candidates(conn, version_id, space_id, int(round_number), norm_spans, persona_filter)
    now = utcnow_iso()
    for ch_idx in queued:
        conn.execute(
            """
            INSERT INTO reading_organize_jobs
                (id, space_id, book_id, version_id, round_number, chapter_index, status, attempts, last_error, summary_id, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, 'queued', 0, '', NULL, ?, ?)
            """,
            (new_id("rojb"), space_id, book_id, version_id, int(round_number), ch_idx, now, now),
        )
    return queued


def get_auto_organize_state(settings: Settings, space_id: str, reader: ReaderIdentity) -> dict[str, Any]:
    with closing(connect(settings.db_path)) as conn:
        space = assert_space_access(conn, space_id, reader)
        ver_id = str(space.get("current_version_id") or "")
        round_no = int(space["current_round"])
        incremental = reading_incremental.status(conn, space)
        opened = owner_opened(conn, space, round_no)
        jobs = [
            job_store.public_job(r, opened)
            for r in conn.execute(
                "SELECT * FROM reading_organize_jobs WHERE space_id = ? AND version_id = ? AND round_number = ? ORDER BY chapter_index ASC",
                (space_id, ver_id, round_no),
            ).fetchall()
        ]
    counts = {"queued": 0, "running": 0, "succeeded": 0, "failed": 0, "skipped_manual": 0}
    for j in jobs:
        st = str(j["status"])
        if st in counts:
            counts[st] += 1
    return {
        **incremental,
        "enabled": bool(space.get("auto_organize_enabled")),
        "background_enabled_by_default": False,
        "organizer": get_organizer_status(settings, space_id),
        "counts": counts,
        "jobs": jobs,
    }


def set_incremental_enabled(settings, space_id, reader, enabled, *, expected_scope=None):
    reading_incremental.configure(settings, space_id, reader, enabled, expected_scope)
    return get_auto_organize_state(settings, space_id, reader)


def set_auto_organize_enabled(settings: Settings, space_id: str, reader: ReaderIdentity, enabled: bool) -> dict[str, Any]:
    if reader.kind != "user":
        raise Forbidden("只有用户可以修改自动整理开关")
    if enabled:
        require_organizer_ready(settings, space_id, require_disclosure=True)
    with closing(connect(settings.db_path)) as conn, tx(conn):
        assert_space_access(conn, space_id, reader)
        if not enabled:
            conn.execute("DELETE FROM meta WHERE key=?", (reading_incremental.PREFIX + space_id,))
        conn.execute(
            "UPDATE reading_spaces SET auto_organize_enabled = ?, updated_at = ? WHERE id = ?",
            (int(bool(enabled)), utcnow_iso(), space_id),
        )
    return get_auto_organize_state(settings, space_id, reader)


def _execute_single_job(
    settings: Settings,
    job: dict[str, Any],
    reader: ReaderIdentity,
    *,
    model_fn: Callable[[dict[str, Any], list[dict[str, Any]]], dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    from . import reading_summaries

    with closing(connect(settings.db_path)) as conn, tx(conn):
        space = assert_space_access(conn, job["space_id"], reader)
        if space.get("persona_id"):
            activity_gate.require_enabled(conn, space["persona_id"])
        claimed = job_store.claim_tx(conn, job, "manual")
        if not claimed:
            return None
    try:
        res = reading_summaries.generate_chapter_summary(
            settings, str(job["space_id"]), int(job["chapter_index"]), reader,
            organize_job=claimed, model_fn=model_fn,
        )
        if res.get("skipped_manual_override"):
            job_store.finish(settings, claimed, "skipped_manual", summary_id=res["summary"]["id"])
    except job_store.LeaseLost:
        raise
    except Exception as exc:
        job_store.finish(settings, claimed, "failed", error=str(exc)[:400])
    with closing(connect(settings.db_path)) as conn:
        opened = owner_opened(conn, space, claimed["round_number"])
        return job_store.public_job(conn.execute(
            "SELECT * FROM reading_organize_jobs WHERE id=?", (job["id"],)
        ).fetchone(), opened)


def run_auto_organize_queue(
    settings: Settings,
    space_id: str,
    reader: ReaderIdentity,
    *,
    limit: int = 3,
    model_fn: Callable[[dict[str, Any], list[dict[str, Any]]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if reader.kind != "user":
        raise Forbidden("只有用户可以运行自动整理队列")
    require_organizer_ready(settings, space_id, require_disclosure=True, model_fn=model_fn)
    with closing(connect(settings.db_path)) as conn:
        space = assert_space_access(conn, space_id, reader)
        jobs = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM reading_organize_jobs WHERE space_id = ? AND version_id = ? AND round_number = ? "
                "AND status = 'queued' ORDER BY chapter_index ASC LIMIT ?",
                (space_id, str(space.get("current_version_id") or ""), int(space["current_round"]), max(1, min(int(limit), 10))),
            ).fetchall()
        ]
    results = []
    for candidate in jobs:
        result = _execute_single_job(settings, candidate, reader, model_fn=model_fn)
        if result is not None:
            results.append(result)
    return {"processed": results, "state": get_auto_organize_state(settings, space_id, reader)}


def retry_auto_organize_job(
    settings: Settings,
    job_id: str,
    reader: ReaderIdentity,
    *,
    model_fn: Callable[[dict[str, Any], list[dict[str, Any]]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if reader.kind != "user":
        raise Forbidden("只有用户可以重试整理任务")
    with closing(connect(settings.db_path)) as conn:
        row = conn.execute("SELECT * FROM reading_organize_jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise NotFound("整理任务不存在")
        job = dict(row)
        assert_space_access(conn, str(job["space_id"]), reader)
    if job["status"] not in ("failed", "queued"):
        raise InvalidRequest("仅支持重试失败或排队中的任务")
    updated = _execute_single_job(settings, job, reader, model_fn=model_fn)
    if updated is None:
        raise Conflict("任务状态已变化，请刷新后重试")
    return {"job": updated, "state": get_auto_organize_state(settings, str(job["space_id"]), reader)}
