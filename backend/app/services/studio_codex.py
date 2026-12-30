"""人格工作室独立长期 Codex 对话窗口与后台委托服务（A5）。

核心契约：
- 每个作品拥有独立命名空间与稳定 ``studio_sessions``；首次发言才创建 Codex 线程，
  后续默认恢复同一线程；不同作品、不同人格与修理区完全隔离。
- 讨论模式（``discuss``）严格只读，不拿写锁、不改作品目录；修改模式（``edit``）
  在隔离副本中执行，回写前比对 ``base_sha256``，冲突时绝不覆盖人格新改动。
- 发言先持久化再派发，按 ``(creation_id, request_id)`` 幂等去重；流式事件按序持久化
  支持 ``after_seq`` 断线重放；中断只结束当次执行。
- 底层线程确认不可恢复（``ThreadLostError``）时保留全部原历史，在同窗口创建下一代线程，
  记录接续原因与上下文摘要并写入 ``thread_handoff`` 显式事件。
- 不复用修理区的 ``test`` 提交、宿主维护或发布能力；项目交流绝不进入日常记忆蒸馏。
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
import re
import signal
import time
from pathlib import Path
import selectors
import shutil
import subprocess
import tempfile
import threading
from typing import Any, Callable

from . import daily_persona_activity as activity_gate
from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, InvalidRequest, NotFound, ServiceUnavailable
from ..ids import new_id
from . import studio_controls, studio_creations

from .studio_codex_catalog import (  # noqa: F401
    STUDIO_CATALOG_PROVIDER,
    _CATALOG_CACHE,
    _CATALOG_CACHE_LOCK,
    _CATALOG_FILE_MAX_AGE_SECONDS,
    _CATALOG_TTL_SECONDS,
    _EFFORT_RE,
    _FORBIDDEN_EFFORT_PLACEHOLDERS,
    _FORBIDDEN_MODEL_PLACEHOLDERS,
    _LAST_LIVE_PROBE_WALL,
    _STUDIO_CATALOG_CACHE_FILE,
    _is_forbidden_effort,
    _is_forbidden_model_id,
    _normalize_catalog_models,
    _probe_catalog_from_cache_file,
    _probe_catalog_via_app_server,
    _read_studio_catalog_disk_cache,
    _write_studio_catalog_disk_cache,
    check_codex_availability,
    get_cached_studio_codex_catalog,
    get_studio_codex_catalog,
    validate_codex_model_choice,
)
from .studio_codex_runner import (  # noqa: F401
    MAX_STDERR_LOG_CHARS,
    ThreadLostError,
    _SECRET_RE,
    _THREAD_LOST_ERROR_CODES,
    _THREAD_LOST_PATTERNS,
    _TRANSIENT_ERROR_CODES,
    _TRANSIENT_TEXT_HINTS,
    _classify_thread_lost,
    _default_codex_runner,
    _extract_jsonl_event,
    _is_thread_lost_error,
    _kill_codex_process_group,
    _read_rollout_actual_model_effort,
    _redact_log,
)

VALID_MODES = frozenset({"discuss", "edit"})
MAX_EVENT_ITEMS = 200

_ACTIVE_LOCK = threading.Lock()
_ACTIVE_RUNS: dict[str, dict[str, Any]] = {}


def active_turn_ids() -> set[str]:
    with _ACTIVE_LOCK:
        return {str(v['turn_id']) for v in _ACTIVE_RUNS.values() if v.get('turn_id')}




def _today_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def session_namespace(settings: Settings, persona_id: str, creation_id: str, generation: int) -> str:
    db_hash = hashlib.sha256(str(settings.db_path).encode("utf-8")).hexdigest()[:16]
    return f"studio:{db_hash}:{persona_id}:{creation_id}:g{generation}"


def _build_handoff_summary(settings: Settings, conn, creation_id: str, persona_id: str) -> str:
    ws_dir = studio_creations.creation_workspace_dir(persona_id, creation_id)
    parts: list[str] = []
    proj_md = ws_dir / "PROJECT.md"
    if proj_md.is_file():
        parts.append("PROJECT.md:\n" + proj_md.read_text(encoding="utf-8", errors="replace")[:1500])
    try:
        _, count, _, files = studio_creations.compute_directory_digest(ws_dir)
        file_list = ", ".join(rel for rel, _, _ in files[:25])
        parts.append(f"当前文件（{count} 个）：{file_list or '空'}")
    except Exception:
        pass
    accepted = conn.execute(
        "SELECT version_no, review_note FROM studio_versions WHERE creation_id=? AND review_status='accepted' "
        "ORDER BY version_no DESC LIMIT 1",
        (creation_id,),
    ).fetchone()
    if accepted:
        parts.append(f"最近验收版本：v{accepted['version_no']}（{accepted['review_note'] or '无备注'}）")
    recent_turns = conn.execute(
        "SELECT seq, mode, prompt_text FROM studio_turns WHERE creation_id=? ORDER BY seq DESC LIMIT 3",
        (creation_id,),
    ).fetchall()
    if recent_turns:
        brief = "；".join(f"#{r['seq']}[{r['mode']}]: {r['prompt_text'][:80]}" for r in reversed(recent_turns))
        parts.append(f"近期需求：{brief}")
    return "\n".join(parts)[:3500]


def _append_turn_event(conn, turn_id: str, event_type: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
    row = conn.execute("SELECT events_json FROM studio_turns WHERE id=?", (turn_id,)).fetchone()
    events = json.loads(row["events_json"]) if row and row["events_json"] else []
    seq = (events[-1]["seq"] + 1) if events else 1
    ev = {"seq": seq, "type": event_type, "at": utcnow_iso(), "data": data or {}}
    events.append(ev)
    if len(events) > MAX_EVENT_ITEMS:
        events = events[-MAX_EVENT_ITEMS:]
    conn.execute(
        "UPDATE studio_turns SET events_json=?, updated_at=? WHERE id=?",
        (json.dumps(events, ensure_ascii=False), ev["at"], turn_id),
    )
    return ev


def _emit_studio_event(
    conn,
    *,
    creation_id: str,
    persona_id: str,
    turn_id: str,
    event_type: str,
    dedupe_key: str,
    version_id: str | None = None,
    payload: dict[str, Any] | None = None,
) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO studio_events "
        "(id, creation_id, persona_id, turn_id, version_id, event_type, dedupe_key, payload_json, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            new_id("cevt"),
            creation_id,
            persona_id,
            turn_id,
            version_id,
            event_type,
            dedupe_key,
            json.dumps(payload or {}, ensure_ascii=False),
            utcnow_iso(),
        ),
    )


def _daily_delegation_count(conn, persona_id: str) -> int:
    return studio_controls.daily_delegation_used(conn, persona_id, utc_day=_today_utc())


def _turn_config_verification(
    spec_model: str | None,
    spec_effort: str | None,
    actual_model: str | None,
    actual_effort: str | None,
) -> dict[str, Any]:
    if not spec_model and not spec_effort:
        return {"config_verification": "unrecorded", "config_mismatch_detail": None}
    if not actual_model and not actual_effort:
        return {"config_verification": "user_specified", "config_mismatch_detail": None}
    mismatches: list[str] = []
    if actual_model and spec_model and actual_model != spec_model:
        mismatches.append(f"模型不一致（指定 {spec_model}，实际 {actual_model}）")
    if actual_effort and spec_effort and actual_effort != spec_effort:
        mismatches.append(f"思考等级不一致（指定 {spec_effort}，实际 {actual_effort}）")
    if mismatches:
        return {"config_verification": "mismatch", "config_mismatch_detail": "；".join(mismatches)}
    if actual_model == spec_model and actual_effort == spec_effort:
        return {"config_verification": "verified", "config_mismatch_detail": None}
    return {"config_verification": "user_specified", "config_mismatch_detail": None}


def _serialize_turn(row: Any, *, after_seq: int = 0) -> dict[str, Any]:
    events = json.loads(row["events_json"]) if row["events_json"] else []
    if after_seq > 0:
        events = [e for e in events if int(e.get("seq", 0)) > after_seq]
    return {
        "id": row["id"],
        "session_id": row["session_id"],
        "creation_id": row["creation_id"],
        "persona_id": row["persona_id"],
        "seq": int(row["seq"]),
        "request_id": row["request_id"],
        "actor": row["actor"],
        "mode": row["mode"],
        "prompt_text": row["prompt_text"],
        "reply_text": row["reply_text"],
        "status": row["status"],
        "codex_thread_id": row["codex_thread_id"],
        "codex_model": row["codex_model"] if "codex_model" in row.keys() else None,
        "codex_reasoning_effort": row["codex_reasoning_effort"] if "codex_reasoning_effort" in row.keys() else None,
        "actual_codex_model": row["actual_codex_model"] if "actual_codex_model" in row.keys() else None,
        "actual_codex_reasoning_effort": row["actual_codex_reasoning_effort"] if "actual_codex_reasoning_effort" in row.keys() else None,
        **_turn_config_verification(
            row["codex_model"] if "codex_model" in row.keys() else None,
            row["codex_reasoning_effort"] if "codex_reasoning_effort" in row.keys() else None,
            row["actual_codex_model"] if "actual_codex_model" in row.keys() else None,
            row["actual_codex_reasoning_effort"] if "actual_codex_reasoning_effort" in row.keys() else None,
        ),
        "base_sha256": row["base_sha256"],
        "result_version_id": row["result_version_id"],
        "error_code": row["error_code"],
        "error_message": row["error_message"],
        "events": events,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "finished_at": row["finished_at"],
    }



CODEX_RUNNER: Callable[..., dict[str, Any]] = _default_codex_runner


def get_codex_status(
    settings: Settings,
    creation_id: str,
    *,
    persona_id: str | None = None,
) -> dict[str, Any]:
    conn = connect(settings.db_path)
    try:
        creation = studio_creations._require_creation(conn, creation_id, persona_id=persona_id)
        owner = creation["persona_id"]
        sess = conn.execute("SELECT * FROM studio_sessions WHERE creation_id=?", (creation_id,)).fetchone()
        threads = conn.execute(
            "SELECT * FROM studio_session_threads WHERE creation_id=? ORDER BY generation ASC",
            (creation_id,),
        ).fetchall()
        latest_turn = conn.execute(
            "SELECT * FROM studio_turns WHERE creation_id=? ORDER BY seq DESC LIMIT 1",
            (creation_id,),
        ).fetchone()
        ctrl = studio_controls.build_persona_studio_status(conn, settings, owner, include_host_check=True)
        rework = studio_controls.compute_creation_rework_streak(conn, creation_id)
        return {
            "creation_id": creation_id,
            "persona_id": owner,
            "codex_enabled": bool(ctrl["codex_host_enabled"]),
            "codex_ready": bool(ctrl["codex_host_ready"]),
            "codex_issues": list(ctrl["codex_host_issues"]),
            "delegation_status": creation["delegation_status"],
            "session_id": sess["id"] if sess else None,
            "session_status": sess["status"] if sess else "ready",
            "active_thread_id": sess["active_thread_id"] if sess else None,
            "thread_generation": int(sess["thread_generation"]) if sess else 0,
            "has_handoff": len(threads) > 1,
            "threads": [dict(t) for t in threads],
            "latest_turn": _serialize_turn(latest_turn) if latest_turn else None,
            "daily_used": ctrl["daily_used"],
            "daily_limit": ctrl["daily_limit"],
            "daily_remaining": ctrl["daily_remaining"],
            "quota_summary": ctrl["quota_summary"],
            "reset_at": ctrl["reset_at"],
            "enabled": ctrl["enabled"],
            "disabled_reason": ctrl["disabled_reason"],
            "disabled_at": ctrl["disabled_at"],
            "can_delegate": ctrl["can_delegate"],
            "block_reason": ctrl["block_reason"],
            "block_message": ctrl["block_message"],
            "locked": ctrl["locked"],
            "locked_until": ctrl["locked_until"],
            "consecutive_failures": ctrl["consecutive_failures"],
            "failure_rounds_today": ctrl["failure_rounds_today"],
            "running_task_count": ctrl["running_task_count"],
            "running_tasks": ctrl["running_tasks"],
            "pending_delivery_count": ctrl["pending_delivery_count"],
            "rework_streak": rework["rework_streak"],
            "rework_warning": rework["rework_warning"],
            "persona_controls": ctrl,
        }
    finally:
        conn.close()


def read_codex_chat(
    settings: Settings,
    creation_id: str,
    *,
    persona_id: str | None = None,
    limit: int = 30,
    offset: int = 0,
    query: str = "",
    after_seq: int = 0,
    page_mode: str = "latest",
    before_seq: int | None = None,
    after_turn_seq: int | None = None,
) -> dict[str, Any]:
    limit = max(1, min(int(limit), 100))
    offset = max(0, int(offset))
    conn = connect(settings.db_path)
    try:
        studio_creations._require_creation(conn, creation_id, persona_id=persona_id)
        sess = conn.execute("SELECT * FROM studio_sessions WHERE creation_id=?", (creation_id,)).fetchone()
        threads = [
            dict(t)
            for t in conn.execute(
                "SELECT * FROM studio_session_threads WHERE creation_id=? ORDER BY generation ASC",
                (creation_id,),
            ).fetchall()
        ]
        creation_row = studio_creations._require_creation(conn, creation_id, persona_id=persona_id)
        clauses = ["creation_id = ?"]
        params: list[Any] = [creation_id]
        if query.strip():
            like = f"%{query.strip()}%"
            clauses.append("(prompt_text LIKE ? OR reply_text LIKE ?)")
            params.extend([like, like])
        base_where = "WHERE " + " AND ".join(clauses)
        total = int(conn.execute(f"SELECT COUNT(*) FROM studio_turns {base_where}", params).fetchone()[0])

        eff_mode = "asc" if page_mode == "asc" else "latest"
        if after_turn_seq is not None:
            inc_clauses = [*clauses, "seq > ?"]
            inc_where = "WHERE " + " AND ".join(inc_clauses)
            rows = conn.execute(
                f"SELECT * FROM studio_turns {inc_where} ORDER BY seq ASC LIMIT ?",
                [*params, int(after_turn_seq), limit],
            ).fetchall()
        elif before_seq is not None:
            older_clauses = [*clauses, "seq < ?"]
            older_where = "WHERE " + " AND ".join(older_clauses)
            desc_rows = conn.execute(
                f"SELECT * FROM studio_turns {older_where} ORDER BY seq DESC LIMIT ?",
                [*params, int(before_seq), limit],
            ).fetchall()
            rows = list(reversed(desc_rows))
        elif eff_mode == "asc" or offset > 0:
            rows = conn.execute(
                f"SELECT * FROM studio_turns {base_where} ORDER BY seq ASC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
        else:
            desc_rows = conn.execute(
                f"SELECT * FROM studio_turns {base_where} ORDER BY seq DESC LIMIT ?",
                [*params, limit],
            ).fetchall()
            rows = list(reversed(desc_rows))

        oldest_seq = int(rows[0]["seq"]) if rows else None
        newest_seq = int(rows[-1]["seq"]) if rows else None
        has_older = False
        if oldest_seq is not None:
            older_cnt = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM studio_turns {base_where} AND seq < ?",
                    [*params, oldest_seq],
                ).fetchone()[0]
            )
            has_older = older_cnt > 0

        return {
            "creation_id": creation_id,
            "session_id": sess["id"] if sess else None,
            "active_thread_id": sess["active_thread_id"] if sess else None,
            "thread_generation": int(sess["thread_generation"]) if sess else 0,
            "delegation_status": creation_row["delegation_status"],
            "has_handoff": len(threads) > 1,
            "threads": threads,
            "turns": [_serialize_turn(r, after_seq=after_seq) for r in rows],
            "total": total,
            "limit": limit,
            "offset": offset,
            "page_mode": eff_mode,
            "has_older": has_older,
            "oldest_seq": oldest_seq,
            "newest_seq": newest_seq,
        }
    finally:
        conn.close()


def _execute_turn_sync(
    settings: Settings,
    creation_id: str,
    persona_id: str,
    session_id: str,
    turn_id: str,
    mode: str,
    prompt_text: str,
    acceptance_criteria: list[str],
    notify_when_finished: bool,
    cancel_event: threading.Event,
    runner: Callable[..., dict[str, Any]],
    *,
    codex_model: str = "",
    codex_reasoning_effort: str = "",
) -> dict[str, Any]:
    lock_owner = f"codex:{turn_id}"
    ws_dir = studio_creations.creation_workspace_dir(persona_id, creation_id)
    base_sha: str | None = None
    temp_dir_obj: tempfile.TemporaryDirectory | None = None
    work_dir = ws_dir

    def _emit(ev_type: str, data: dict[str, Any]) -> None:
        c = connect(settings.db_path)
        try:
            with tx(c):
                _append_turn_event(c, turn_id, ev_type, data)
        finally:
            c.close()

    try:
        if mode == "edit":
            studio_creations.acquire_write_lock(settings, creation_id, lock_owner, persona_id=persona_id, ttl_seconds=1800)
            base_sha, _, _, files = studio_creations.compute_directory_digest(ws_dir)
            temp_dir_obj = tempfile.TemporaryDirectory(prefix=f"studio-stage-{creation_id[:12]}-")
            work_dir = Path(temp_dir_obj.name)
            for rel, src_path, _ in files:
                dst = work_dir / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_path, dst)
        else:
            # R1: Discuss mode runs in an isolated READ-ONLY copy, never directly in live ws_dir
            base_sha, _, _, files = studio_creations.compute_directory_digest(ws_dir)
            temp_dir_obj = tempfile.TemporaryDirectory(prefix=f"studio-ro-{creation_id[:12]}-")
            work_dir = Path(temp_dir_obj.name)
            for rel, src_path, _ in files:
                dst = work_dir / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_path, dst)
            for cur_root, dirnames, filenames in os.walk(work_dir, topdown=False):
                for fn in filenames:
                    try:
                        os.chmod(Path(cur_root) / fn, 0o444)
                    except OSError:
                        pass
                try:
                    os.chmod(cur_root, 0o555)
                except OSError:
                    pass

        cancelled_before_start = False
        conn = connect(settings.db_path)
        try:
            with tx(conn):
                now_s = utcnow_iso()
                enabled_now, _dis_reason = studio_controls.is_persona_studio_enabled(settings, persona_id, conn=conn)
                if not enabled_now or cancel_event.is_set():
                    cur_c = conn.execute(
                        "UPDATE studio_turns SET status='interrupted', error_code='cancelled_before_start', "
                        "error_message='人格自主创作已暂停，排队任务在启动前取消', updated_at=?, finished_at=? "
                        "WHERE id=? AND status='queued'",
                        (now_s, now_s, turn_id),
                    )
                    if cur_c.rowcount == 1:
                        conn.execute("UPDATE studio_sessions SET status='ready', updated_at=? WHERE id=?", (now_s, session_id))
                        conn.execute(
                            "UPDATE studio_creations SET delegation_status='idle', "
                            "write_lock_owner = CASE WHEN write_lock_owner=? THEN NULL ELSE write_lock_owner END, "
                            "write_lock_expires_at = CASE WHEN write_lock_owner=? THEN NULL ELSE write_lock_expires_at END, "
                            "updated_at=? WHERE id=? AND delegation_status!='needs_verification'",
                            (lock_owner, lock_owner, now_s, creation_id),
                        )
                        _append_turn_event(conn, turn_id, "cancelled_before_start", {})
                    cancelled_before_start = True
                else:
                    sess = conn.execute("SELECT * FROM studio_sessions WHERE id=?", (session_id,)).fetchone()
                    cur_tid = sess["active_thread_id"]
                    cur_gen = int(sess["thread_generation"])
                    if cur_gen == 0:
                        cur_gen = 1
                    cur_u = conn.execute(
                        "UPDATE studio_turns SET status='running', base_sha256=?, codex_thread_id=?, updated_at=? "
                        "WHERE id=? AND status='queued'",
                        (base_sha, cur_tid, now_s, turn_id),
                    )
                    if cur_u.rowcount != 1:
                        cancelled_before_start = True
                    else:
                        conn.execute("UPDATE studio_sessions SET status='running', updated_at=? WHERE id=?", (now_s, session_id))
                        conn.execute("UPDATE studio_creations SET delegation_status='running', updated_at=? WHERE id=? AND delegation_status!='needs_verification'", (now_s, creation_id))
                        _append_turn_event(conn, turn_id, "started", {"mode": mode, "generation": cur_gen})
        finally:
            conn.close()
        if cancelled_before_start:
            if mode == "edit":
                try:
                    studio_creations.release_write_lock(settings, creation_id, lock_owner, persona_id=persona_id)
                except Exception:
                    pass
            return get_codex_status(settings, creation_id, persona_id=persona_id)

        full_prompt = prompt_text
        if acceptance_criteria:
            full_prompt += "\n\n验收条件：\n" + "\n".join(f"- {c}" for c in acceptance_criteria)

        ns = session_namespace(settings, persona_id, creation_id, cur_gen)
        handoff_summary = ""
        try:
            outcome = runner(
                settings=settings,
                creation_id=creation_id,
                persona_id=persona_id,
                mode=mode,
                prompt_text=full_prompt,
                work_dir=work_dir,
                thread_id=cur_tid,
                namespace=ns,
                handoff_summary="",
                cancel_event=cancel_event,
                emit=_emit,
                codex_model=codex_model,
                codex_reasoning_effort=codex_reasoning_effort,
            )
        except ThreadLostError as lost_exc:
            reason = str(lost_exc) or "underlying_thread_lost"
            conn = connect(settings.db_path)
            try:
                with tx(conn):
                    now = utcnow_iso()
                    if cur_tid:
                        conn.execute(
                            "UPDATE studio_session_threads SET status='lost', handoff_reason=?, closed_at=? "
                            "WHERE session_id=? AND status='active'",
                            (reason[:300], now, session_id),
                        )
                    handoff_summary = _build_handoff_summary(settings, conn, creation_id, persona_id)
                    cur_gen += 1
                    _append_turn_event(
                        conn,
                        turn_id,
                        "thread_handoff",
                        {"reason": reason[:300], "new_generation": cur_gen, "preserved_history": True},
                    )
            finally:
                conn.close()
            ns = session_namespace(settings, persona_id, creation_id, cur_gen)
            outcome = runner(
                settings=settings,
                creation_id=creation_id,
                persona_id=persona_id,
                mode=mode,
                prompt_text=full_prompt,
                work_dir=work_dir,
                thread_id=None,
                namespace=ns,
                handoff_summary=handoff_summary,
                cancel_event=cancel_event,
                emit=_emit,
                codex_model=codex_model,
                codex_reasoning_effort=codex_reasoning_effort,
            )

        reply = str(outcome.get("reply") or "")
        actual_model = str(outcome.get("actual_model") or "").strip() or None
        actual_effort = str(outcome.get("actual_reasoning_effort") or "").strip() or None
        raw_tid = outcome.get("thread_id") or cur_tid
        if not raw_tid and not (bool(outcome.get("interrupted")) or cancel_event.is_set()):
            raise RuntimeError("执行器未返回真实底层线程编号（thread_id）")
        final_tid = str(raw_tid or "")
        interrupted = bool(outcome.get("interrupted")) or cancel_event.is_set()

        # R5: Only persist thread mapping & session active_thread_id when a real non-empty thread_id exists
        if final_tid:
            conn = connect(settings.db_path)
            try:
                with tx(conn):
                    now = utcnow_iso()
                    existing_thr = conn.execute(
                        "SELECT id, codex_thread_id FROM studio_session_threads WHERE session_id=? AND generation=?",
                        (session_id, cur_gen),
                    ).fetchone()
                    if existing_thr is None:
                        conn.execute(
                            "INSERT INTO studio_session_threads "
                            "(id, session_id, creation_id, generation, codex_thread_id, status, handoff_reason, handoff_summary, created_at) "
                            "VALUES (?, ?, ?, ?, ?, 'active', '', ?, ?)",
                            (new_id("cthr"), session_id, creation_id, cur_gen, final_tid, handoff_summary, now),
                        )
                    elif not existing_thr["codex_thread_id"]:
                        conn.execute(
                            "UPDATE studio_session_threads SET codex_thread_id=?, status='active' WHERE id=?",
                            (final_tid, existing_thr["id"]),
                        )
                    conn.execute(
                        "UPDATE studio_sessions SET active_thread_id=?, thread_generation=?, updated_at=? WHERE id=?",
                        (final_tid, cur_gen, now, session_id),
                    )
            finally:
                conn.close()

        if interrupted:
            if mode == "edit":
                studio_creations.release_write_lock(settings, creation_id, lock_owner, persona_id=persona_id)
            conn = connect(settings.db_path)
            try:
                with tx(conn):
                    now = utcnow_iso()
                    cur_i = conn.execute(
                        "UPDATE studio_turns SET status='interrupted', reply_text=?, codex_thread_id=?, updated_at=?, finished_at=? "
                        "WHERE id=? AND status IN ('queued', 'running')",
                        (reply, final_tid or None, now, now, turn_id),
                    )
                    if cur_i.rowcount == 1:
                        conn.execute("UPDATE studio_sessions SET status='ready', updated_at=? WHERE id=?", (now, session_id))
                        conn.execute("UPDATE studio_creations SET delegation_status='idle', updated_at=? WHERE id=? AND delegation_status!='needs_verification'", (now, creation_id))
                        _append_turn_event(conn, turn_id, "interrupted", {})
                        _emit_studio_event(
                            conn, creation_id=creation_id, persona_id=persona_id, turn_id=turn_id,
                            event_type="codex.interrupted", dedupe_key=f"codex:{turn_id}:interrupted",
                            payload={"notify_when_finished": notify_when_finished, "mode": mode},
                        )
            finally:
                conn.close()
            return get_codex_status(settings, creation_id, persona_id=persona_id)

        result_version_id: str | None = None
        final_status = "completed"
        error_code: str | None = None
        error_message = ""
        if mode == "edit":
            assert base_sha is not None
            merged = studio_creations.merge_staged_changes(
                settings,
                creation_id,
                persona_id=persona_id,
                staged_dir=work_dir,
                base_sha256=base_sha,
                owner_token=lock_owner,
            )
            if merged["status"] == "conflict":
                final_status = "conflict"
                error_code = "workspace_conflict"
                error_message = "作品目录在委托期间被人工修改，已保留双方结果并暂停覆盖"
                _emit("conflict", {"conflict_snapshot_rel_path": merged["conflict_snapshot_rel_path"]})
            else:
                result_version_id = merged["version"]["id"]
                _emit("version_created", {"version_id": result_version_id, "version_no": merged["version"]["version_no"]})

        conn = connect(settings.db_path)
        try:
            with tx(conn):
                now = utcnow_iso()
                cur_c = conn.execute(
                    "UPDATE studio_turns SET status=?, reply_text=?, codex_thread_id=?, result_version_id=?, "
                    "actual_codex_model=?, actual_codex_reasoning_effort=?, "
                    "error_code=?, error_message=?, updated_at=?, finished_at=? "
                    "WHERE id=? AND status IN ('queued', 'running')",
                    (final_status, reply, final_tid, result_version_id, actual_model, actual_effort, error_code, error_message, now, now, turn_id),
                )
                if cur_c.rowcount == 1:
                    studio_controls.record_turn_terminal_outcome_locked(
                        conn, settings, persona_id, outcome_status=final_status,
                    )
                    st_term = studio_controls.build_persona_studio_status(
                        conn, settings, persona_id, include_host_check=False, include_catalog_check=False,
                    )
                    if st_term["daily_remaining"] == 0:
                        try:
                            from . import notifications
                            if hasattr(notifications, "record_studio_quota_exhausted"):
                                notifications.record_studio_quota_exhausted(conn, persona_id, st_term, creation_id=creation_id)
                        except Exception:
                            pass
                    conn.execute("UPDATE studio_sessions SET status='ready', updated_at=? WHERE id=?", (now, session_id))
                    if mode == "discuss":
                        next_status = "needs_verification" if studio_creations.has_unrecovered_journal(settings, creation_id) else "idle"
                        conn.execute("UPDATE studio_creations SET delegation_status=?, updated_at=? WHERE id=? AND delegation_status!='needs_verification'", (next_status, now, creation_id))
                    _append_turn_event(conn, turn_id, final_status, {"result_version_id": result_version_id})
                    _emit_studio_event(
                        conn,
                        creation_id=creation_id,
                        persona_id=persona_id,
                        turn_id=turn_id,
                        version_id=result_version_id,
                        event_type=f"codex.{final_status}",
                        dedupe_key=f"codex:{turn_id}:{final_status}",
                        payload={"notify_when_finished": notify_when_finished, "mode": mode, "result_version_id": result_version_id},
                    )
        finally:
            conn.close()
        return get_codex_status(settings, creation_id, persona_id=persona_id)

    except Exception as exc:
        conn = connect(settings.db_path)
        try:
            with tx(conn):
                now = utcnow_iso()
                cur_f = conn.execute(
                    "UPDATE studio_turns SET status='failed', error_code='codex_failed', error_message=?, "
                    "updated_at=?, finished_at=? WHERE id=? AND status IN ('queued', 'running')",
                    (str(exc)[:400], now, now, turn_id),
                )
                if cur_f.rowcount == 1:
                    guard = studio_controls.record_turn_terminal_outcome_locked(
                        conn, settings, persona_id, outcome_status="failed",
                    )
                    conn.execute("UPDATE studio_sessions SET status='ready', updated_at=? WHERE id=?", (now, session_id))
                    conn.execute(
                        "UPDATE studio_creations SET delegation_status='failed', "
                        "write_lock_owner = CASE WHEN write_lock_owner=? THEN NULL ELSE write_lock_owner END, "
                        "write_lock_expires_at = CASE WHEN write_lock_owner=? THEN NULL ELSE write_lock_expires_at END, "
                        "updated_at=? WHERE id=? AND delegation_status!='needs_verification'",
                        (lock_owner, lock_owner, now, creation_id),
                    )
                    _append_turn_event(conn, turn_id, "failed", {"error": str(exc)[:300], "guard_event": guard.get("guard_event")})
                    _emit_studio_event(
                        conn,
                        creation_id=creation_id,
                        persona_id=persona_id,
                        turn_id=turn_id,
                        event_type="codex.failed",
                        dedupe_key=f"codex:{turn_id}:failed",
                        payload={
                            "notify_when_finished": notify_when_finished,
                            "error": str(exc)[:300],
                            "guard_event": guard.get("guard_event"),
                            "locked_until": guard.get("locked_until"),
                        },
                    )
                    if guard.get("guard_event") in ("first_round_locked", "auto_disabled"):
                        try:
                            from . import notifications
                            if hasattr(notifications, "record_studio_guard_event"):
                                st_now = studio_controls.build_persona_studio_status(
                                    conn, settings, persona_id, include_host_check=False, include_catalog_check=False,
                                )
                                notifications.record_studio_guard_event(
                                    conn, persona_id, guard, st_now, creation_id=creation_id,
                                )
                        except Exception:
                            pass
        finally:
            conn.close()
        return get_codex_status(settings, creation_id, persona_id=persona_id)
    finally:
        if temp_dir_obj is not None:
            try:
                tpath = Path(temp_dir_obj.name)
                if tpath.exists():
                    for cur_root, dirnames, filenames in os.walk(tpath):
                        try:
                            os.chmod(cur_root, 0o700)
                        except OSError:
                            pass
                        for fn in filenames:
                            try:
                                os.chmod(Path(cur_root) / fn, 0o600)
                            except OSError:
                                pass
            except Exception:
                pass
            temp_dir_obj.cleanup()
        with _ACTIVE_LOCK:
            entry = _ACTIVE_RUNS.get(creation_id)
            if entry and entry.get("turn_id") == turn_id:
                _ACTIVE_RUNS.pop(creation_id, None)


def ask_codex(
    settings: Settings,
    creation_id: str,
    *,
    persona_id: str,
    message: str,
    mode: str = "discuss",
    request_id: str | None = None,
    acceptance_criteria: list[str] | None = None,
    notify_when_finished: bool = False,
    background: bool = True,
    runner: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Persist a Codex delegation turn first (idempotent on request_id), then dispatch."""
    if not settings.studio_codex_enabled:
        raise ServiceUnavailable("工作室 Codex 委托功能当前已停用；你仍可自行制作、预览和展示作品。")
    if mode not in VALID_MODES:
        raise InvalidRequest("mode 必须是 discuss（只读讨论）或 edit（隔离修改）")
    clean_msg = (message or "").strip()
    if not clean_msg or len(clean_msg) > 8000:
        raise InvalidRequest("消息内容不能为空且不超过 8000 字")
    req_id = (request_id or "").strip() or new_id("creq")
    criteria = [str(c).strip()[:300] for c in (acceptance_criteria or []) if str(c).strip()][:10]

    effective_runner = runner or CODEX_RUNNER
    if effective_runner is _default_codex_runner:
        avail = check_codex_availability(settings)
        if not avail["ready"]:
            raise ServiceUnavailable(
                "工作室 Codex 执行环境尚未就绪，已阻止错误受理（你仍可自行编辑、预览和展示作品）："
                + "；".join(avail["issues"])
            )

    # P1-1: Probe studio Codex catalog OUTSIDE any SQLite write lock so slow/stalled catalog
    # discovery can NEVER block user pause, emergency interrupt, or other DB writers!
    catalog_snap = get_studio_codex_catalog(settings)

    conn = connect(settings.db_path)
    try:
        with tx(conn):
            activity_gate.require_enabled(conn, persona_id)
            creation = studio_creations._require_creation(conn, creation_id, persona_id=persona_id)
            if creation["lifecycle_status"] == "archived":
                raise Conflict("已归档的作品不能发起新的委托，请先恢复为活跃状态")
            if mode == "edit":
                studio_creations._require_no_unrecovered_journal(settings, creation_id)
                if creation["delegation_status"] == "needs_verification":
                    raise Conflict(
                        f"作品 {creation_id} 当前处于待核实保护状态（needs_verification），已禁止发起编辑委托；"
                        "可先只读讨论或在人工核实解除后再编辑",
                        detail={"code_hint": "creation_recovery_blocked", "creation_id": creation_id},
                    )
            sess = conn.execute("SELECT * FROM studio_sessions WHERE creation_id=?", (creation_id,)).fetchone()
            if sess is None:
                raise NotFound("作品会话未初始化")

            existing = conn.execute(
                "SELECT * FROM studio_turns WHERE creation_id=? AND request_id=?",
                (creation_id, req_id),
            ).fetchone()
            if existing is not None:
                ctrl_replay = studio_controls.build_persona_studio_status(conn, settings, persona_id, include_host_check=False, catalog_snapshot=catalog_snap)
                return {
                    "deduplicated": True,
                    "turn": _serialize_turn(existing),
                    "persona_controls": ctrl_replay,
                    "quota_summary": ctrl_replay["quota_summary"],
                }

            # Unified persona master switch, lock, concurrency & daily quota admission inside exclusive tx!
            ctrl_now = studio_controls.build_persona_studio_status(conn, settings, persona_id, include_host_check=False, catalog_snapshot=catalog_snap)
            if not ctrl_now["enabled"]:
                raise Conflict(
                    ctrl_now["block_message"],
                    detail={"code_hint": ctrl_now["block_reason"], "persona_controls": ctrl_now},
                )
            if not ctrl_now["codex_config_valid"]:
                raise Conflict(
                    "当前没有可用的用户指定执行配置，请等待用户设置，无需重试。",
                    detail={
                        "code_hint": "codex_config_required",
                        "codex_config_issue": ctrl_now["codex_config_issue"],
                        "codex_config_message": ctrl_now["codex_config_message"],
                        "persona_controls": ctrl_now,
                    },
                )
            pinned_model = str(ctrl_now["codex_model"])
            pinned_effort = str(ctrl_now["codex_reasoning_effort"])
            if ctrl_now["locked"]:
                raise Conflict(
                    ctrl_now["block_message"],
                    detail={
                        "code_hint": "delegation_locked",
                        "locked_until": ctrl_now["locked_until"],
                        "persona_controls": ctrl_now,
                    },
                )

            # P1-10: Check BOTH queued and running across creations & turns inside the exclusive write tx!
            busy_creation = conn.execute(
                "SELECT id, persona_id FROM studio_creations WHERE delegation_status='running' LIMIT 1"
            ).fetchone()
            if busy_creation is not None:
                raise Conflict(
                    "当前已有进行中的工作室委托任务（并发上限为 1），请等待完成或先中断",
                    detail={"code_hint": "studio_codex_busy", "busy_creation_id": busy_creation["id"], "persona_controls": ctrl_now},
                )
            busy_turn = conn.execute(
                "SELECT creation_id FROM studio_turns WHERE status IN ('queued', 'running') LIMIT 1"
            ).fetchone()
            if busy_turn is not None:
                raise Conflict(
                    "当前已有进行中的工作室委托任务（并发上限为 1），请等待完成或先中断",
                    detail={"code_hint": "studio_codex_busy", "busy_creation_id": busy_turn["creation_id"], "persona_controls": ctrl_now},
                )

            if ctrl_now["daily_used"] >= ctrl_now["daily_limit"]:
                raise Conflict(
                    ctrl_now["block_message"],
                    detail={
                        "code_hint": "studio_codex_quota_exceeded",
                        "used": ctrl_now["daily_used"],
                        "limit": ctrl_now["daily_limit"],
                        "reset_at": ctrl_now["reset_at"],
                        "persona_controls": ctrl_now,
                    },
                )

            turn_id = new_id("cturn")
            now = utcnow_iso()
            next_seq = int(
                conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM studio_turns WHERE session_id=?", (sess["id"],)).fetchone()[0]
            )
            conn.execute(
                "INSERT INTO studio_turns "
                "(id, session_id, creation_id, persona_id, seq, request_id, actor, mode, prompt_text, reply_text, "
                "codex_model, codex_reasoning_effort, status, events_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'persona', ?, ?, '', ?, ?, 'queued', '[]', ?, ?)",
                (turn_id, sess["id"], creation_id, persona_id, next_seq, req_id, mode, clean_msg, pinned_model, pinned_effort, now, now),
            )
            conn.execute(
                "UPDATE studio_creations SET delegation_status='running', updated_at=? WHERE id=? AND delegation_status!='needs_verification'",
                (now, creation_id),
            )
            _append_turn_event(conn, turn_id, "queued", {"mode": mode, "request_id": req_id})
        persisted = conn.execute("SELECT * FROM studio_turns WHERE id=?", (turn_id,)).fetchone()
        turn_dict = _serialize_turn(persisted)
        session_id = sess["id"]
        ctrl_after_accept = studio_controls.build_persona_studio_status(
            conn, settings, persona_id, include_host_check=False, catalog_snapshot=catalog_snap,
        )
        rework_info = studio_controls.compute_creation_rework_streak(conn, creation_id)
    finally:
        conn.close()

    cancel_event = threading.Event()

    def _run():
        _execute_turn_sync(
            settings,
            creation_id,
            persona_id,
            session_id,
            turn_id,
            mode,
            clean_msg,
            criteria,
            notify_when_finished,
            cancel_event,
            effective_runner,
            codex_model=pinned_model,
            codex_reasoning_effort=pinned_effort,
        )

    if background:
        th = threading.Thread(target=_run, name=f"studio-codex-{turn_id[:10]}", daemon=True)
        with _ACTIVE_LOCK:
            _ACTIVE_RUNS[creation_id] = {"turn_id": turn_id, "cancel_event": cancel_event, "thread": th}
        try:
            th.start()
        except Exception as exc:
            with _ACTIVE_LOCK:
                _ACTIVE_RUNS.pop(creation_id, None)
            c_fail = connect(settings.db_path)
            try:
                now_f = utcnow_iso()
                with tx(c_fail):
                    cur_tf = c_fail.execute(
                        "UPDATE studio_turns SET status='failed', error_code='thread_start_failed', error_message=?, updated_at=?, finished_at=? "
                        "WHERE id=? AND status IN ('queued', 'running')",
                        (f"后台线程启动失败：{exc}", now_f, now_f, turn_id),
                    )
                    if cur_tf.rowcount == 1:
                        guard = studio_controls.record_turn_terminal_outcome_locked(
                            c_fail, settings, persona_id, outcome_status="failed",
                        )
                        c_fail.execute(
                            "UPDATE studio_creations SET delegation_status='idle', updated_at=? WHERE id=? AND delegation_status!='needs_verification'",
                            (now_f, creation_id),
                        )
                        if guard.get("guard_event") in ("first_round_locked", "auto_disabled"):
                            try:
                                from . import notifications
                                if hasattr(notifications, "record_studio_guard_event"):
                                    st_f = studio_controls.build_persona_studio_status(
                                        c_fail, settings, persona_id, include_host_check=False, include_catalog_check=False,
                                    )
                                    notifications.record_studio_guard_event(
                                        c_fail, persona_id, guard, st_f, creation_id=creation_id,
                                    )
                            except Exception:
                                pass
            finally:
                c_fail.close()
            raise ServiceUnavailable(f"无法启动工作室委托后台线程：{exc}") from exc
        out_bg: dict[str, Any] = {
            "deduplicated": False,
            "turn": turn_dict,
            "persona_controls": ctrl_after_accept,
            "quota_summary": ctrl_after_accept["quota_summary"],
            "acceptance_notice": f"已受理，名额已预留。{ctrl_after_accept['quota_summary']}",
        }
        if rework_info["rework_warning"]:
            out_bg["rework_warning"] = rework_info["rework_warning"]
        return out_bg

    with _ACTIVE_LOCK:
        _ACTIVE_RUNS[creation_id] = {"turn_id": turn_id, "cancel_event": cancel_event, "thread": None}
    _run()
    conn = connect(settings.db_path)
    try:
        final_row = conn.execute("SELECT * FROM studio_turns WHERE id=?", (turn_id,)).fetchone()
        ctrl_final = studio_controls.build_persona_studio_status(conn, settings, persona_id, include_host_check=False, catalog_snapshot=catalog_snap)
        out_sync: dict[str, Any] = {
            "deduplicated": False,
            "turn": _serialize_turn(final_row),
            "persona_controls": ctrl_final,
            "quota_summary": ctrl_final["quota_summary"],
        }
        if rework_info["rework_warning"]:
            out_sync["rework_warning"] = rework_info["rework_warning"]
        return out_sync
    finally:
        conn.close()


