"""Tests for per-persona chat model binding (assistant_primary vs assistant_secondary)."""

from __future__ import annotations

from app import model_profiles
from app.services import daily_model_io


def _configure_role(client, role: str, model: str) -> None:
    resp = client.put(
        f"/api/daily/model-profiles/{role}",
        json={
            "provider": "openai_compatible",
            "base_url": f"https://{role}.invalid/v1",
            "model": model,
            "api_key": "synthetic-key",
        },
    )
    assert resp.status_code == 200, resp.text


def test_per_persona_chat_model_binding_routes_and_isolates(client, settings, monkeypatch):
    _configure_role(client, "assistant_primary", "primary-model-v1")
    _configure_role(client, "assistant_secondary", "secondary-model-v2")

    p_a = client.post("/api/daily/personas", json={"label": "人格A"}).json()
    p_b = client.post("/api/daily/personas", json={"label": "人格B"}).json()

    # Default is assistant_primary
    listed = {p["id"]: p for p in client.get("/api/daily/personas").json()["personas"]}
    assert listed[p_a["id"]]["chat_model_role"] == "assistant_primary"
    assert listed[p_b["id"]]["chat_model_role"] == "assistant_primary"

    # Bind persona B to assistant_secondary
    r_bind = client.put(
        f"/api/daily/personas/{p_b['id']}/chat-model-role",
        json={"chat_model_role": "assistant_secondary"},
    )
    assert r_bind.status_code == 200, r_bind.text
    assert r_bind.json() == {"persona_id": p_b["id"], "chat_model_role": "assistant_secondary"}

    listed2 = {p["id"]: p for p in client.get("/api/daily/personas").json()["personas"]}
    assert listed2[p_a["id"]]["chat_model_role"] == "assistant_primary"
    assert listed2[p_b["id"]]["chat_model_role"] == "assistant_secondary"

    # Invalid role -> 422, missing persona -> 404
    assert client.put(
        f"/api/daily/personas/{p_b['id']}/chat-model-role",
        json={"chat_model_role": "memory_processing"},
    ).status_code == 422
    assert client.put(
        "/api/daily/personas/nonexistent_persona/chat-model-role",
        json={"chat_model_role": "assistant_secondary"},
    ).status_code == 404

    # Verify actual chat turns invoke the bound model for each persona
    called_models: list[tuple[str, str]] = []

    def fake_request(profile, *args, **kwargs):
        called_models.append((profile.get("_role", ""), profile.get("model", "")))
        return {"content": f"reply from {profile.get('model')}", "reasoning": "", "tool_calls": []}

    monkeypatch.setattr(daily_model_io, "_request_model", fake_request)

    c_a = client.post("/api/daily/conversations", json={"persona_id": p_a["id"], "title": "A会话"}).json()
    c_b = client.post("/api/daily/conversations", json={"persona_id": p_b["id"], "title": "B会话"}).json()

    r_a = client.post(
        f"/api/daily/conversations/{c_a['id']}/turns",
        json={"content": "你好A", "idempotency_key": "bind-a-0001"},
    )
    assert r_a.status_code == 200, r_a.text
    r_b = client.post(
        f"/api/daily/conversations/{c_b['id']}/turns",
        json={"content": "你好B", "idempotency_key": "bind-b-0001"},
    )
    assert r_b.status_code == 200, r_b.text

    assert called_models[0] == ("assistant_primary", "primary-model-v1")
    assert called_models[1] == ("assistant_secondary", "secondary-model-v2")


def test_bound_secondary_unconfigured_fails_explicitly_without_silent_fallback(client, settings, monkeypatch):
    _configure_role(client, "assistant_primary", "primary-only-v1")

    p_b = client.post("/api/daily/personas", json={"label": "未配第二模型人格"}).json()
    assert client.put(
        f"/api/daily/personas/{p_b['id']}/chat-model-role",
        json={"chat_model_role": "assistant_secondary"},
    ).status_code == 200

    called = []
    monkeypatch.setattr(daily_model_io, "_request_model", lambda profile, *a, **kw: called.append(profile))

    c_b = client.post("/api/daily/conversations", json={"persona_id": p_b["id"], "title": "未配测试"}).json()
    resp = client.post(
        f"/api/daily/conversations/{c_b['id']}/turns",
        json={"content": "能回吗", "idempotency_key": "bind-unconf-0001"},
    )
    assert resp.status_code in (400, 502)
    assert "第二聊天模型尚未配置" in resp.text or resp.json()["error"]["code"] in ("invalid_request", "model_provider_failed")
    assert called == [], "Must never silently fall back to assistant_primary"


