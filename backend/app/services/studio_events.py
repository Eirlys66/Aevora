"""人格工作室持久事件、自主唤醒上下文注入、合并去重与防循环通知调度（A6）。

核心约束：
- 按需在 ``daily_autonomy_wake.build_wake_prompt_context`` 提供工作室可用性、少量活跃项目与待查看事件；
  绝不自动把念头变成项目，不额外调用模型批量分析。
- 复用现有自主唤醒开关、额度、静默时段与忙碌互斥机制：关闭开关时绝不绕过，忙碌或额度不足时延迟保留事件。
- 多个待通知事件按人格合并为一次唤醒通知，按事件 ID 集合生成确定性幂等键防重复派发。
- 单作品 1 小时内超过 ``MAX_NOTIFY_PER_CREATION_PER_HOUR`` 次自动唤醒通知时触发循环保护，仅保留事件供下次合适回合查看。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
from typing import Any, Callable

from ..clock import utcnow, utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..ids import new_id
from . import daily_autonomy_config as cfg_mod
from . import daily_autonomy_wake as wake_mod

MAX_NOTIFY_PER_CREATION_PER_HOUR = 3


def record_preview_failed_event(
    settings: Settings,
    *,
    creation_id: str,
    persona_id: str,
    version_id: str,
    errors: list[str],
) -> None:
    """Persist a deduplicated ``preview.failed`` studio event."""
    dedupe_key = f"preview:{creation_id}:{version_id}:failed"
    payload = {"version_id": version_id, "errors": list(errors[:5])}
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT OR IGNORE INTO studio_events "
                "(id, creation_id, persona_id, turn_id, version_id, event_type, dedupe_key, payload_json, created_at) "
                "VALUES (?, ?, ?, NULL, ?, 'preview.failed', ?, ?, ?)",
                (
                    new_id("cevt"),
                    creation_id,
                    persona_id,
                    version_id,
                    dedupe_key,
                    json.dumps(payload, ensure_ascii=False),
                    utcnow_iso(),
                ),
            )
    finally:
        conn.close()


def list_pending_events(
    settings: Settings,
    persona_id: str,
    *,
    limit: int = 20,
    notify_only: bool = False,
    non_notify_only: bool = False,
    newest_first: bool = False,
) -> list[dict[str, Any]]:
    limit = max(1, min(int(limit), 100))
    order = "DESC" if newest_first else "ASC"
    extra = ""
    if notify_only:
        extra = " AND json_extract(e.payload_json, '$.notify_when_finished') = 1"
    elif non_notify_only:
        extra = " AND COALESCE(json_extract(e.payload_json, '$.notify_when_finished'), 0) != 1"
    conn = connect(settings.db_path)
    try:
        rows = conn.execute(
            "SELECT e.*, c.title AS creation_title FROM studio_events e "
            "JOIN studio_creations c ON c.id = e.creation_id "
            f"WHERE e.persona_id = ? AND e.consumed_at IS NULL AND e.event_type != 'studio.notify_dispatched'{extra} "
            f"ORDER BY e.created_at {order}, e.rowid {order} LIMIT ?",
            (persona_id, limit),
        ).fetchall()
        out = []
        for r in rows:
            try:
                payload = json.loads(r["payload_json"]) if r["payload_json"] else {}
            except Exception:
                payload = {}
            out.append({
                "id": r["id"],
                "creation_id": r["creation_id"],
                "creation_title": r["creation_title"],
                "persona_id": r["persona_id"],
                "turn_id": r["turn_id"],
                "version_id": r["version_id"],
                "event_type": r["event_type"],
                "dedupe_key": r["dedupe_key"],
                "payload": payload,
                "created_at": r["created_at"],
            })
        return out
    finally:
        conn.close()


def mark_events_consumed(settings: Settings, persona_id: str, event_ids: list[str]) -> int:
    clean_ids = [str(eid).strip() for eid in event_ids if str(eid).strip()]
    if not clean_ids:
        return 0
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            placeholders = ",".join("?" for _ in clean_ids)
            cur = conn.execute(
                f"UPDATE studio_events SET consumed_at = ? "
                f"WHERE persona_id = ? AND consumed_at IS NULL AND id IN ({placeholders})",
                [now, persona_id, *clean_ids],
            )
        return int(cur.rowcount)
    finally:
        conn.close()


def mark_ordinary_events_consumed(settings: Settings, persona_id: str, event_ids: list[str]) -> int:
    """#1 (P1): Strictly consume ONLY ordinary (non-notify_when_finished) unconsumed events.

    Never consumes completion notifications (notify_when_finished=true), ensuring overflow
    notifications (e.g. 6th/7th of 7) or unrelated scheduled wakes can NEVER wipe pending notifications.
    """
    clean_ids = [str(eid).strip() for eid in event_ids if str(eid).strip()]
    if not clean_ids:
        return 0
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            placeholders = ",".join("?" for _ in clean_ids)
            cur = conn.execute(
                f"UPDATE studio_events SET consumed_at = ? "
                f"WHERE persona_id = ? AND consumed_at IS NULL AND id IN ({placeholders}) "
                "AND COALESCE(json_extract(payload_json, '$.notify_when_finished'), 0) != 1",
                [now, persona_id, *clean_ids],
            )
        return int(cur.rowcount)
    finally:
        conn.close()


def list_events_by_ids(settings: Settings, persona_id: str, event_ids: list[str]) -> list[dict[str, Any]]:
    """Fetch an exact snapshot of studio events by ID (scoped to persona_id, preserving newest-first order)."""
    clean_ids = [str(eid).strip() for eid in (event_ids or []) if str(eid).strip()]
    if not clean_ids:
        return []
    placeholders = ",".join("?" for _ in clean_ids)
    conn = connect(settings.db_path)
    try:
        rows = conn.execute(
            "SELECT e.*, c.title AS creation_title FROM studio_events e "
            "JOIN studio_creations c ON c.id = e.creation_id "
            f"WHERE e.persona_id = ? AND e.id IN ({placeholders}) "
            "ORDER BY e.created_at DESC, e.rowid DESC",
            [persona_id, *clean_ids],
        ).fetchall()
        out = []
        for r in rows:
            try:
                payload = json.loads(r["payload_json"]) if r["payload_json"] else {}
            except Exception:
                payload = {}
            out.append({
                "id": r["id"],
                "creation_id": r["creation_id"],
                "creation_title": r["creation_title"],
                "persona_id": r["persona_id"],
                "turn_id": r["turn_id"],
                "version_id": r["version_id"],
                "event_type": r["event_type"],
                "payload": payload,
                "consumed_at": r["consumed_at"],
                "created_at": r["created_at"],
            })
        return out
    finally:
        conn.close()


def build_studio_wake_context(
    settings: Settings,
    persona_id: str,
    *,
    event_ids: list[str] | None = None,
    rendered_events_out: list[dict[str, Any]] | None = None,
) -> str:
    """Build concise, truthful Studio summary for ``build_wake_prompt_context``.

    When ``event_ids`` is supplied (even ``[]``), renders ONLY that exact frozen snapshot so
    prompt injection and post-dispatch consumption share the exact same event set.
    """
    from . import studio_controls
    studio_enabled, dis_reason = studio_controls.is_persona_studio_enabled(settings, persona_id)
    if not studio_enabled:
        return f"创作工作室（studio 分组）：{studio_controls.format_disabled_message(dis_reason)}"

    conn = connect(settings.db_path)
    try:
        creations = conn.execute(
            "SELECT id, title, lifecycle_status, delegation_status, published_version_id "
            "FROM studio_creations WHERE persona_id = ? AND lifecycle_status != 'archived' "
            "ORDER BY updated_at DESC LIMIT 5",
            (persona_id,),
        ).fetchall()
    finally:
        conn.close()

    pending = (
        list_events_by_ids(settings, persona_id, event_ids)
        if event_ids is not None
        else select_wake_summary_events(settings, persona_id, limit=6)
    )
    if rendered_events_out is not None:
        rendered_events_out.extend(pending)
    from . import studio_codex as _studio_codex
    _codex_avail = _studio_codex.check_codex_availability(settings)
    if not _codex_avail["enabled"]:
        codex_hint = "当前编程助手委托开关已关闭，但你仍可自行制作、预览、查看历史和展示"
    elif not _codex_avail["ready"]:
        _brief_reason = (_codex_avail["issues"][0] if _codex_avail["issues"] else "执行环境未就绪")[:80]
        codex_hint = f"当前编程助手执行环境尚未就绪（{_brief_reason}），暂不可发起新委托，但你仍可自行制作、预览、查看历史和展示"
    else:
        codex_hint = "可自行制作，也可通过 studio 分组向编程助手讨论或委托"
    st_ctrl = studio_controls.get_persona_studio_status(settings, persona_id, include_host_check=False)
    quota_note = f"{st_ctrl['quota_summary']}，重置时间 {st_ctrl['reset_at']}"
    if st_ctrl["locked"] and st_ctrl["locked_until"]:
        quota_note += f"；当前委托锁定至 {st_ctrl['locked_until']}（到期前不可委托，仍可自行创作）"
    lines = [
        f"创作工作室（studio 分组）：可用（{codex_hint}；{quota_note}；无创作指标，不会自动把念头变成项目）。"
    ]
    if creations:
        lines.append("当前工作室项目：")
        for c in creations:
            pub = "已展示" if c["published_version_id"] else "未展示"
            lines.append(f"- [{c['id']}] {c['title']}（{c['lifecycle_status']} / 委托:{c['delegation_status']} / {pub}）")
    if pending:
        lines.append("待查看的工作室结果事件：")
        for ev in pending:
            lines.append(f"- [{ev['creation_id']}] {ev['creation_title']}：{ev['event_type']}")
    return "\n".join(lines)


def select_wake_summary_events(settings: Settings, persona_id: str, *, limit: int = 6) -> list[dict[str, Any]]:
    """Select the exact slice of pending studio events injected into a wake prompt context."""
    return list_pending_events(settings, persona_id, limit=limit, newest_first=True)


def select_ordinary_summary_event_ids(settings: Settings, persona_id: str, *, limit: int = 6) -> list[str]:
    """Return ONLY the ordinary (non-notify) event IDs that actually appear in the current wake context slice."""
    shown = select_wake_summary_events(settings, persona_id, limit=limit)
    return [ev["id"] for ev in shown if not bool(ev["payload"].get("notify_when_finished"))]


def reconcile_completed_notify_claims(
    settings: Settings,
    persona_id: str,
    now: datetime | None = None,
) -> int:
    """Reconcile completed studio-notification turns whose HTTP receipt was lost before
    Worker could mark events consumed.

    Uses a SINGLE SQLite connection and exits immediately when there are no unconsumed
    studio events, so idle polls incur zero history-scan overhead regardless of claim history.
    Marks BOTH delivered ``studio_notify_event_ids`` and delivered ordinary
    ``delivered_studio_event_ids`` consumed in one batch transaction.
    """
    current = now or utcnow()
    now_iso = current.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    conn = connect(settings.db_path)
    try:
        pending_rows = conn.execute(
            "SELECT id, creation_id, payload_json FROM studio_events "
            "WHERE persona_id = ? AND consumed_at IS NULL",
            (persona_id,),
        ).fetchall()
        if not pending_rows:
            return 0

        pending_notify: dict[str, str] = {}
        pending_ordinary: set[str] = set()
        for pr in pending_rows:
            eid = str(pr["id"])
            try:
                payload = json.loads(pr["payload_json"]) if pr["payload_json"] else {}
            except Exception:
                payload = {}
            if bool(payload.get("notify_when_finished")):
                pending_notify[eid] = str(pr["creation_id"])
            else:
                pending_ordinary.add(eid)

        claim_rows = conn.execute(
            "SELECT c.idempotency_key, t.wake_meta_json "
            "FROM daily_autonomous_wake_claims c "
            "JOIN daily_turns t ON t.id = c.turn_id "
            "WHERE c.persona_id = ? AND c.status = 'completed' "
            "AND c.idempotency_key LIKE 'studio-notify-%' "
            "AND t.status = 'completed' AND t.wake_meta_json IS NOT NULL "
            "ORDER BY c.updated_at DESC LIMIT 20",
            (persona_id,),
        ).fetchall()
        if not claim_rows:
            return 0

        ids_to_consume: list[str] = []
        audit_rows: list[tuple[str, str, str, str]] = []
        for row in claim_rows:
            if not pending_notify and not pending_ordinary:
                break
            try:
                meta = json.loads(row["wake_meta_json"]) if row["wake_meta_json"] else {}
            except Exception:
                continue
            if not isinstance(meta, dict):
                continue
            merged_key = str(row["idempotency_key"] or "")

            raw_notify = meta.get("studio_notify_event_ids")
            matched_notify = (
                [str(x) for x in raw_notify if str(x) in pending_notify]
                if isinstance(raw_notify, list)
                else []
            )
            if matched_notify:
                cids = sorted({pending_notify.pop(eid) for eid in matched_notify})
                ids_to_consume.extend(matched_notify)
                ev_json = json.dumps(
                    {"merged_key": merged_key, "event_ids": matched_notify, "reconciled": True},
                    ensure_ascii=False,
                )
                for cid in cids:
                    audit_rows.append((cid, f"studio-dispatched:{cid}:{merged_key}", ev_json, now_iso))

            if meta.get("studio_context_ok") is not False:
                raw_ord = meta.get("delivered_studio_event_ids")
                matched_ord = (
                    [str(x) for x in raw_ord if str(x) in pending_ordinary]
                    if isinstance(raw_ord, list)
                    else []
                )
                if matched_ord:
                    for eid in matched_ord:
                        pending_ordinary.discard(eid)
                    ids_to_consume.extend(matched_ord)

        if not ids_to_consume:
            return 0

        unique_ids = list(dict.fromkeys(ids_to_consume))
        placeholders = ",".join("?" for _ in unique_ids)
        with tx(conn):
            cur = conn.execute(
                f"UPDATE studio_events SET consumed_at = ? "
                f"WHERE persona_id = ? AND consumed_at IS NULL AND id IN ({placeholders})",
                [now_iso, persona_id, *unique_ids],
            )
            reconciled = int(cur.rowcount or 0)
            for cid, dkey, ev_json, ts in audit_rows:
                aid = new_id("cevt")
                conn.execute(
                    "INSERT OR IGNORE INTO studio_events "
                    "(id, creation_id, persona_id, turn_id, version_id, event_type, dedupe_key, payload_json, consumed_at, created_at) "
                    "VALUES (?, ?, ?, NULL, NULL, 'studio.notify_dispatched', ?, ?, ?, ?)",
                    (aid, cid, persona_id, dkey, ev_json, ts, ts),
                )
        return reconciled
    except Exception:
        return 0
    finally:
        conn.close()


_reconcile_completed_notify_claims = reconcile_completed_notify_claims


def dispatch_pending_studio_notifications(
    settings: Settings,
    persona_id: str,
    *,
    now: datetime | None = None,
    dispatch_fn: Callable[..., dict[str, Any]] | None = None,
    reconciled: bool = False,
) -> dict[str, Any]:
    """Merge & dispatch pending ``notify_when_finished`` studio events under wake guardrails.

    Filters by ``notify_when_finished=true`` in SQL BEFORE applying pagination so ordinary events
    can never starve completion notifications (e.g. 20 ordinary events + 1 completion notification).
    """
    current = now or utcnow()
    if not reconciled:
        reconcile_completed_notify_claims(settings, persona_id, current)
    from . import studio_controls
    studio_enabled, _dis_reason = studio_controls.is_persona_studio_enabled(settings, persona_id)
    if not studio_enabled:
        return {"status": "skipped", "reason": "persona_studio_disabled", "event_count": 0}
    pending = list_pending_events(settings, persona_id, limit=20, notify_only=True)
    if not pending:
        return {"status": "noop", "reason": "no_pending_notifications", "event_count": 0}

    conn = connect(settings.db_path)
    try:
        cfg = cfg_mod.read_config(conn, settings, persona_id)
        if not (settings.autonomous_wake_enabled or cfg.get("natural_wake_enabled")):
            return {"status": "skipped", "reason": "wake_disabled", "event_count": len(pending)}

        conv_id = wake_mod.select_target_conversation(conn, persona_id)
        if not conv_id:
            return {"status": "deferred", "reason": "no_target_conversation", "event_count": len(pending)}

        if wake_mod.has_pending_turn(conn, conv_id):
            return {"status": "deferred", "reason": "conversation_busy", "event_count": len(pending)}

        elig_ok, elig_reason = wake_mod.check_eligibility(conn, settings, persona_id, source="scheduled", now=current, conversation_id=conv_id)
        if not elig_ok:
            return {"status": "deferred", "reason": str(elig_reason or "ineligible"), "event_count": len(pending)}

        # Loop guard: cap automatic wake notifications per creation within a rolling 1-hour window.
        cutoff = (current - timedelta(hours=1)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        eligible_events: list[dict[str, Any]] = []
        suppressed_creations: set[str] = set()
        for ev in pending:
            cid = ev["creation_id"]
            recent_count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM studio_events WHERE creation_id=? AND event_type='studio.notify_dispatched' AND created_at >= ?",
                    (cid, cutoff),
                ).fetchone()[0]
            )
            if recent_count >= MAX_NOTIFY_PER_CREATION_PER_HOUR:
                suppressed_creations.add(cid)
            else:
                eligible_events.append(ev)
    finally:
        conn.close()

    if not eligible_events:
        return {
            "status": "suppressed_loop_guard",
            "reason": "loop_guard_exceeded",
            "suppressed_creations": sorted(suppressed_creations),
            "event_count": len(pending),
        }

    # #5 (P2 · R3): Respect AutonomyWakeRequest.reason max_length=500 with strict char budget.
    # Only include & consume events that actually fit inside the <= 500 char merged reason!
    max_reason_chars = 500
    batch: list[dict[str, Any]] = []
    summary_parts: list[str] = []
    for ev in eligible_events[:5]:
        raw_title = str(ev.get("creation_title") or "未命名作品").strip()
        short_title = raw_title if len(raw_title) <= 36 else (raw_title[:35] + "…")
        short_cid = str(ev.get("creation_id") or "")[:14]
        part = f"{short_title}[{short_cid}]({ev['event_type']})"
        candidate_parts = [*summary_parts, part]
        candidate_reason = f"工作室完成通知（合并 {len(candidate_parts)} 条）：" + "、".join(candidate_parts)
        if len(candidate_reason) > max_reason_chars and batch:
            break
        batch.append(ev)
        summary_parts.append(part)

    event_ids = sorted(ev["id"] for ev in batch)
    merged_key = "studio-notify-" + hashlib.sha256(",".join(event_ids).encode("utf-8")).hexdigest()[:20]
    reason = f"工作室完成通知（合并 {len(batch)} 条）：" + "、".join(summary_parts)
    if len(reason) > max_reason_chars:
        reason = reason[: max_reason_chars - 1] + "…"

    if dispatch_fn is None:
        return {
            "status": "ready",
            "conversation_id": conv_id,
            "idempotency_key": merged_key,
            "reason": reason,
            "event_ids": event_ids,
        }

    import inspect as _inspect
    _d_kwargs: dict[str, Any] = {
        "settings": settings,
        "persona_id": persona_id,
        "conversation_id": conv_id,
        "source": "scheduled",
        "reason": reason,
        "idempotency_key": merged_key,
    }
    try:
        _sig = _inspect.signature(dispatch_fn)
        _has_varkw = any(p.kind == _inspect.Parameter.VAR_KEYWORD for p in _sig.parameters.values())
        if _has_varkw or "notify_event_ids" in _sig.parameters:
            _d_kwargs["notify_event_ids"] = event_ids
    except (TypeError, ValueError):
        pass
    dispatch_result = dispatch_fn(**_d_kwargs)
    if not dispatch_result or not dispatch_result.get("ok"):
        return {
            "status": "deferred",
            "reason": "dispatch_failed",
            "event_ids": event_ids,
        }

    # Mark events consumed and record loop-guard audit entries ONLY after successful dispatch.
    mark_events_consumed(settings, persona_id, event_ids)
    now_iso = current.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            for cid in sorted({ev["creation_id"] for ev in batch}):
                aid = new_id("cevt")
                conn.execute(
                    "INSERT INTO studio_events "
                    "(id, creation_id, persona_id, turn_id, version_id, event_type, dedupe_key, payload_json, consumed_at, created_at) "
                    "VALUES (?, ?, ?, NULL, NULL, 'studio.notify_dispatched', ?, ?, ?, ?)",
                    (
                        aid,
                        cid,
                        persona_id,
                        f"studio-dispatched:{cid}:{aid}",
                        json.dumps({"merged_key": merged_key, "event_ids": event_ids}, ensure_ascii=False),
                        now_iso,
                        now_iso,
                    ),
                )
    finally:
        conn.close()

    ret: dict[str, Any] = {
        "status": "dispatched",
        "conversation_id": conv_id,
        "idempotency_key": merged_key,
        "reason": reason,
        "event_ids": event_ids,
        "suppressed_creations": sorted(suppressed_creations),
    }
    if isinstance(dispatch_result, dict) and "confirmed_studio_event_ids" in dispatch_result:
        ret["confirmed_studio_event_ids"] = dispatch_result["confirmed_studio_event_ids"]
    return ret

