"""Regression tests for Worker -> API HTTP delegation of nightly cognition introspection."""
from __future__ import annotations

import io
import json
import urllib.error
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from app.errors import Conflict
from app.main import create_app
from app.services import daily_background_settings, daily_chat_stream, daily_cognition_introspect, daily_nightly


def test_cognition_introspect_turn_endpoint_delegates_to_chat_stream(isolated_settings, monkeypatch):
    captured = {}

    async def fake_submit(settings, conversation_id, content, idempotency_key, **kwargs):
        captured["conversation_id"] = conversation_id
        captured["content"] = content
        captured["idempotency_key"] = idempotency_key
        captured["kwargs"] = kwargs
        return {"turn": {"id": "turn_intro_1", "state": "completed"}}

    monkeypatch.setattr(daily_chat_stream, "submit", fake_submit)
    app = create_app()
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {isolated_settings.api_token}"} if isolated_settings.api_token else {}

    # Unauthenticated call must be rejected when api_token is configured
    if isolated_settings.api_token:
        unauth = client.post(
            "/api/daily/conversations/conv_demo/cognition-introspect-turn",
            json={"prompt_text": "x", "idempotency_key": "k", "wake_meta": {}},
        )
        assert unauth.status_code == 401

    res = client.post(
        "/api/daily/conversations/conv_demo/cognition-introspect-turn",
        headers=headers,
        json={
            "prompt_text": "请回顾以下原话片段",
            "idempotency_key": "cogintro:run_1:0",
            "wake_meta": {"turn_kind": "autonomous_wake", "run_id": "run_1"},
        },
    )
    assert res.status_code == 200
    assert res.json()["turn"]["id"] == "turn_intro_1"
    assert captured["conversation_id"] == "conv_demo"
    assert captured["idempotency_key"] == "cogintro:run_1:0"
    assert captured["kwargs"]["streaming"] is False
    assert captured["kwargs"]["wait"] is True
    assert captured["kwargs"]["skip_distillation_check"] is True
    assert captured["kwargs"]["wake_meta"]["turn_kind"] == "cognition_introspect"
    assert captured["kwargs"]["wake_meta"]["run_id"] == "run_1"


def test_cognition_introspect_turn_endpoint_returns_409_on_conflict(isolated_settings, monkeypatch):
    async def fake_submit(*args, **kwargs):
        raise Conflict("conversation_busy")

    monkeypatch.setattr(daily_chat_stream, "submit", fake_submit)
    app = create_app()
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {isolated_settings.api_token}"} if isolated_settings.api_token else {}

    res = client.post(
        "/api/daily/conversations/conv_demo/cognition-introspect-turn",
        headers=headers,
        json={
            "prompt_text": "请回顾",
            "idempotency_key": "cogintro:run_2:0",
            "wake_meta": {"turn_kind": "cognition_introspect"},
        },
    )
    assert res.status_code == 409


def test_dispatch_turn_via_api_success_and_409_conflict_mapping(isolated_settings, monkeypatch):
    settings = replace(isolated_settings, api_token="tok_secret_test", api_port=8081)
    seen = {}

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({"turn": {"id": "turn_via_api"}}).encode("utf-8")

    def fake_urlopen(req, timeout=None):
        seen["url"] = req.full_url
        seen["auth"] = req.get_header("Authorization")
        seen["body"] = json.loads(req.data.decode("utf-8"))
        seen["timeout"] = timeout
        return FakeResp()

    monkeypatch.setattr(daily_cognition_introspect.urllib.request, "urlopen", fake_urlopen)
    out = daily_cognition_introspect.dispatch_turn_via_api(
        settings,
        "conv_1",
        "内省提示词",
        "cogintro:r1:0",
        {"turn_kind": "cognition_introspect", "run_id": "r1"},
    )
    assert out["turn"]["id"] == "turn_via_api"
    assert seen["url"] == "http://127.0.0.1:8081/api/daily/conversations/conv_1/cognition-introspect-turn"
    assert seen["auth"] == "Bearer tok_secret_test"
    assert seen["body"]["idempotency_key"] == "cogintro:r1:0"

    def raise_409(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 409, "Conflict", {}, io.BytesIO(b'{"detail":"busy"}'))

    monkeypatch.setattr(daily_cognition_introspect.urllib.request, "urlopen", raise_409)
    with pytest.raises(Conflict):
        daily_cognition_introspect.dispatch_turn_via_api(
            settings, "conv_1", "内省提示词", "cogintro:r1:0", {},
        )

    def raise_503(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 503, "Unavailable", {}, io.BytesIO(b"down"))

    monkeypatch.setattr(daily_cognition_introspect.urllib.request, "urlopen", raise_503)
    with pytest.raises(RuntimeError, match="cognition_introspect_api_http_503"):
        daily_cognition_introspect.dispatch_turn_via_api(
            settings, "conv_1", "内省提示词", "cogintro:r1:0", {},
        )


def test_nightly_round_wires_api_dispatcher_for_introspect(isolated_settings, monkeypatch):
    settings = replace(isolated_settings, nightly_consolidation_enabled=True)
    monkeypatch.setattr(
        daily_background_settings,
        "get",
        lambda _s: {"nightly_consolidation_enabled": True, "cognition_introspect_enabled": True},
    )
    monkeypatch.setattr(daily_nightly, "_persona_ids", lambda _s, _pid=None: ["persona_demo"])
    monkeypatch.setattr(daily_nightly, "_recover_unfinished", lambda _s, _pid: {"attempted_runs": []})
    monkeypatch.setattr(daily_nightly, "_decide_new_run", lambda _s, _conn, _pid: {"action": "skip", "status": "skipped"})

    called = {}

    def fake_deferred(s, *, run_introspect_turn=None, **kw):
        called["deferred_fn"] = run_introspect_turn
        return []

    def fake_screen(s, pid, *, trigger_source="nightly", run_introspect_turn=None, **kw):
        called["screen_fn"] = run_introspect_turn
        called["trigger_source"] = trigger_source
        return {"status": "skipped", "reason": "no_new_atoms"}

    monkeypatch.setattr(daily_cognition_introspect, "dispatch_deferred_runs", fake_deferred)
    monkeypatch.setattr(daily_cognition_introspect, "screen_and_introspect_persona", fake_screen)

    res = daily_nightly.run_nightly_round(settings, force=True)
    assert res["cognition_introspect"]["enabled"] is True
    assert called["deferred_fn"] is daily_cognition_introspect.dispatch_turn_via_api
    assert called["screen_fn"] is daily_cognition_introspect.dispatch_turn_via_api
    assert called["trigger_source"] == "nightly"