def test_secondary_role_persisted_in_message_event_persona_apis_distill_and_vision(client, settings, monkeypatch):
    import json
    from app.db import connect
    from app.services import daily_assets, daily_distillation, daily_personas

    # Configure distinct max_input_tokens for primary vs secondary
    assert client.put(
        "/api/daily/model-profiles/assistant_primary",
        json={
            "provider": "openai_compatible",
            "base_url": "https://primary.invalid/v1",
            "model": "primary-v1",
            "api_key": "synthetic-key",
            "max_input_tokens": 200000,
        },
    ).status_code == 200
    assert client.put(
        "/api/daily/model-profiles/assistant_secondary",
        json={
            "provider": "openai_compatible",
            "base_url": "https://secondary.invalid/v1",
            "model": "secondary-v2",
            "api_key": "synthetic-key",
            "max_input_tokens": 128000,
        },
    ).status_code == 200

    p_b = client.post("/api/daily/personas", json={"label": "溯光测试", "home_card": "astar"}).json()
    assert p_b["chat_model_role"] == "assistant_primary"
    assert client.put(
        f"/api/daily/personas/{p_b['id']}/chat-model-role",
        json={"chat_model_role": "assistant_secondary"},
    ).status_code == 200

    # P3: create_persona reusing home_card & update_persona both return real chat_model_role
    reused = client.post("/api/daily/personas", json={"label": "重复卡片", "home_card": "astar"}).json()
    assert reused["id"] == p_b["id"]
    assert reused["chat_model_role"] == "assistant_secondary"

    updated = daily_personas.update_persona(
        settings, p_b["id"], {"expected_revision": reused["core_revision"], "label": "溯光改名"},
    )
    assert updated["chat_model_role"] == "assistant_secondary"

    # P2-1: assistant message & daily.turn.completed event record assistant_secondary
    monkeypatch.setattr(
        daily_model_io,
        "_request_model",
        lambda profile, *a, **kw: {"content": "ok-secondary", "reasoning": "", "tool_calls": []},
    )
    conv = client.post("/api/daily/conversations", json={"persona_id": p_b["id"], "title": "审计校验"}).json()
    turn_resp = client.post(
        f"/api/daily/conversations/{conv['id']}/turns",
        json={"content": "核对落库角色", "idempotency_key": "audit-role-0001"},
    )
    assert turn_resp.status_code == 200, turn_resp.text

    conn = connect(settings.db_path)
    try:
        msg_row = conn.execute(
            "SELECT model_role, model_name FROM daily_messages WHERE conversation_id=? AND role='assistant' ORDER BY created_at DESC LIMIT 1",
            (conv["id"],),
        ).fetchone()
        assert msg_row is not None
        assert msg_row["model_role"] == "assistant_secondary"
        assert msg_row["model_name"] == "secondary-v2"

        evt_row = conn.execute(
            "SELECT payload FROM daily_events WHERE conversation_id=? AND type='daily.turn.completed' ORDER BY rowid DESC LIMIT 1",
            (conv["id"],),
        ).fetchone()
        assert evt_row is not None
        assert json.loads(evt_row["payload"])["model_role"] == "assistant_secondary"

        # P2-2: pending_state uses persona's bound secondary max_input_tokens (128000)
        ps = daily_distillation.pending_state(conn, conv["id"], retain_count=40)
        assert ps["work_tokens"] == 128000
    finally:
        conn.close()

    # P3-4: vision extraction follows persona's bound chat_model_role
    seen_vision_roles: list[str] = []
    monkeypatch.setattr(daily_assets, "load_image_data_uri", lambda _s, _a: "data:image/png;base64,AA==")
    desc = daily_assets.extract_image_description(
        settings,
        {"id": "asset-v1", "kind": "image", "persona_id": p_b["id"], "extraction_status": "pending"},
        request_model=lambda profile, _msgs: (seen_vision_roles.append(profile.get("_role", "")) or {"content": "一只橘猫"}),
    )
    assert desc == "一只橘猫"
    assert seen_vision_roles == ["assistant_secondary"]


