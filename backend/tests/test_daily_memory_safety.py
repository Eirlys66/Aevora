"""安全核查 API：只读依赖预览与受校验的待恢复版本修复。"""

from __future__ import annotations

import json

from app.services import daily_model_io
from app.db import connect, tx
from app.services import daily_core_memories, daily_self_awareness


def _persona_and_turn(client, monkeypatch):
    persona = client.post(
        "/api/daily/personas", json={"label": "安全核查人格", "ai_persona": "准确"}
    ).json()
    conversation = client.post(
        "/api/daily/conversations", json={"persona_id": persona["id"]}
    ).json()
    profile = client.put(
        "/api/daily/model-profiles/assistant_primary",
        json={"base_url": "https://provider.invalid/v1", "model": "test-chat"},
    )
    assert profile.status_code == 200
    monkeypatch.setattr(
        daily_model_io, "_request_model",
        lambda *_args, **_kwargs: {"content": "助手回复", "tool_calls": []},
    )
    response = client.post(
        f"/api/daily/conversations/{conversation['id']}/turns",
        json={"content": "用于安全核查的原文", "idempotency_key": "safety-check-turn-001"},
    )
    assert response.status_code == 200, response.text
    return persona, conversation, response.json()


def test_memory_store_integrity_api_is_clean_and_recovery_is_idempotent(client):
    report = client.get("/api/daily/memory-store/integrity")
    assert report.status_code == 200, report.text
    assert report.json()["issues"] == []

    recovered = client.post("/api/daily/memory-store/recover")
    assert recovered.status_code == 200, recovered.text
    assert recovered.json()["recovered_count"] == 0
    assert recovered.json()["integrity"]["issues"] == []

    repeated = client.post("/api/daily/memory-store/recover")
    assert repeated.status_code == 200, repeated.text
    assert repeated.json()["recovered_revision_ids"] == []


def test_conversation_window_delete_archives_only_and_preserves_all_backend_records(
    client, settings, monkeypatch
):
    _persona, conversation, turn = _persona_and_turn(client, monkeypatch)
    preview = client.get(
        f"/api/daily/conversations/{conversation['id']}/deletion-impact"
    ).json()
    response = client.request(
        "DELETE", f"/api/daily/conversations/{conversation['id']}",
        json={"plan_digest": preview["plan_digest"]},
    )
    assert response.status_code == 200, response.text
    assert response.json()["backend_records_retained"] is True
    conn = connect(settings.db_path)
    try:
        assert conn.execute("SELECT archived_at FROM daily_conversations WHERE id=?", (conversation["id"],)).fetchone()[0]
        assert conn.execute("SELECT COUNT(*) FROM daily_source_messages WHERE conversation_id=?", (conversation["id"],)).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM daily_messages WHERE id=?", (turn["turn"]["assistant_message_id"],)).fetchone()[0] == 1
    finally:
        conn.close()
    assert client.get(f"/api/daily/personas/{_persona['id']}/conversations").json()["conversations"] == []


def test_deletion_preflight_cannot_be_reused_after_new_turn(client, monkeypatch):
    _persona, conversation, _turn = _persona_and_turn(client, monkeypatch)
    endpoint = f"/api/daily/conversations/{conversation['id']}"
    preview = client.get(endpoint + '/deletion-impact').json()
    response = client.post(endpoint + '/turns', json={'content': '预览后又聊了一句', 'idempotency_key': 'after-preview-001'})
    assert response.status_code == 200, response.text
    response = client.request('DELETE', endpoint, json={'plan_digest': preview['plan_digest']})
    assert response.status_code == 409, response.text
    assert client.get(endpoint).json()['archived_at'] is None
    assert len(client.get(endpoint + '/messages').json()['messages']) == 4


def test_conversation_with_pending_reply_cannot_be_archived(client, settings, monkeypatch):
    _persona, conversation, turn = _persona_and_turn(client, monkeypatch)
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute("UPDATE daily_turns SET status='pending' WHERE id=?", (turn['turn']['id'],))
    finally:
        conn.close()
    endpoint = f"/api/daily/conversations/{conversation['id']}"
    preview = client.get(endpoint + '/deletion-impact').json()
    response = client.request('DELETE', endpoint, json={'plan_digest': preview['plan_digest']})
    assert response.status_code == 409, response.text
    assert client.get(endpoint).json()['archived_at'] is None