def interrupt_codex(
    settings: Settings,
    creation_id: str,
    *,
    persona_id: str | None = None,
    actor: str = "persona",
    turn_id: str | None = None,
) -> dict[str, Any]:
    """Interrupt only the currently active execution for this creation (optionally bound to turn_id)."""
    conn = connect(settings.db_path)
    try:
        creation = studio_creations._require_creation(conn, creation_id, persona_id=persona_id)
        owner = creation["persona_id"]
    finally:
        conn.close()

    req_tid = str(turn_id or "").strip() or None
    with _ACTIVE_LOCK:
        entry = _ACTIVE_RUNS.get(creation_id)
        if entry:
            if req_tid and entry["turn_id"] != req_tid:
                return {
                    "interrupted": False,
                    "reason": "turn_mismatch",
                    "turn_id": entry["turn_id"],
                    "requested_turn_id": req_tid,
                    "actor": actor,
                }
            entry["cancel_event"].set()
            return {"interrupted": True, "turn_id": entry["turn_id"], "actor": actor}

    conn = connect(settings.db_path)
    try:
        running = conn.execute(
            "SELECT id, session_id FROM studio_turns WHERE creation_id=? AND status IN ('queued','running') "
            "ORDER BY seq DESC LIMIT 1",
            (creation_id,),
        ).fetchone()
        if running is None:
            return {"interrupted": False, "reason": "not_running", "turn_id": None, "requested_turn_id": req_tid, "actor": actor}
        if req_tid and str(running["id"]) != req_tid:
            return {
                "interrupted": False,
                "reason": "turn_mismatch",
                "turn_id": str(running["id"]),
                "requested_turn_id": req_tid,
                "actor": actor,
            }
        now = utcnow_iso()
        with tx(conn):
            conn.execute(
                "UPDATE studio_turns SET status='interrupted', updated_at=?, finished_at=? WHERE id=?",
                (now, now, running["id"]),
            )
            conn.execute("UPDATE studio_sessions SET status='ready', updated_at=? WHERE id=?", (now, running["session_id"]))
            conn.execute(
                "UPDATE studio_creations SET delegation_status='idle', write_lock_owner=NULL, "
                "write_lock_expires_at=NULL, updated_at=? WHERE id=?",
                (now, creation_id),
            )
            _append_turn_event(conn, running["id"], "interrupted", {"actor": actor})
            _emit_studio_event(
                conn, creation_id=creation_id, persona_id=owner, turn_id=running["id"],
                event_type="codex.interrupted", dedupe_key=f"codex:{running['id']}:interrupted",
                payload={"actor": actor},
            )
        return {"interrupted": True, "turn_id": running["id"], "actor": actor}
    finally:
        conn.close()
