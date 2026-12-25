"""Tests for persona-scoped one-way WeChat notification tool (notify_wechat)."""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pytest

from app.db import connect
from app.errors import InvalidRequest
from app.services import daily_conversations, daily_personas, daily_wechat_notify


def _write_config(settings, persona_id: str, *, enabled: bool = True):
    priv = Ed25519PrivateKey.generate()
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    pub = priv.public_key()
    cfg_path = settings.db_path.parent / "wechat_notify.json"
    cfg_path.write_text(
        json.dumps(
            {
                "personas": {
                    persona_id: {
                        "enabled": enabled,
                        "endpoint": "https://bridge.example.test/aqing",
                        "key_id": "test-k1",
                        "private_key_pem": priv_pem,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    return priv, pub, cfg_path


def test_ed25519_signing_protocol_exact_verification(isolated_settings):
    _, pub, _ = _write_config(isolated_settings, "p_aqing")
    cfg = daily_wechat_notify.load_persona_config(isolated_settings, "p_aqing")
    assert cfg is not None

    body = json.dumps({"op": "notify", "idempotency_key": "wxn_1", "text": "想你了，来车厢吧。"}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    h1 = daily_wechat_notify.sign_request(cfg["private_key_pem"], body, timestamp=1766677000)
    h2 = daily_wechat_notify.sign_request(cfg["private_key_pem"], body, timestamp=1766677000)

    # Fresh UUID nonce per request
    assert h1["X-Pip-Nonce"] != h2["X-Pip-Nonce"]
    assert h1["X-Pip-Timestamp"] == "1766677000"

    # Verify Ed25519 signature over exact PIP-AQING-V1\n<ts>\n<nonce>\n<sha256_hex> (no trailing newline)
    body_hash = hashlib.sha256(body).hexdigest()
    expected_msg = f"PIP-AQING-V1\n1766677000\n{h1['X-Pip-Nonce']}\n{body_hash}".encode("utf-8")
    pub.verify(base64.b64decode(h1["X-Pip-Signature"]), expected_msg)


def test_persona_isolation_only_configured_persona_gets_tool(isolated_settings):
    _write_config(isolated_settings, "p_aqing")
    assert [t["function"]["name"] for t in daily_wechat_notify.definitions(isolated_settings, "p_aqing")] == ["notify_wechat"]
    assert daily_wechat_notify.definitions(isolated_settings, "p_other") == []
    with pytest.raises(InvalidRequest):
        daily_wechat_notify.send_wechat_notification(isolated_settings, "p_other", "不该发出去")


def test_send_polls_status_until_delivered_and_persists_timeline_and_cross_window_context(isolated_settings):
    persona = daily_personas.create_persona(isolated_settings, {"label": "阿青"})
    pid = persona["id"]
    conv = daily_conversations.create_conversation(isolated_settings, pid, "车厢一")
    cid = conv["id"]
    _, pub, _ = _write_config(isolated_settings, pid)
    calls = []

    def fake_post(url, body_bytes, headers, timeout):
        # Verify every outbound call has a valid Ed25519 signature & unique nonce
        body_hash = hashlib.sha256(body_bytes).hexdigest()
        msg = f"PIP-AQING-V1\n{headers['X-Pip-Timestamp']}\n{headers['X-Pip-Nonce']}\n{body_hash}".encode("utf-8")
        pub.verify(base64.b64decode(headers["X-Pip-Signature"]), msg)
        payload = json.loads(body_bytes.decode("utf-8"))
        calls.append((url, payload, headers["X-Pip-Nonce"]))
        if payload["op"] == "notify":
            return 200, json.dumps({"output_id": "out_99", "status": "queued"})
        assert payload["op"] == "status" and payload["output_id"] == "out_99"
        return 200, json.dumps({"output_id": "out_99", "status": "delivered"})

    rec = daily_wechat_notify.send_wechat_notification(
        isolated_settings,
        pid,
        "想你了，来车厢吧。",
        conversation_id=cid,
        turn_id=None,
        http_post=fake_post,
        sleep_fn=lambda _: None,
    )
    assert rec["delivery_status"] == "delivered"
    assert rec["output_id"] == "out_99"
    assert rec["delivered_at"] is not None
    assert len(calls) == 2
    assert calls[0][2] != calls[1][2]  # distinct nonces between notify & status

    # Timeline event persisted
    conn = connect(isolated_settings.db_path)
    try:
        ev = conn.execute(
            "SELECT type, payload FROM daily_events WHERE conversation_id=? AND type='daily.wechat.notify'",
            (cid,),
        ).fetchone()
        assert ev is not None and ev["type"] == "daily.wechat.notify"
        ev_data = json.loads(ev["payload"])
        assert ev_data["text"] == "想你了，来车厢吧。"
        assert ev_data["delivery_status"] == "delivered"
    finally:
        conn.close()

    # Cross-window context block visible to brand-new windows
    ctx = daily_wechat_notify.build_context_block(isolated_settings, pid)
    assert "近期微信单向通知记录" in ctx
    assert "已送达微信" in ctx
    assert "想你了，来车厢吧。" in ctx
    assert daily_wechat_notify.build_context_block(isolated_settings, "p_other") == ""


def test_unknown_delivery_does_not_claim_delivered_and_retry_reuses_idempotency_key_and_text(isolated_settings):
    _write_config(isolated_settings, "p_aqing")
    seen_keys = []

    def timeout_post(url, body_bytes, headers, timeout):
        payload = json.loads(body_bytes.decode("utf-8"))
        seen_keys.append((payload.get("idempotency_key"), payload.get("text")))
        raise TimeoutError("bridge timeout")

    rec = daily_wechat_notify.send_wechat_notification(
        isolated_settings,
        "p_aqing",
        "晚点聊",
        http_post=timeout_post,
        sleep_fn=lambda _: None,
    )
    assert rec["delivery_status"] == "unknown"
    assert rec["delivered_at"] is None

    def ok_post(url, body_bytes, headers, timeout):
        payload = json.loads(body_bytes.decode("utf-8"))
        seen_keys.append((payload.get("idempotency_key"), payload.get("text")))
        return 200, json.dumps({"output_id": "out_retry_1", "status": "delivered"})

    retried = daily_wechat_notify.retry_notification(
        isolated_settings,
        "p_aqing",
        rec["id"],
        http_post=ok_post,
        sleep_fn=lambda _: None,
    )
    assert retried["delivery_status"] == "delivered"
    assert len(seen_keys) == 2
    assert seen_keys[0] == seen_keys[1]  # strictly reuses original idempotency_key & original text
