"""列车读书室：共读伙伴读完整章后的自动整理队列、历史补扫与失败重试。

触发口径（已按最新产品决定简化）：
- 仅依据共读伙伴在 ``reading_processing_records`` 中实际成功获取的 ``deep_read`` 正文区间；
- 用户的打开、滚动、翻页、保存进度和标记读完均不触发自动章节整理，双方进度也不合并；
- 不依赖伙伴额外提交 ``reading_progress.read_spans_json``，也不引入模型/语义完读判断；
- 对升级前已开启自动整理的空间，提供一次性幂等历史补扫（按 space/version/round 记录 meta 标记），
  并复核旧的未执行 ``queued`` 任务，避免仅由用户读完生成的历史任务继续自动调用模型。
"""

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
from . import daily_persona_activity as activity_gate, reading_incremental, reading_organize_jobs as job_store
from .reading_door import get_door_state_conn
from .reading_filter import ReadableMaterialFilter
from .reading_organizer import get_organizer_status, require_organizer_ready
from .reading_permissions import ReaderIdentity, assert_space_access, owner_opened
from .reading_spans import merge_read_spans

BACKFILL_META_PREFIX = "reading_auto_org_partner_backfill:"

_BODY_PARA_SQL = """
    p.version_id = c.version_id
    AND p.chapter_index = c.chapter_index
    AND p.char_count > 0
    AND NOT (p.chapter_para_index = 0 AND p.block_type IN ('h1', 'h2', 'h3') AND p.text = c.title)
"""


def _parse_valid_spans(detail_json: str | None) -> list[list[int]]:
    if not detail_json:
        return []
    try:
        detail = json.loads(detail_json)
    except Exception:
        return []
    raw = detail.get("spans") if isinstance(detail, dict) else None
    if not isinstance(raw, list):
        return []
    valid: list[list[int]] = []
    for item in raw:
        if isinstance(item, (list, tuple)) and len(item) == 4 and all(isinstance(v, int) and not isinstance(v, bool) for v in item):
            valid.append([int(item[0]), int(item[1]), int(item[2]), int(item[3])])
    return valid


def _deep_read_spans(
    conn: sqlite3.Connection,
    flt: ReadableMaterialFilter,
    *,
    chapter_index: int | None = None,
) -> list[list[int]]:
    """只认本轮伙伴实际返回的正文码点。旧轨迹仅含段数时返回空，绝不猜测。"""
    sql = (
        "SELECT detail_json FROM reading_processing_records "
        "WHERE space_id = ? AND version_id = ? AND round_number = ? "
        "AND actor_kind = 'persona' AND actor_id = ? "
        "AND engagement_kind = 'deep_read' AND target_kind = 'chapter'"
    )
    params: list[Any] = [flt.space_id, flt.version_id, flt.round_number, flt.persona_id]
    if chapter_index is not None:
        sql += " AND chapter_index = ?"
        params.append(int(chapter_index))
    raw_spans: list[list[int]] = []
    for row in conn.execute(sql, params):
        raw_spans.extend(_parse_valid_spans(row[0]))
    return merge_read_spans([], raw_spans) if raw_spans else []


def _coverage_check(spans: list[list[int]]) -> Callable[[int, int], bool]:
    starts = [(sp, so) for sp, so, _, _ in spans]

    def covers(para: int, count: int) -> bool:
        index = bisect_right(starts, (para, 0)) - 1
        return index >= 0 and tuple(spans[index][2:]) >= (para, count)

    return covers


def _chapter_body_paragraphs(conn: sqlite3.Connection, version_id: str, chapter_index: int) -> list[sqlite3.Row]:
    return conn.execute(
        f"""
        SELECT p.para_index, p.char_count
          FROM reading_chapters c
          JOIN reading_paragraphs p ON {_BODY_PARA_SQL}
         WHERE c.version_id = ? AND c.chapter_index = ?
         ORDER BY p.para_index ASC
        """,
        (version_id, int(chapter_index)),
    ).fetchall()