def test_model_role_updates_on_regenerate_edit_resend_and_approval_resume(client, settings, monkeypatch):
    import json
    from app.db import connect
    from app.services import daily_approval_resume
    from test_daily_stream import frame, stream_response, until
    import httpx

    _configure_role(client, "assistant_primary", "primary-model-v1")
    _configure_role(client, "assistant_secondary", "secondary-model-v2")

    persona = client.post("/api/daily/personas", json={"label": "跨模型切替测试"}).json()
    conv = client.post("/api/daily/conversations", json={"persona_id": persona["id"], "title": "切替会话"}).json()

    def handler(req: httpx.Request):
        body = json.loads(req.content)
        return stream_response([frame({"content": f"ans:{body['model']}"}, "stop"), b"data: [DONE]\n\n"])

    mock_transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: real_async_client(transport=mock_transport))
    monkeypatch.setattr(
        daily_model_io,
        "_request_model",
        lambda profile, *a, **kw: {"content": f"ans:{profile['model']}", "reasoning": "", "tool_calls": []},
    )

    # Initial turn under assistant_primary
    r1 = client.post(
        f"/api/daily/conversations/{conv['id']}/turns",
        json={"content": "第一句", "idempotency_key": "switch-0001"},
    )
    assert r1.status_code == 200, r1.text
    msgs = client.get(f"/api/daily/conversations/{conv['id']}/messages?paged=true").json()["messages"]
    ans_msg = msgs[1]
    assistant_id = ans_msg["id"]

    # Switch persona to assistant_secondary -> regenerate
    assert client.put(
        f"/api/daily/personas/{persona['id']}/chat-model-role",
        json={"chat_model_role": "assistant_secondary"},
    ).status_code == 200
    r_retry = client.post(
        f"/api/daily/conversations/{conv['id']}/turns/action",
        json={
            "content": "第一句",
            "idempotency_key": "switch-retry-0001",
            "turn_id": ans_msg["turn_id"],
            "turn_version": ans_msg["turn_version"],
            "action": "regenerate",
        },
    )
    assert r_retry.status_code == 202, r_retry.text
    st_retry = until(client, conv["id"], r_retry.json()["turn_id"], lambda s: s["state"] in {"completed", "failed", "interrupted"})
    assert st_retry["state"] == "completed", st_retry

    conn = connect(settings.db_path)
    try:
        row = conn.execute("SELECT model_role, model_name, content FROM daily_messages WHERE id=?", (assistant_id,)).fetchone()
        assert row["model_role"] == "assistant_secondary"
        assert row["model_name"] == "secondary-model-v2"
        assert row["content"] == "ans:secondary-model-v2"
    finally:
        conn.close()

    # Switch back to assistant_primary -> edit_resend
    msgs2 = client.get(f"/api/daily/conversations/{conv['id']}/messages?paged=true").json()["messages"]
    user_msg2 = msgs2[0]
    assert client.put(
        f"/api/daily/personas/{persona['id']}/chat-model-role",
        json={"chat_model_role": "assistant_primary"},
    ).status_code == 200
    r_edit = client.post(
        f"/api/daily/conversations/{conv['id']}/turns/action",
        json={
            "content": "修改后的第一句",
            "idempotency_key": "switch-edit-0001",
            "turn_id": user_msg2["turn_id"],
            "turn_version": user_msg2["turn_version"],
            "action": "edit_resend",
        },
    )
    assert r_edit.status_code == 202, r_edit.text
    st_edit = until(client, conv["id"], r_edit.json()["turn_id"], lambda s: s["state"] in {"completed", "failed", "interrupted"})
    assert st_edit["state"] == "completed", st_edit

    conn = connect(settings.db_path)
    try:
        row = conn.execute("SELECT model_role, model_name, content FROM daily_messages WHERE id=?", (assistant_id,)).fetchone()
        assert row["model_role"] == "assistant_primary"
        assert row["model_name"] == "primary-model-v1"
        assert row["content"] == "ans:primary-model-v1"

        # Approval resume updates model_role along with model_name
        daily_approval_resume.save_continued_answer(
            conn, assistant_id, "attempt-resume-1", "resumed-secondary", "secondary-model-v2", "assistant_secondary",
        )
        conn.commit()
        row2 = conn.execute("SELECT model_role, model_name, content FROM daily_messages WHERE id=?", (assistant_id,)).fetchone()
        assert row2["model_role"] == "assistant_secondary"
        assert row2["model_name"] == "secondary-model-v2"
        assert row2["content"] == "resumed-secondary"
    finally:
        conn.close()
