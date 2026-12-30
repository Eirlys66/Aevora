"""自主唤醒后台调度器（Worker 独立线程）：消费到点预约 + 自然唤醒随机机会。"""

from __future__ import annotations

from datetime import datetime, timezone
import inspect
import json
import logging
import random
import threading
from typing import Any, Callable
import urllib.error
import urllib.request

from . import daily_persona_activity as activity_gate
from ..clock import utcnow
from ..config import Settings
from ..db import connect, tx
from . import daily_autonomy_config as cfg_mod
from . import daily_autonomy_wake as wake_mod

log = logging.getLogger("aevora.worker.autonomy")


def _http_dispatch_wake(
    settings: Settings,
    conversation_id: str,
    *,
    source: str,
    reason: str,
    wakeup_id: str | None,
    idempotency_key: str,
    studio_event_ids: list[str] | None = None,
    studio_notify_event_ids: list[str] | None = None,
    timeout: int = 300,
) -> dict[str, Any]:
    base = (settings.autonomous_wake_api_base or f"http://127.0.0.1:{settings.api_port}").rstrip("/")
    url = f"{base}/api/daily/conversations/{conversation_id}/wake"
    body: dict[str, Any] = {
        "source": source,
        "reason": reason,
        "wakeup_id": wakeup_id,
        "idempotency_key": idempotency_key,
    }
    if studio_event_ids is not None:
        body["studio_event_ids"] = list(studio_event_ids)
    if studio_notify_event_ids is not None:
        body["studio_notify_event_ids"] = list(studio_notify_event_ids)
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if settings.api_token:
        headers["Authorization"] = f"Bearer {settings.api_token}"
    req = urllib.request.Request(url, data=payload, method="POST", headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _invoke_dispatcher(dispatcher: Callable[..., Any], settings: Settings, conversation_id: str, **kwargs: Any) -> Any:
    """Pass ``studio_event_ids`` when the dispatcher accepts it or **kwargs (preserving legacy test stubs)."""
    try:
        sig = inspect.signature(dispatcher)
        accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        if not accepts_var_kw:
            if "studio_event_ids" not in sig.parameters:
                kwargs.pop("studio_event_ids", None)
            if "studio_notify_event_ids" not in sig.parameters:
                kwargs.pop("studio_notify_event_ids", None)
    except (TypeError, ValueError):
        pass
    return dispatcher(settings, conversation_id, **kwargs)

def run_wake_round(
    settings: Settings,
    *,
    now: datetime | None = None,
    rand: Callable[[], float] | None = None,
    dispatch_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """扫描所有活跃人格，优先触发到点自唤醒预约，其次按冷却与概率尝试自然唤醒。"""
    moment = now.astimezone(timezone.utc) if now is not None else utcnow()
    rng = rand or random.random
    dispatcher = dispatch_fn or _http_dispatch_wake
    summary: dict[str, Any] = {"checked": 0, "triggered": [], "skipped": [], "errors": []}

    conn = connect(settings.db_path)
    try:
        if not settings.autonomous_wake_enabled and not cfg_mod.any_natural(conn, settings):
            return {**summary, "reason": "disabled"}
        personas = [
            str(r["id"])
            for r in conn.execute("SELECT id FROM daily_personas WHERE status='active' ORDER BY created_at, id")
        ]
    finally:
        conn.close()

    for persona_id in personas:
        with activity_gate.activity(settings, persona_id, "wake") as allowed:
            if not allowed:
                continue
            summary["checked"] += 1
            conn = connect(settings.db_path)
            try:
                cfg = cfg_mod.read_config(conn, settings, persona_id)
                if cfg_mod.is_quiet_hours(cfg, moment):
                    summary["skipped"].append({"persona_id": persona_id, "reason": "quiet_hours"})
                    continue
                target_cid = wake_mod.select_target_conversation(conn, persona_id)
                if not target_cid:
                    summary["skipped"].append({"persona_id": persona_id, "reason": "no_conversation"})
                    continue

                # The UI switch controls natural wakes, not the existing scheduled-wake gate.
                due = wake_mod.claim_due_wakeup(conn, persona_id, moment) if settings.autonomous_wake_enabled else None
                studio_reconciled = False
                if due is None:
                    # P1-11: Check pending studio completion notifications before natural wake.
                    from . import studio_events as _studio_events
                    conn.close()
                    # Reconcile lost-receipt completed studio turns BEFORE freezing the event snapshot.
                    _studio_events.reconcile_completed_notify_claims(settings, persona_id, moment)
                    studio_reconciled = True
                    # #2 (P1 · R3): Freeze ONE shared snapshot of studio events for BOTH prompt assembly AND consumption!
                    frozen_events = _studio_events.select_wake_summary_events(settings, persona_id, limit=6)
                    frozen_all_ids = [ev["id"] for ev in frozen_events]
                    shown_ordinary_ids = [
                        ev["id"] for ev in frozen_events if not bool(ev["payload"].get("notify_when_finished"))
                    ]

                    def _studio_dispatch_adapter(
                        *,
                        settings: Settings,
                        persona_id: str,
                        conversation_id: str,
                        source: str,
                        reason: str,
                        idempotency_key: str,
                        notify_event_ids: list[str] | None = None,
                    ) -> dict[str, Any]:
                        try:
                            res = _invoke_dispatcher(
                                dispatcher,
                                settings,
                                conversation_id,
                                source=source,
                                reason=reason,
                                wakeup_id=None,
                                idempotency_key=idempotency_key,
                                studio_event_ids=frozen_all_ids,
                                studio_notify_event_ids=notify_event_ids,
                            )
                            if isinstance(res, dict) and res.get("ok") is False:
                                return {"ok": False, "error": res.get("error") or "dispatch_rejected"}
                            out_res: dict[str, Any] = {"ok": True, "result": res}
                            if isinstance(res, dict) and "confirmed_studio_event_ids" in res:
                                out_res["confirmed_studio_event_ids"] = res["confirmed_studio_event_ids"]
                            return out_res
                        except Exception as exc:  # noqa: BLE001
                            log.warning("工作室完成通知派发失败 persona=%s: %s", persona_id, exc)
                            return {"ok": False, "error": str(exc)}

                    studio_res = _studio_events.dispatch_pending_studio_notifications(
                        settings, persona_id, now=moment, dispatch_fn=_studio_dispatch_adapter, reconciled=True,
                    )
                    if studio_res.get("status") == "dispatched":
                        if "confirmed_studio_event_ids" in studio_res:
                            confirmed = studio_res["confirmed_studio_event_ids"]
                            if isinstance(confirmed, list):
                                notify_set = set(studio_res.get("event_ids") or [])
                                ordinary_to_consume = [eid for eid in confirmed if eid not in notify_set]
                                if ordinary_to_consume:
                                    _studio_events.mark_ordinary_events_consumed(settings, persona_id, ordinary_to_consume)
                        elif shown_ordinary_ids:
                            _studio_events.mark_ordinary_events_consumed(settings, persona_id, shown_ordinary_ids)
                        summary["triggered"].append({
                            "persona_id": persona_id,
                            "conversation_id": studio_res.get("conversation_id") or target_cid,
                            "source": "studio_notification",
                            "wakeup_id": None,
                            "event_ids": studio_res.get("event_ids") or [],
                        })
                        continue
                    if studio_res.get("status") == "deferred" and studio_res.get("reason") == "dispatch_failed":
                        summary["errors"].append({
                            "persona_id": persona_id,
                            "source": "studio_notification",
                            "error": "dispatch_failed",
                        })
                        continue
                    conn = connect(settings.db_path)

                if due is not None:
                    ok, why = wake_mod.check_eligibility(
                        conn, settings, persona_id, now=moment, source="scheduled", conversation_id=target_cid,
                    )
                    if not ok:
                        summary["skipped"].append({"persona_id": persona_id, "reason": why, "source": "scheduled"})
                        continue
                    idem = f"wake:sched:{due['id']}:{due['next_wake_at']}"
                    source, reason, wakeup_id = "scheduled", str(due["reason"]), str(due["id"])
                else:
                    if not cfg["natural_wake_enabled"]:
                        summary["skipped"].append({"persona_id": persona_id, "reason": "natural_disabled"})
                        continue
                    ok, why = wake_mod.check_eligibility(
                        conn, settings, persona_id, now=moment, source="natural", conversation_id=target_cid,
                    )
                    if not ok:
                        summary["skipped"].append({"persona_id": persona_id, "reason": why, "source": "natural"})
                        continue
                    with tx(conn):
                        wake_mod.record_natural_check(conn, persona_id, moment)
                    if rng() >= float(cfg["natural_wake_probability"]):
                        summary["skipped"].append({"persona_id": persona_id, "reason": "probability_miss", "source": "natural"})
                        continue
                    slot = moment.strftime("%Y%m%d%H%M")
                    idem = f"wake:nat:{persona_id}:{slot}"
                    source, reason, wakeup_id = "natural", "", None
            finally:
                conn.close()

            try:
                from . import studio_controls as _studio_controls, studio_events as _studio_events
                if not studio_reconciled:
                    _studio_events.reconcile_completed_notify_claims(settings, persona_id, moment)
                _studio_en, _ = _studio_controls.is_persona_studio_enabled(settings, persona_id)
                if _studio_en:
                    frozen_events = _studio_events.select_wake_summary_events(settings, persona_id, limit=6)
                    frozen_all_ids = [ev["id"] for ev in frozen_events]
                    shown_ordinary_ids = [
                        ev["id"] for ev in frozen_events if not bool(ev["payload"].get("notify_when_finished"))
                    ]
                else:
                    frozen_all_ids = []
                    shown_ordinary_ids = []
                reg_res = _invoke_dispatcher(
                    dispatcher,
                    settings,
                    target_cid,
                    source=source,
                    reason=reason,
                    wakeup_id=wakeup_id,
                    idempotency_key=idem,
                    studio_event_ids=frozen_all_ids,
                )
                to_consume: list[str]
                if isinstance(reg_res, dict) and "confirmed_studio_event_ids" in reg_res:
                    c_list = reg_res["confirmed_studio_event_ids"]
                    to_consume = [str(eid) for eid in c_list] if isinstance(c_list, list) else []
                else:
                    to_consume = shown_ordinary_ids
                if to_consume:
                    try:
                        _studio_events.mark_ordinary_events_consumed(settings, persona_id, to_consume)
                    except Exception:
                        pass
                summary["triggered"].append({
                    "persona_id": persona_id,
                    "conversation_id": target_cid,
                    "source": source,
                    "wakeup_id": wakeup_id,
                })
            except Exception as exc:  # noqa: BLE001
                log.warning("自主唤醒派发失败 persona=%s source=%s: %s", persona_id, source, exc)
                summary["errors"].append({"persona_id": persona_id, "source": source, "error": str(exc)})

    return summary


class AutonomousWakeLoop:
    """常驻线程：按间隔扫描到期自唤醒与自然唤醒机会。"""

    def __init__(self, settings: Settings, *, interval: float | None = None) -> None:
        self.settings = settings
        self.interval = float(interval if interval is not None else settings.autonomous_wake_interval_seconds)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="aevora-autonomous-wake", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                run_wake_round(self.settings)
            except Exception:
                log.exception("自主唤醒扫描轮次异常")
            self._stop.wait(self.interval)
