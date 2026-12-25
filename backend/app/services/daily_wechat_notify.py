"""Persona-scoped one-way WeChat notification tool (`notify_wechat`).

Protocol contract (bridge-side isolated endpoint, configured outside Git):
- POST <configured endpoint>
- Send JSON:   {"op":"notify","idempotency_key":"<unique_id>","text":"..."}
- Status JSON: {"op":"status","output_id":"<output_id>"}
- Signature:
    body_hash = sha256(raw_json_bytes).hexdigest()  # lowercase hex
    signing_input = f"PIP-AQING-V1\\n{unix_sec}\\n{uuid_nonce}\\n{body_hash}"  # no trailing newline
    headers: X-Pip-Timestamp, X-Pip-Nonce, X-Pip-Signature (standard Base64 Ed25519)
- Delivery semantics:
    Only `delivered` confirms the notification reached WeChat.
    `unknown` must NOT blindly resend with a new idempotency_key; any retry reuses the original
    idempotency_key and original text.
- Persistence & timeline:
    Records each notification (original text, timestamps, delivery status) in per-persona `meta`
    ledger + `daily_events` (`daily.wechat.notify`) and injects a concise cross-window summary
    so even brand-new conversation windows know what was sent and whether it was delivered.
"""
from __future__ import annotations

import asyncio
import base64
from contextlib import closing
from datetime import datetime
import hashlib
import json
import logging
import os
from pathlib import Path
import time
from typing import Any, Callable
import urllib.error
import urllib.request
import uuid
from zoneinfo import ZoneInfo

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import InvalidRequest
from ..ids import new_id
from . import daily_external_tools

logger = logging.getLogger(__name__)

SIGNING_PREFIX = "PIP-AQING-V1"
MAX_TEXT_CHARS = 1000
MAX_LOG_ENTRIES = 50
CONTEXT_RECENT_LIMIT = 5
STATUS_POLL_DELAYS_SEC = (0.8, 1.5, 2.0)
HTTP_TIMEOUT_SEC = 15

NOTIFY_WECHAT = {
    "type": "function",
    "function": {
        "name": "notify_wechat",
        "description": (
            "向对方发送一条单向微信通知（桥会自动加前缀，直接写正文即可，无需手写前缀）。"
            "仅支持单向送达，无法接收微信回复；受每小时频率限制，仅在确有需要联系或提醒对方时使用。"
            "若返回 delivery_status 为 unknown（送达状态未知），切勿盲目重复发送。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": "要发到微信的通知正文（1–1000 字）",
                },
            },
            "required": ["text"],
            "additionalProperties": False,
        },
    },
}

TOOLS: dict[str, dict[str, Any]] = {"notify_wechat": NOTIFY_WECHAT}


def _config_path(settings: Settings) -> Path:
    override = os.environ.get("AEVORA_WECHAT_NOTIFY_CONFIG", "").strip()
    if override:
        return Path(override)
    return settings.db_path.parent / "wechat_notify.json"


def load_persona_config(settings: Settings, persona_id: str) -> dict[str, Any] | None:
    """Load protected per-persona bridge config (never returns or logs secrets to model)."""
    path = _config_path(settings)
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.warning("wechat_notify config unreadable path=%s", path)
        return None
    personas = raw.get("personas") if isinstance(raw, dict) else None
    if not isinstance(personas, dict):
        return None
    entry = personas.get(persona_id)
    if not isinstance(entry, dict) or entry.get("enabled") is not True:
        return None
    endpoint = str(entry.get("endpoint") or "").strip()
    private_key_pem = str(entry.get("private_key_pem") or "").strip()
    if not endpoint.startswith("https://") or not private_key_pem:
        return None
    return {
        "endpoint": endpoint,
        "private_key_pem": private_key_pem,
        "key_id": str(entry.get("key_id") or ""),
    }


def definitions(settings: Settings, persona_id: str) -> list[dict[str, Any]]:
    return [NOTIFY_WECHAT] if load_persona_config(settings, persona_id) is not None else []


