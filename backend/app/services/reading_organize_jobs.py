"""阅读整理的领取与提交。claimed_by 存放执行者和本次唯一租约，claimed_at 为最后续期时间。"""
from __future__ import annotations

from contextlib import closing
from datetime import timedelta

from ..clock import iso_utc, utcnow, utcnow_iso
from ..db import connect, tx
from ..errors import Conflict
from ..ids import new_id

LEASE_SECONDS = 600


class LeaseLost(Conflict):
    pass


def public_job(row, opened):
    data = dict(row)
    if opened is not None and data["chapter_index"] not in opened:
        data["summary_id"] = None
        if data["last_error"]:
            data["last_error"] = "尚未打开本章，已隐藏错误详情"
    data["claimed_by"] = data["claimed_by"].split("#", 1)[0]
    return data


def claim_tx(conn, candidate, owner):
    """调用方在同一事务内验证手动或后台入口资格。候选快照不是领取凭据。"""
    if candidate["status"] not in ("queued", "failed"):
        return None
    stamp = utcnow_iso()
    token = owner.split("#", 1)[0][:36] + "#" + new_id("lease")
    updated = conn.execute(
        """UPDATE reading_organize_jobs AS j
           SET status='running', attempts=attempts+1, claimed_by=?, claimed_at=?,
               updated_at=?, last_error='', summary_id=NULL
           WHERE id=? AND status=? AND attempts=? AND EXISTS (
              SELECT 1 FROM reading_spaces s JOIN reading_books b ON b.id=s.book_id
              WHERE s.id=j.space_id AND s.status='active' AND b.deleted_at IS NULL
                AND b.id=j.book_id AND b.current_version_id=j.version_id AND s.current_round=j.round_number
           )""",
        (token, stamp, stamp, candidate["id"], candidate["status"], candidate["attempts"]),
    )
    if updated.rowcount != 1:
        return None
    return dict(conn.execute("SELECT * FROM reading_organize_jobs WHERE id=?", (candidate["id"],)).fetchone())


def _lease(job):
    return job["id"], job["claimed_by"], iso_utc(utcnow() - timedelta(seconds=LEASE_SECONDS))


_ACTIVE = "id=? AND status='running' AND claimed_by=? AND claimed_at>?"


def renew_tx(conn, job):
    stamp = utcnow_iso()
    if conn.execute(
        f"UPDATE reading_organize_jobs SET claimed_at=?,updated_at=? WHERE {_ACTIVE}",
        (stamp, stamp, *_lease(job)),
    ).rowcount != 1:
        raise LeaseLost("整理任务已过期或被其他执行者接管")


def finish_tx(conn, job, status, *, summary_id=None, error=""):
    changed = conn.execute(
        f"""UPDATE reading_organize_jobs SET status=?,summary_id=?,last_error=?,
            claimed_at=NULL,claimed_by='',updated_at=? WHERE {_ACTIVE}""",
        (status, summary_id, error, utcnow_iso(), *_lease(job)),
    )
    if changed.rowcount != 1:
        raise LeaseLost("整理任务已失效，结果未提交")


def finish(settings, job, status, **fields):
    with closing(connect(settings.db_path)) as conn, tx(conn):
        finish_tx(conn, job, status, **fields)


def recover_tx(conn, cutoff, *, persona_id=None):
    """后台领取可重排。旧记录或中断的手动请求只能由用户确认重试。"""
    where = "status='running' AND COALESCE(claimed_at,updated_at)<=?"
    params = [cutoff]
    if persona_id is not None:
        where += " AND space_id IN (SELECT id FROM reading_spaces WHERE persona_id=?)"
        params.append(persona_id)
    manual = conn.execute(
        f"""UPDATE reading_organize_jobs
            SET status='failed', claimed_by='', claimed_at=NULL, updated_at=?,
                last_error='手动整理中断，确认后可重试'
            WHERE {where} AND (claimed_at IS NULL OR claimed_by LIKE 'manual#%')""",
        (utcnow_iso(), *params),
    )
    background = conn.execute(
        f"""UPDATE reading_organize_jobs
            SET status='queued', claimed_by='', claimed_at=NULL, updated_at=?
            WHERE {where}""",
        (utcnow_iso(), *params),
    )
    return manual.rowcount + background.rowcount
