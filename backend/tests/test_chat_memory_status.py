"""Chat display contract: measured request, mode-specific denominator, stale data."""
import pytest

from app.db import connect, tx
from app.services import daily_distillation as dd


def make_conversation(client, mode="retain"):
    persona = client.post("/api/daily/personas", json={"label": "状态显示测试"}).json()
    response = client.post("/api/daily/conversations", json={"persona_id": persona["id"], "distill_mode": mode})
    assert response.status_code == 201
    return response.json()["id"]


def configure(client):
    response = client.put("/api/daily/model-profiles/assistant_primary", json={
        "base_url": "https://model.invalid/v1", "model": "display-test", "api_key": "test-not-a-real-key",
        "max_input_tokens": 120_000, "hard_input_tokens": 300_000,
    })
    assert response.status_code == 200


def event(settings, conversation_id, kind, payload):
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            dd._event(conn, conversation_id, kind, payload)
    finally:
        conn.close()


def test_unconfigured_capacity_does_not_break_status(client):
    conversation_id = make_conversation(client)
    response = client.get(f"/api/daily/conversations/{conversation_id}/distillations/latest")
    assert response.status_code == 200
    capacity = response.json()["context_capacity"]
    assert capacity["configured"] is False
    assert capacity["estimated_tokens"] is None
    assert capacity["display_limit"] is None


@pytest.mark.parametrize("mode,denominator,input_limit", [("retain", 120_000, 104_000), ("idle", 300_000, 300_000), ("manual", 300_000, 300_000)])
def test_capacity_denominator_and_no_credentials(client, settings, mode, denominator, input_limit):
    configure(client)
    conversation_id = make_conversation(client, mode)
    event(settings, conversation_id, "daily.context.tokens", {"request_tokens": 36_000, "work_tokens": 120_000, "mode": mode})
    response = client.get(f"/api/daily/conversations/{conversation_id}/distillations/latest")
    assert response.status_code == 200
    body = response.json()
    capacity = body["context_capacity"]
    assert capacity["estimated_tokens"] == 36_000
    assert capacity["display_limit"] == denominator
    assert capacity["input_limit"] == input_limit
    assert capacity["measured_at"]
    assert capacity["stale_after_distillation"] is False
    assert isinstance(body["idle_scheduler_enabled"], bool)
    assert "test-not-a-real-key" not in response.text
    assert "model.invalid" not in response.text


def test_success_invalidates_old_capacity_until_next_measurement(client, settings):
    configure(client)
    conversation_id = make_conversation(client)
    event(settings, conversation_id, "daily.context.tokens", {"request_tokens": 80_000})
    event(settings, conversation_id, "daily.distillation.succeeded", {"message_count": 12})
    status = dd.latest_status(settings, conversation_id)
    assert status["context_capacity"]["estimated_tokens"] is None
    assert status["context_capacity"]["stale_after_distillation"] is True
    event(settings, conversation_id, "daily.context.tokens", {"request_tokens": 22_000})
    refreshed = dd.latest_status(settings, conversation_id)
    assert refreshed["context_capacity"]["estimated_tokens"] == 22_000
    assert refreshed["context_capacity"]["stale_after_distillation"] is False


def test_expired_organizing_lock_is_not_reported_as_running(client, settings):
    conversation_id = make_conversation(client)
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute("UPDATE daily_conversations SET distill_status='running',distill_expires_at='2000-01-01T00:00:00Z' WHERE id=?", (conversation_id,))
        assert dd.latest_status(settings, conversation_id)["distillation_running"] is False
        with tx(conn):
            conn.execute("UPDATE daily_conversations SET distill_expires_at='2099-01-01T00:00:00Z' WHERE id=?", (conversation_id,))
        assert dd.latest_status(settings, conversation_id)["distillation_running"] is True
    finally:
        conn.close()