def sign_request(
    private_key_pem: str,
    body_bytes: bytes,
    *,
    timestamp: int | None = None,
    nonce: str | None = None,
) -> dict[str, str]:
    """Compute PIP-AQING-V1 Ed25519 signature headers over raw JSON bytes."""
    key = serialization.load_pem_private_key(private_key_pem.encode("utf-8"), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("wechat_notify private key must be Ed25519")
    ts = str(int(timestamp if timestamp is not None else time.time()))
    nonce_val = str(nonce or uuid.uuid4())
    body_hash = hashlib.sha256(body_bytes).hexdigest()
    signing_input = f"{SIGNING_PREFIX}\n{ts}\n{nonce_val}\n{body_hash}".encode("utf-8")
    sig_b64 = base64.b64encode(key.sign(signing_input)).decode("ascii")
    return {
        "Content-Type": "application/json",
        "X-Pip-Timestamp": ts,
        "X-Pip-Nonce": nonce_val,
        "X-Pip-Signature": sig_b64,
    }


def _default_http_post(url: str, body_bytes: bytes, headers: dict[str, str], timeout: int) -> tuple[int, str]:
    req = urllib.request.Request(url, data=body_bytes, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
        except Exception:
            pass
        return int(exc.code), detail


def _parse_bridge_response(status_code: int, raw_text: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw_text) if raw_text.strip() else {}
    except ValueError:
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}
    output_id = str(parsed.get("output_id") or parsed.get("id") or "").strip() or None
    raw_status = str(parsed.get("delivery_status") or parsed.get("status") or "").strip().lower()
    err = str(parsed.get("error") or parsed.get("detail") or parsed.get("message") or "").strip() or None

    if status_code in (400, 401, 403, 404, 422, 429):
        return {
            "delivery_status": "failed",
            "output_id": output_id,
            "bridge_error": err or f"http_{status_code}",
            "raw_status": raw_status or f"http_{status_code}",
        }
    if status_code >= 500 or status_code < 200:
        return {
            "delivery_status": "unknown",
            "output_id": output_id,
            "bridge_error": err or f"http_{status_code}",
            "raw_status": raw_status or f"http_{status_code}",
        }
    if raw_status == "delivered" and parsed.get("actual_delivery") is not False:
        return {"delivery_status": "delivered", "output_id": output_id, "bridge_error": None, "raw_status": raw_status}
    if raw_status in ("failed", "rejected", "error", "rate_limited"):
        return {
            "delivery_status": "failed",
            "output_id": output_id,
            "bridge_error": err or raw_status,
            "raw_status": raw_status,
        }
    # Pending / queued / accepted / unknown / missing -> never claim delivered
    return {
        "delivery_status": "unknown",
        "output_id": output_id,
        "bridge_error": err,
        "raw_status": raw_status or "unknown",
    }


def _meta_key(persona_id: str) -> str:
    return f"wechat_notify_log:{persona_id}"


def list_notifications(conn, persona_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (_meta_key(persona_id),)).fetchone()
    if not row:
        return []
    try:
        items = json.loads(row["value"])
    except (TypeError, ValueError):
        return []
    if not isinstance(items, list):
        return []
    return [x for x in items if isinstance(x, dict)][:limit]


def _upsert_notification(conn, persona_id: str, record: dict[str, Any]) -> None:
    items = list_notifications(conn, persona_id, limit=MAX_LOG_ENTRIES)
    updated = False
    for idx, item in enumerate(items):
        if item.get("id") == record["id"]:
            items[idx] = record
            updated = True
            break
    if not updated:
        items.insert(0, record)
    items = items[:MAX_LOG_ENTRIES]
    now = utcnow_iso()
    conn.execute(
        "INSERT INTO meta(key,value,updated_at) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
        (_meta_key(persona_id), json.dumps(items, ensure_ascii=False), now),
    )


def _record_timeline_event(conn, conversation_id: str | None, turn_id: str | None, record: dict[str, Any]) -> None:
    if not conversation_id:
        return
    payload = {
        "notification_id": record["id"],
        "idempotency_key": record["idempotency_key"],
        "text": record["text"],
        "output_id": record.get("output_id"),
        "delivery_status": record["delivery_status"],
        "bridge_error": record.get("bridge_error"),
        "created_at": record["created_at"],
        "delivered_at": record.get("delivered_at"),
    }
    conn.execute(
        "INSERT INTO daily_events(conversation_id,turn_id,type,payload,created_at) VALUES(?,?,?,?,?)",
        (conversation_id, turn_id, "daily.wechat.notify", json.dumps(payload, ensure_ascii=False), utcnow_iso()),
    )


def _query_status_once(
    cfg: dict[str, Any],
    output_id: str,
    *,
    http_post: Callable[[str, bytes, dict[str, str], int], tuple[int, str]],
) -> dict[str, Any]:
    body_bytes = json.dumps({"op": "status", "output_id": output_id}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    headers = sign_request(cfg["private_key_pem"], body_bytes)
    try:
        code, raw = http_post(cfg["endpoint"], body_bytes, headers, HTTP_TIMEOUT_SEC)
        return _parse_bridge_response(code, raw)
    except Exception as exc:
        return {"delivery_status": "unknown", "output_id": output_id, "bridge_error": type(exc).__name__, "raw_status": "transport_error"}


def send_wechat_notification(
    settings: Settings,
    persona_id: str,
    text: str,
    *,
    conversation_id: str | None = None,
    turn_id: str | None = None,
    idempotency_key: str | None = None,
    notification_id: str | None = None,
    http_post: Callable[[str, bytes, dict[str, str], int], tuple[int, str]] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    """Sign, send, optionally poll delivery status, and persist to ledger & timeline."""
    clean_text = text.strip()
    if not 1 <= len(clean_text) <= MAX_TEXT_CHARS:
        raise InvalidRequest(f"微信通知正文须为 1–{MAX_TEXT_CHARS} 字")
    cfg = load_persona_config(settings, persona_id)
    if cfg is None:
        raise InvalidRequest("当前人格未开启微信单向通知")

    post = http_post or _default_http_post
    sleeper = sleep_fn or time.sleep

    nid = notification_id or new_id("wxn")
    idem = idempotency_key or nid
    created_at = utcnow_iso()

    record: dict[str, Any] = {
        "id": nid,
        "persona_id": persona_id,
        "conversation_id": conversation_id,
        "turn_id": turn_id,
        "idempotency_key": idem,
        "text": clean_text,
        "output_id": None,
        "delivery_status": "unknown",
        "bridge_error": None,
        "created_at": created_at,
        "updated_at": created_at,
        "delivered_at": None,
    }

    # Persist initial record BEFORE outbound network call so crash/timeout never loses idempotency_key.
    with closing(connect(settings.db_path)) as conn, tx(conn):
        _upsert_notification(conn, persona_id, record)

    body_bytes = json.dumps(
        {"op": "notify", "idempotency_key": idem, "text": clean_text},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    headers = sign_request(cfg["private_key_pem"], body_bytes)

    try:
        code, raw = post(cfg["endpoint"], body_bytes, headers, HTTP_TIMEOUT_SEC)
        parsed = _parse_bridge_response(code, raw)
    except Exception as exc:
        logger.warning("wechat_notify send transport error persona=%s id=%s err=%s", persona_id, nid, type(exc).__name__)
        parsed = {"delivery_status": "unknown", "output_id": None, "bridge_error": f"transport:{type(exc).__name__}", "raw_status": "transport_error"}

    output_id = parsed.get("output_id")
    delivery_status = parsed["delivery_status"]
    bridge_error = parsed.get("bridge_error")

    # If we received an output_id and delivery isn't terminal yet, poll status briefly with fresh nonces.
    if output_id and delivery_status == "unknown":
        for delay in STATUS_POLL_DELAYS_SEC:
            sleeper(delay)
            polled = _query_status_once(cfg, output_id, http_post=post)
            delivery_status = polled["delivery_status"]
            if polled.get("bridge_error"):
                bridge_error = polled["bridge_error"]
            if delivery_status in ("delivered", "failed"):
                break

    now = utcnow_iso()
    record["output_id"] = output_id
    record["delivery_status"] = delivery_status
    record["bridge_error"] = bridge_error
    record["updated_at"] = now
    if delivery_status == "delivered":
        record["delivered_at"] = now

    with closing(connect(settings.db_path)) as conn, tx(conn):
        _upsert_notification(conn, persona_id, record)
        _record_timeline_event(conn, conversation_id, turn_id, record)

    return record


def refresh_notification_status(
    settings: Settings,
    persona_id: str,
    notification_id: str,
    *,
    http_post: Callable[[str, bytes, dict[str, str], int], tuple[int, str]] | None = None,
) -> dict[str, Any]:
    """Query status for an existing notification using its saved output_id."""
    cfg = load_persona_config(settings, persona_id)
    if cfg is None:
        raise InvalidRequest("当前人格未开启微信单向通知")
    with closing(connect(settings.db_path)) as conn:
        items = list_notifications(conn, persona_id, limit=MAX_LOG_ENTRIES)
    target = next((x for x in items if x.get("id") == notification_id), None)
    if target is None:
        raise InvalidRequest("未找到对应微信通知记录")
    output_id = target.get("output_id")
    if not output_id:
        return target
    polled = _query_status_once(cfg, str(output_id), http_post=http_post or _default_http_post)
    now = utcnow_iso()
    target = {**target, "delivery_status": polled["delivery_status"], "updated_at": now}
    if polled.get("bridge_error"):
        target["bridge_error"] = polled["bridge_error"]
    if polled["delivery_status"] == "delivered" and not target.get("delivered_at"):
        target["delivered_at"] = now
    with closing(connect(settings.db_path)) as conn, tx(conn):
        _upsert_notification(conn, persona_id, target)
    return target


def retry_notification(
    settings: Settings,
    persona_id: str,
    notification_id: str,
    *,
    http_post: Callable[[str, bytes, dict[str, str], int], tuple[int, str]] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    """Explicit retry that strictly reuses original idempotency_key and original text."""
    with closing(connect(settings.db_path)) as conn:
        items = list_notifications(conn, persona_id, limit=MAX_LOG_ENTRIES)
    target = next((x for x in items if x.get("id") == notification_id), None)
    if target is None:
        raise InvalidRequest("未找到对应微信通知记录")
    if target.get("delivery_status") == "delivered":
        return target
    return send_wechat_notification(
        settings,
        persona_id,
        str(target["text"]),
        conversation_id=target.get("conversation_id"),
        turn_id=target.get("turn_id"),
        idempotency_key=str(target["idempotency_key"]),
        notification_id=str(target["id"]),
        http_post=http_post,
        sleep_fn=sleep_fn,
    )


def _format_local_time(iso: str | None, tz_name: str) -> str:
    if not iso:
        return ""
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(ZoneInfo(tz_name))
        return dt.strftime("%m-%d %H:%M")
    except Exception:
        return str(iso)[:16]


_STATUS_CN = {
    "delivered": "已送达微信",
    "failed": "发送失败",
    "unknown": "送达未知（勿盲目重发）",
}


def build_context_block(settings: Settings, persona_id: str) -> str:
    """Build compact cross-window summary of recent WeChat notifications for this persona."""
    with closing(connect(settings.db_path)) as conn:
        items = list_notifications(conn, persona_id, limit=CONTEXT_RECENT_LIMIT)
    if not items:
        return ""
    lines = ["【近期微信单向通知记录（跨窗口可见）】"]
    for item in items:
        stamp = _format_local_time(item.get("created_at"), settings.owner_timezone)
        st = _STATUS_CN.get(str(item.get("delivery_status") or "unknown"), "送达未知")
        preview = str(item.get("text") or "").replace("\n", " ").strip()
        if len(preview) > 120:
            preview = preview[:119] + "…"
        lines.append(f"- {stamp} [{st}] {preview}")
    return "\n".join(lines)


async def dispatch(run, call) -> str | None:
    name = call["function"]["name"]
    run.segment, reason = run.charge_segment(calls=1)
    if reason:
        run.append_tool_result(call["id"], '{"ok":false}', status="interrupted")
        return reason
    try:
        if not any(t["function"]["name"] == name for t in run.profile.get("_wechat_tools", [])):
            raise InvalidRequest("当前人格未开启微信单向通知")
        args = json.loads(call["function"]["arguments"])
        daily_external_tools._validate_tool_arguments(TOOLS[name]["function"]["parameters"], args)
        record = await asyncio.to_thread(
            send_wechat_notification,
            run.settings,
            run.persona_id,
            args["text"],
            conversation_id=run.conversation_id,
            turn_id=run.turn_id,
        )
        status = record["delivery_status"]
        result: dict[str, Any] = {
            "ok": status == "delivered",
            "notification_id": record["id"],
            "delivery_status": status,
            "sent_at": record["created_at"],
            "delivered_at": record["delivered_at"],
            "text": record["text"],
        }
        if status == "unknown":
            result["note"] = "通知已发出但送达状态未知，请勿盲目重复发送。"
        elif status == "failed":
            result["error"] = record.get("bridge_error") or "微信通知发送失败"
    except InvalidRequest as exc:
        result = {"ok": False, "delivery_status": "failed", "error": exc.message}
    except Exception as exc:
        logger.warning(
            "daily_wechat_notify failed persona=%s turn=%s err=%s",
            run.persona_id,
            run.turn_id,
            type(exc).__name__,
        )
        result = {
            "ok": False,
            "delivery_status": "unknown",
            "error": "微信通知状态未知，请勿盲目重复发送",
        }
    text_out = json.dumps(result, ensure_ascii=False)
    run.append_tool_result(call["id"], text_out, status=None if result.get("ok") else "failed")
    run.detector.result(text_out)
    run.calls_used += 1
    return None
