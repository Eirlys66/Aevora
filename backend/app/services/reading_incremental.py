"""按当前材料选择阶段或讨论整理。每空间一条本地授权，未完成的领取随租期失效。"""
from __future__ import annotations

import json
from contextlib import closing
from dataclasses import dataclass
from datetime import timedelta

from ..clock import iso_utc, utcnow, utcnow_iso
from ..db import connect, tx
from ..errors import Conflict, Forbidden, NotFound
from ..ids import new_id
from . import daily_persona_activity
from .reading_door import get_door_state_conn
from .reading_filter import ReadableMaterialFilter
from .reading_organize_jobs import LEASE_SECONDS, LeaseLost
from .reading_organizer import require_organizer_ready
from .reading_permissions import assert_space_access, owner_reader, owner_opened

PREFIX = "reading_incremental:"


def _scope(space):
    return [space["current_version_id"], space["current_round"], space["perm_version"]]


def _load(conn, space):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (PREFIX + space["space_id"],)).fetchone()
    state = json.loads(row[0]) if row else {}
    return state if state.get("scope") == _scope(space) else {}


def _store(conn, space_id, state):
    conn.execute(
        "INSERT INTO meta(key,value,updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET "
        "value=excluded.value, updated_at=excluded.updated_at",
        (PREFIX + space_id, json.dumps(state), utcnow_iso()),
    )


def _confirmation(space):
    return json.dumps([space["space_id"], *_scope(space)], separators=(",", ":"))


def status(conn, space):
    state = _load(conn, space)
    return {"incremental_scope": _confirmation(space),
            "incremental_enabled": bool(state), "incremental_failed": bool(state.get("failed")),
            "incremental_available": space["space_kind"] == "coread"}


def configure(settings, space_id, reader, enabled, expected_scope):
    if reader.kind != "user":
        raise Forbidden("仅用户可以授权阶段和讨论整理")
    if enabled:
        require_organizer_ready(settings, space_id)
    with closing(connect(settings.db_path)) as conn, tx(conn):
        space = assert_space_access(conn, space_id, reader)
        if not enabled:
            conn.execute("DELETE FROM meta WHERE key=?", (PREFIX + space_id,))
            return
        if expected_scope is not None and expected_scope != _confirmation(space):
            raise Conflict("书籍、轮次或空间权限已变化，请刷新后重新确认")
        if not space["auto_organize_enabled"] or space["space_kind"] != "coread":
            raise Conflict("请先在共读空间开启章节整理")
        ReadableMaterialFilter.for_persona(conn, space_id, space["persona_id"])
        if not _load(conn, space):
            _store(conn, space_id, {"scope": _scope(space)})


def _active(conn, space):
    if (not space["auto_organize_enabled"] or get_door_state_conn(conn, persist_expiry=False)["is_locked"]
            or not conn.execute("SELECT 1 FROM meta WHERE key='reading_organize_worker_enabled' AND value='1'").fetchone()):
        return False
    daily_persona_activity.require_enabled(conn, space["persona_id"])
    return True