def _load_space_row(conn: sqlite3.Connection, space_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT s.id AS space_id, s.book_id, s.space_kind, s.persona_id, s.status AS space_status,
               s.current_round, s.auto_organize_enabled, b.current_version_id, b.deleted_at
          FROM reading_spaces s
          JOIN reading_books b ON b.id = s.book_id
         WHERE s.id = ?
        """,
        (space_id,),
    ).fetchone()
    if row is None or row["deleted_at"] is not None:
        return None
    return dict(row)


def has_partner_full_deep_read_tx(
    conn: sqlite3.Connection,
    space_or_job: dict[str, Any],
    chapter_index: int | None = None,
) -> bool:
    """复核某章是否已由共读伙伴实际完整取文（用于清理仅由用户读完生成的历史 queued 任务）。

    注意：此处刻意不因事后新增的章中等待书签拒绝已入队任务，以便摘要执行阶段继续按等待边界失败并支持解除后重试。
    """
    space_id = str(space_or_job.get("space_id") or space_or_job.get("id") or "")
    if not space_id:
        return False
    space = _load_space_row(conn, space_id)
    if not space or space.get("space_kind") != "coread" or (space.get("space_status") or space.get("status")) != "active":
        return False
    persona_id = str(space.get("persona_id") or "")
    ver_id = str(space.get("current_version_id") or "")
    cur_round = int(space.get("current_round") or 1)
    if not persona_id or not ver_id:
        return False
    if space_or_job.get("version_id") and str(space_or_job["version_id"]) != ver_id:
        return False
    if space_or_job.get("round_number") is not None and int(space_or_job["round_number"]) != cur_round:
        return False
    ch_idx = chapter_index if chapter_index is not None else space_or_job.get("chapter_index")
    if ch_idx is None:
        return False
    ch_idx = int(ch_idx)
    try:
        flt = ReadableMaterialFilter.for_persona(conn, space_id, persona_id)
    except Forbidden:
        return False
    spans = _deep_read_spans(conn, flt, chapter_index=ch_idx)
    if not spans:
        return False
    paras = _chapter_body_paragraphs(conn, ver_id, ch_idx)
    if not paras:
        return False
    fetched = _coverage_check(spans)
    return all(fetched(int(r["para_index"]), int(r["char_count"])) for r in paras)


def _completed_candidates(
    conn: sqlite3.Connection,
    version_id: str,
    space_id: str,
    round_number: int,
    spans: list[list[int]],
    flt: ReadableMaterialFilter,
    *,
    only_chapter: int | None = None,
) -> list[int]:
    params: dict[str, Any] = {"version": version_id, "space": space_id, "round": int(round_number)}
    if only_chapter is not None:
        ch_bound_sql = "AND c.chapter_index = :only_chapter"
        params["only_chapter"] = int(only_chapter)
    else:
        ch_bound_sql = "AND c.paragraph_start <= :last_para AND c.paragraph_start + c.paragraph_count > :first_para"
        params["first_para"] = spans[0][0]
        params["last_para"] = spans[-1][2]
    rows = conn.execute(
        f"""
        SELECT c.chapter_index, p.para_index, p.char_count
          FROM reading_chapters c
          CROSS JOIN reading_paragraphs p
         WHERE c.version_id = :version
           {ch_bound_sql}
           AND NOT EXISTS (
               SELECT 1 FROM reading_organize_jobs j WHERE j.space_id = :space
               AND j.version_id = c.version_id AND j.round_number = :round AND j.chapter_index = c.chapter_index)
           AND NOT EXISTS (
               SELECT 1 FROM reading_chapter_summaries s WHERE s.space_id = :space
               AND s.version_id = c.version_id AND s.round_number = :round AND s.chapter_index = c.chapter_index
               AND s.is_stale = 0)
           AND {_BODY_PARA_SQL}
         ORDER BY c.chapter_index
        """,
        params,
    )
    fetched = _coverage_check(spans)

    def covered(row: sqlite3.Row) -> bool:
        para, count = int(row["para_index"]), int(row["char_count"])
        return (
            flt.is_chapter_opened(int(row["chapter_index"]))
            and flt.is_pos_readable(para, count, inclusive_end=True)
            and fetched(para, count)
        )

    return [
        int(chapter)
        for chapter, group in groupby(rows, key=lambda row: row["chapter_index"])
        if all(covered(row) for row in group)
    ]


def enqueue_partner_completed_chapters_tx(
    conn: sqlite3.Connection,
    space: dict[str, Any],
    *,
    flt: ReadableMaterialFilter | None = None,
    chapter_indices: list[int] | None = None,
) -> list[int]:
    """仅按共读伙伴实际 ``deep_read`` 取文记录入队章节整理（绝不在取文事务内调用模型）。"""
    if (
        space.get("space_kind") != "coread"
        or (space.get("space_status") or space.get("status")) != "active"
        or int(space.get("auto_organize_enabled") or 0) != 1
    ):
        return []
    space_id = str(space.get("space_id") or space.get("id") or "")
    book_id = str(space.get("book_id") or "")
    persona_id = str(space.get("persona_id") or "")
    ver_id = str(space.get("current_version_id") or "")
    round_no = int(space.get("current_round") or 1)
    if not (space_id and book_id and persona_id and ver_id):
        return []
    if flt is None:
        try:
            flt = ReadableMaterialFilter.for_persona(conn, space_id, persona_id)
        except Forbidden:
            return []
    only_ch = int(chapter_indices[0]) if chapter_indices and len(chapter_indices) == 1 else None
    spans = _deep_read_spans(conn, flt, chapter_index=only_ch)
    if not spans:
        return []
    queued = _completed_candidates(conn, ver_id, space_id, round_no, spans, flt, only_chapter=only_ch)
    if chapter_indices and len(chapter_indices) > 1:
        wanted = {int(c) for c in chapter_indices}
        queued = [c for c in queued if c in wanted]
    now = utcnow_iso()
    for ch_idx in queued:
        conn.execute(
            """
            INSERT INTO reading_organize_jobs
                (id, space_id, book_id, version_id, round_number, chapter_index, status, attempts, last_error, summary_id, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, 'queued', 0, '', NULL, ?, ?)
            """,
            (new_id("rojb"), space_id, book_id, ver_id, round_no, ch_idx, now, now),
        )
    return queued


def invalidate_partner_backfill_tx(conn: sqlite3.Connection, space_id: str) -> None:
    """移除有效等待书签后清除该空间的补扫标记，使其在下次队列/Worker 检查时重新补扫。"""
    conn.execute("DELETE FROM meta WHERE key = ?", (BACKFILL_META_PREFIX + str(space_id),))


def _backfill_scope(space: dict[str, Any]) -> tuple[str, str]:
    space_id = str(space.get("space_id") or space.get("id") or "")
    ver_id = str(space.get("current_version_id") or "")
    round_no = int(space.get("current_round") or 1)
    return BACKFILL_META_PREFIX + space_id, f"{ver_id}:{round_no}"


def _needs_reconcile(conn: sqlite3.Connection, space: dict[str, Any]) -> bool:
    meta_key, scope_val = _backfill_scope(space)
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (meta_key,)).fetchone()
    if row is not None and str(row[0]) == scope_val:
        return False
    if int(space.get("auto_organize_enabled") or 0) == 1 and space.get("space_kind") == "coread":
        return True
    space_id = str(space.get("space_id") or space.get("id") or "")
    ver_id = str(space.get("current_version_id") or "")
    round_no = int(space.get("current_round") or 1)
    return bool(
        conn.execute(
            "SELECT 1 FROM reading_organize_jobs WHERE space_id = ? AND version_id = ? AND round_number = ? AND status = 'queued' LIMIT 1",
            (space_id, ver_id, round_no),
        ).fetchone()
    )


def _prune_invalid_queued_jobs_tx(conn: sqlite3.Connection, space: dict[str, Any]) -> int:
    space_id = str(space.get("space_id") or space.get("id") or "")
    ver_id = str(space.get("current_version_id") or "")
    round_no = int(space.get("current_round") or 1)
    rows = conn.execute(
        "SELECT * FROM reading_organize_jobs WHERE space_id = ? AND version_id = ? AND round_number = ? AND status = 'queued'",
        (space_id, ver_id, round_no),
    ).fetchall()
    pruned = 0
    for row in rows:
        job = dict(row)
        if not has_partner_full_deep_read_tx(conn, job):
            cur = conn.execute("DELETE FROM reading_organize_jobs WHERE id = ? AND status = 'queued'", (job["id"],))
            pruned += cur.rowcount
    return pruned


def reconcile_partner_auto_organize_tx(
    conn: sqlite3.Connection,
    space: dict[str, Any],
    *,
    force: bool = False,
) -> dict[str, Any]:
    """一次性幂等补扫历史遗漏的伙伴完读章节，并清理不符合新规则的旧 queued 任务。"""
    meta_key, scope_val = _backfill_scope(space)
    if not force:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (meta_key,)).fetchone()
        if row is not None and str(row[0]) == scope_val:
            return {"enqueued": [], "pruned": 0}
        if get_door_state_conn(conn, persist_expiry=False)["is_locked"]:
            return {"enqueued": [], "pruned": 0}
    pruned = _prune_invalid_queued_jobs_tx(conn, space)
    enqueued: list[int] = []
    if space.get("space_kind") == "coread" and int(space.get("auto_organize_enabled") or 0) == 1:
        enqueued = enqueue_partner_completed_chapters_tx(conn, space)
    conn.execute(
        "INSERT INTO meta (key, value, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
        (meta_key, scope_val, utcnow_iso()),
    )
    return {"enqueued": enqueued, "pruned": pruned}


def reconcile_enabled_spaces_once(settings: Settings) -> int:
    """后台 Worker 启用的首轮按需补扫未标记的已开启共读空间（稳态零写锁、无周期全库扫描）。"""
    with closing(connect(settings.db_path)) as conn:
        if get_door_state_conn(conn, persist_expiry=False)["is_locked"]:
            return 0
        cand_ids = [
            str(r[0])
            for r in conn.execute(
                """
                SELECT s.id
                  FROM reading_spaces s
                  JOIN reading_books b ON b.id = s.book_id
                 WHERE s.space_kind = 'coread'
                   AND s.status = 'active'
                   AND s.auto_organize_enabled = 1
                   AND b.deleted_at IS NULL
                   AND NOT EXISTS (SELECT 1 FROM meta WHERE key = 'persona_paused:' || s.persona_id)
                   AND NOT EXISTS (
                       SELECT 1 FROM meta m
                        WHERE m.key = ? || s.id
                          AND m.value = b.current_version_id || ':' || s.current_round
                   )
                   AND (
                       EXISTS (
                           SELECT 1 FROM reading_processing_records r
                            WHERE r.space_id = s.id AND r.version_id = b.current_version_id
                              AND r.round_number = s.current_round AND r.actor_kind = 'persona'
                              AND r.actor_id = s.persona_id AND r.engagement_kind = 'deep_read'
                              AND r.target_kind = 'chapter'
                       )
                       OR EXISTS (
                           SELECT 1 FROM reading_organize_jobs j
                            WHERE j.space_id = s.id AND j.version_id = b.current_version_id
                              AND j.round_number = s.current_round AND j.status = 'queued'
                       )
                   )
                """,
                (BACKFILL_META_PREFIX,),
            ).fetchall()
        ]
    total = 0
    for space_id in cand_ids:
        with closing(connect(settings.db_path)) as conn, tx(conn):
            space = _load_space_row(conn, space_id)
            if space is None:
                continue
            res = reconcile_partner_auto_organize_tx(conn, space)
            total += len(res["enqueued"])
    return total


def get_auto_organize_state(settings: Settings, space_id: str, reader: ReaderIdentity) -> dict[str, Any]:
    with closing(connect(settings.db_path)) as conn:
        space = assert_space_access(conn, space_id, reader)
        if _needs_reconcile(conn, space):
            with tx(conn):
                reconcile_partner_auto_organize_tx(conn, space)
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
        "auto_organize_available": space.get("space_kind") == "coread",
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
        space = assert_space_access(conn, space_id, reader)
        if enabled and space.get("space_kind") != "coread":
            raise Conflict("仅共读空间支持「他读完一章后自动整理」，独读空间可手动整理章节")
        if not enabled:
            conn.execute("DELETE FROM meta WHERE key = ?", (reading_incremental.PREFIX + space_id,))
            conn.execute("DELETE FROM meta WHERE key = ?", (BACKFILL_META_PREFIX + space_id,))
        conn.execute(
            "UPDATE reading_spaces SET auto_organize_enabled = ?, updated_at = ? WHERE id = ?",
            (int(bool(enabled)), utcnow_iso(), space_id),
        )
        if enabled:
            space["auto_organize_enabled"] = 1
            reconcile_partner_auto_organize_tx(conn, space, force=True)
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
        if job.get("status") == "queued" and not has_partner_full_deep_read_tx(conn, job):
            conn.execute("DELETE FROM reading_organize_jobs WHERE id = ? AND status = 'queued'", (job["id"],))
            return None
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
        return job_store.public_job(
            conn.execute("SELECT * FROM reading_organize_jobs WHERE id = ?", (job["id"],)).fetchone(),
            opened,
        )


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
        with tx(conn):
            reconcile_partner_auto_organize_tx(conn, space)
            _prune_invalid_queued_jobs_tx(conn, space)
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