def _next(conn, space):
    """从有效摘要、共享讨论及已有失效标记推导待办，避免逐条回复入队。"""
    from .reading_summaries import DEFAULT_STAGE_WINDOW

    flt = ReadableMaterialFilter.for_persona(conn, space["space_id"], space["persona_id"])
    args = (flt.space_id, flt.version_id, flt.round_number)
    opened = owner_opened(conn, space, flt.round_number)
    for row in conn.execute(
        """SELECT h.chapter_index, MAX(h.end_para_index) AS last_para
           FROM reading_highlights h JOIN reading_annotations a ON a.highlight_id=h.id
           WHERE h.space_id=? AND h.version_id=? AND h.round_number=? AND h.deleted_at IS NULL
           AND h.anchor_status!='unmatched' AND h.visibility='space' AND a.visibility='space' AND a.deleted_at IS NULL
           AND a.round_number=h.round_number AND a.space_id=h.space_id
           AND NOT EXISTS (SELECT 1 FROM reading_annotation_digests d WHERE d.space_id=h.space_id
             AND d.version_id=h.version_id AND d.round_number=h.round_number AND d.scope_kind='chapter'
             AND d.chapter_index=h.chapter_index AND (d.is_manual_override=1 OR d.is_stale=0))
           GROUP BY h.chapter_index ORDER BY MIN(a.created_at), h.chapter_index""", args,
    ):
        if row[0] in opened and (not flt.cap_pos or row[1] < flt.cap_pos[0]):
            return "discussion", row[0]

    width = DEFAULT_STAGE_WINDOW
    for row in conn.execute(
        """SELECT (c.chapter_index / :n) * :n AS first, MAX(c.covered_end_para) AS last_para
           FROM reading_chapter_summaries c
           WHERE c.space_id=:sp AND c.version_id=:ver AND c.round_number=:rnd AND c.is_stale=0
           AND NOT EXISTS (SELECT 1 FROM json_each(c.sources_json) j
             WHERE json_extract(j.value,'$.kind')='coverage' AND json_extract(j.value,'$.complete')=0)
           AND NOT EXISTS (SELECT 1 FROM reading_stage_summaries s WHERE s.space_id=c.space_id
             AND s.version_id=c.version_id AND s.round_number=c.round_number
             AND s.stage_start_chapter=(c.chapter_index / :n)*:n AND s.stage_end_chapter=s.stage_start_chapter+:n-1
             AND (s.is_manual_override=1 OR s.is_stale=0))
           GROUP BY first HAVING COUNT(*)=:n ORDER BY first""",
        {"sp": flt.space_id, "ver": flt.version_id, "rnd": flt.round_number, "n": width},
    ):
        if (not flt.cap_pos or row[1] < flt.cap_pos[0]) and all(
            flt.is_chapter_opened(i) for i in range(row[0], row[0] + width)
        ):
            return "stage", row[0]
    return None


@dataclass(frozen=True)
class Claim:
    space_id: str
    kind: str
    chapter: int
    token: str

    def check(self, conn, *, finish=False, failed=False):
        """事务内同时复核授权和原始凭据。成功发布与结束领取共用同一事务。"""
        space = assert_space_access(conn, self.space_id, owner_reader())
        state = _load(conn, space)
        if (state.get("token") != self.token or state.get("expires", "") <= utcnow_iso()
                or not _active(conn, space)):
            raise LeaseLost("整理授权或本次领取已失效")
        if finish:
            state = {"scope": state["scope"], "failed": failed}
        else:
            state["expires"] = iso_utc(utcnow() + timedelta(seconds=LEASE_SECONDS))
        _store(conn, self.space_id, state)


def _claim(settings):
    with closing(connect(settings.db_path)) as conn:
        keys = conn.execute("SELECT key FROM meta WHERE key GLOB ? ORDER BY updated_at,key", (PREFIX + "*",)).fetchall()
        for row in keys:
            sid = row[0][len(PREFIX):]
            try:
                with tx(conn):
                    space = assert_space_access(conn, sid, owner_reader())
                    state = _load(conn, space)
                    if (not state or state.get("failed") or state.get("expires", "") > utcnow_iso()
                            or not _active(conn, space)):
                        continue
                    target = _next(conn, space)
                    if not target:
                        continue
                    token = new_id("lease")
                    state.update(token=token, expires=iso_utc(utcnow() + timedelta(seconds=LEASE_SECONDS)))
                    _store(conn, sid, state)
                    return Claim(sid, *target, token)
            except (Conflict, Forbidden, NotFound):
                continue
    return None


def run_one(settings, model_fn):
    from . import reading_summaries as summaries

    claim = _claim(settings)
    if not claim:
        return None
    args = (settings, claim.space_id)
    reader = owner_reader(settings.owner_id)
    ch = claim.chapter
    try:
        if claim.kind == "discussion":
            summaries.generate_annotation_digest(*args, reader, chapter_index=ch, claim=claim, model_fn=model_fn)
        else:
            summaries.generate_stage_summary(
                *args, ch, ch + summaries.DEFAULT_STAGE_WINDOW - 1, reader, claim=claim, model_fn=model_fn,
            )
        status = "succeeded"
    except Exception as exc:
        # 模型异常不自动重发，原文和供应商返回不写入状态或日志。
        try:
            with closing(connect(settings.db_path)) as conn, tx(conn):
                claim.check(conn, finish=True, failed=not isinstance(exc, (Conflict, Forbidden)))
            status = "deferred" if isinstance(exc, (Conflict, Forbidden)) else "failed"
        except (Conflict, Forbidden, NotFound):
            status = "superseded"
    return {"kind": claim.kind, "status": status}
