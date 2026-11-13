"""安全核查 API：只读依赖预览与受校验的待恢复版本修复。"""

from __future__ import annotations

import json

from app.db import connect
from app.services import daily_core_memories, daily_memories, daily_self_awareness


def _persona_and_turn(client, monkeypatch):
    from app.services import daily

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
        daily, "_request_model",
        lambda *_args, **_kwargs: {"content": "助手回复", "tool_calls": []},
    )
    response = client.post(
        f"/api/daily/conversations/{conversation['id']}/turns",
        json={"content": "用于安全核查的原文", "idempotency_key": "safety-check-turn-001"},
    )
    assert response.status_code == 200, response.text
    return persona, conversation, response.json()


def test_deletion_impact_reports_source_card_and_media_references_without_mutation(
    client, settings, monkeypatch
):
    persona, conversation, turn = _persona_and_turn(client, monkeypatch)
    user_id = turn["turn"]["user_message_id"]
    assistant_id = turn["turn"]["assistant_message_id"]
    conn = connect(settings.db_path)
    try:
        conn.execute(
            "UPDATE daily_source_messages SET attachments=? WHERE id=?",
            (json.dumps(["media:attachment-1"]), user_id),
        )
    finally:
        conn.close()

    memory = daily_memories.create_memory(
        settings, persona["id"], "安全核查记忆", "正文",
        [{"kind": "user", "id": user_id}, {"kind": "assistant", "id": assistant_id}],
        "safety-check-memory-001",
    )
    card = daily_memories.create_emotion_card(
        settings, persona["id"], "安全核查心语", "卡片正文",
        [{"kind": "user", "id": user_id}], "safety-check-card-0001",
        memory_ids=[memory["id"]],
    )

    conversation_before = client.get(
        f"/api/daily/conversations/{conversation['id']}/deletion-impact"
    )
    memory_before = client.get(f"/api/daily/memories/{memory['id']}/deletion-impact")
    card_before = client.get(f"/api/daily/emotion-cards/{card['id']}/deletion-impact")
    assert conversation_before.status_code == memory_before.status_code == card_before.status_code == 200
    conversation_report = conversation_before.json()
    assert conversation_report["operation"] == "read_only_delete_preflight"
    assert len(conversation_report["plan_digest"]) == 64
    assert memory_before.json()["plan_digest"] == client.get(
        f"/api/daily/memories/{memory['id']}/deletion-impact"
    ).json()["plan_digest"]
    assert conversation_report["memory_ids"] == [memory["id"]]
    assert card["id"] in conversation_report["emotion_card_ids"]
    assert conversation_report["media_references"] == [
        {"source_message_id": user_id, "reference": "media:attachment-1"}
    ]
    assert memory_before.json()["dependencies"]["emotion_cards"][0] == {
        "id": card["id"], "title": "安全核查心语", "status": "active", "other_memory_count": 0,
    }
    assert card_before.json()["dependencies"]["linked_memories"] == [{
        "id": memory["id"], "title": "安全核查记忆", "status": "active",
    }]

    # The preview must neither archive entities nor remove source or attachment rows.
    conn = connect(settings.db_path)
    try:
        assert conn.execute("SELECT status FROM daily_memories WHERE id=?", (memory["id"],)).fetchone()[0] == "active"
        assert conn.execute("SELECT status FROM daily_emotion_cards WHERE id=?", (card["id"],)).fetchone()[0] == "active"
        assert conn.execute("SELECT attachments FROM daily_source_messages WHERE id=?", (user_id,)).fetchone()[0] == '["media:attachment-1"]'
    finally:
        conn.close()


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


def test_confirmed_memory_delete_removes_body_and_card_but_preserves_sources_and_media(
    client, settings, monkeypatch
):
    persona, conversation, turn = _persona_and_turn(client, monkeypatch)
    source_id = turn["turn"]["user_message_id"]
    assistant_id = turn["turn"]["assistant_message_id"]
    conn = connect(settings.db_path)
    try:
        conn.execute(
            "UPDATE daily_source_messages SET attachments=? WHERE id=?",
            (json.dumps(["media:keep-me"]), source_id),
        )
    finally:
        conn.close()

    memory = daily_memories.create_memory(
        settings, persona["id"], "待删除记忆", "需删除的正文",
        [{"kind": "user", "id": source_id}, {"kind": "assistant", "id": assistant_id}],
        "delete-memory-test-0001",
    )
    retained_memory = daily_memories.create_memory(
        settings, persona["id"], "保留的另一条记忆", "仍保留的正文",
        [{"kind": "assistant", "id": assistant_id}], "delete-memory-test-0002",
    )
    card = daily_memories.create_emotion_card(
        settings, persona["id"], "挂靠心语", "需要连带删除的卡片",
        [{"kind": "user", "id": source_id}], "delete-card-test-0001",
        memory_ids=[memory["id"]],
    )
    conn = connect(settings.db_path)
    try:
        memory_relpath = conn.execute(
            "SELECT relative_path FROM daily_memory_revisions WHERE memory_id=? AND state='current'",
            (memory["id"],),
        ).fetchone()[0]
        card_relpath = conn.execute(
            "SELECT relative_path FROM daily_emotion_card_revisions WHERE card_id=? AND state='current'",
            (card["id"],),
        ).fetchone()[0]
    finally:
        conn.close()
    memory_path = settings.db_path.parent / "memories" / memory_relpath
    card_path = settings.db_path.parent / "memories" / card_relpath
    preview = client.get(f"/api/daily/memories/{memory['id']}/deletion-impact")
    assert preview.status_code == 200, preview.text
    response = client.request(
        "DELETE", f"/api/daily/memories/{memory['id']}",
        json={"plan_digest": preview.json()["plan_digest"]},
    )
    assert response.status_code == 200, response.text
    assert response.json()["deleted_emotion_card_ids"] == [card["id"]]
    assert not memory_path.exists()
    assert not card_path.exists()

    conn = connect(settings.db_path)
    try:
        assert conn.execute("SELECT status FROM daily_memories WHERE id=?", (memory["id"],)).fetchone()[0] == "deleted"
        assert conn.execute("SELECT status FROM daily_emotion_cards WHERE id=?", (card["id"],)).fetchone()[0] == "deleted"
        assert conn.execute("SELECT COUNT(*) FROM daily_memory_sources WHERE memory_id=?", (memory["id"],)).fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM daily_emotion_card_sources WHERE card_id=?", (card["id"],)).fetchone()[0] == 1
        assert conn.execute("SELECT attachments FROM daily_source_messages WHERE id=?", (source_id,)).fetchone()[0] == '["media:keep-me"]'
        assert conn.execute("SELECT COUNT(*) FROM daily_messages WHERE id=?", (assistant_id,)).fetchone()[0] == 1
    finally:
        conn.close()
    assert client.get(f"/api/daily/memories/{memory['id']}").status_code == 404
    retained_response = client.get(f"/api/daily/memories/{retained_memory['id']}")
    assert retained_response.status_code == 200, retained_response.text
    assert retained_response.json()["latest_emotion_card"] is None
    assert client.get("/api/daily/memory-store/integrity").json()["issues"] == []


def test_t1_delete_is_blocked_when_it_is_the_only_live_source_of_t4(
    client, settings, monkeypatch,
):
    persona, _conversation, first_turn = _persona_and_turn(client, monkeypatch)
    first_memory = daily_memories.create_memory(
        settings, persona["id"], "第一段 T1", "第一段来源正文",
        [{"kind": "user", "id": first_turn["turn"]["user_message_id"]}],
        "t4-source-memory-0001",
    )
    daily_memories.create_emotion_card(
        settings, persona["id"], "第一张心语", "第一段感受",
        [{"kind": "user", "id": first_turn["turn"]["user_message_id"]}],
        "t4-source-card-0001", memory_ids=[first_memory["id"]],
    )

    second_conversation = client.post(
        "/api/daily/conversations", json={"persona_id": persona["id"]},
    ).json()
    second_turn_response = client.post(
        f"/api/daily/conversations/{second_conversation['id']}/turns",
        json={"content": "第二段原文", "idempotency_key": "t4-source-turn-0002"},
    )
    assert second_turn_response.status_code == 200, second_turn_response.text
    second_turn = second_turn_response.json()
    second_memory = daily_memories.create_memory(
        settings, persona["id"], "第二段 T1", "第二段来源正文",
        [{"kind": "user", "id": second_turn["turn"]["user_message_id"]}],
        "t4-source-memory-0002",
    )
    daily_memories.create_emotion_card(
        settings, persona["id"], "第二张心语", "第二段感受",
        [{"kind": "user", "id": second_turn["turn"]["user_message_id"]}],
        "t4-source-card-0002", memory_ids=[second_memory["id"]],
    )
    t3 = daily_self_awareness.create_self_awareness(
        settings, persona["id"], "我在两段经历中发现了共同点",
        "我发现自己会在不同经历里重复寻找安全感。",
        [first_memory["id"], second_memory["id"]], "t4-source-t3-0001",
    )
    t4 = daily_core_memories.create_core_memory(
        settings, persona["id"], "我逐渐理解自己的需要",
        "我愿意承认自己需要稳定与回应。", [t3["id"]], "t4-source-core-0001",
    )

    # A T4 with multiple live T1 supports does not block deleting just one source.
    second_preview = client.get(
        f"/api/daily/memories/{second_memory['id']}/deletion-impact",
    ).json()
    assert second_preview["dependencies"]["core_memory_guard"]["blocking_references"] == []
    deleted_second = client.request(
        "DELETE", f"/api/daily/memories/{second_memory['id']}",
        json={"plan_digest": second_preview["plan_digest"]},
    )
    assert deleted_second.status_code == 200, deleted_second.text

    first_preview = client.get(
        f"/api/daily/memories/{first_memory['id']}/deletion-impact",
    ).json()
    guard = first_preview["dependencies"]["core_memory_guard"]
    assert guard["available"] is True
    assert [item["id"] for item in guard["blocking_references"]] == [t4["id"]]
    blocked = client.request(
        "DELETE", f"/api/daily/memories/{first_memory['id']}",
        json={"plan_digest": first_preview["plan_digest"]},
    )
    assert blocked.status_code == 409
    assert client.get(f"/api/daily/memories/{first_memory['id']}").status_code == 200


def test_deletion_confirmation_rejects_stale_dependency_snapshot(client, settings, monkeypatch):
    persona, _conversation, turn = _persona_and_turn(client, monkeypatch)
    memory = daily_memories.create_memory(
        settings, persona["id"], "有来源的记忆", "正文",
        [{"kind": "user", "id": turn["turn"]["user_message_id"]}],
        "delete-memory-stale-test",
    )
    preview = client.get(f"/api/daily/memories/{memory['id']}/deletion-impact").json()
    conn = connect(settings.db_path)
    try:
        conn.execute("UPDATE daily_memories SET title=? WHERE id=?", ("变化后的标题", memory["id"]))
    finally:
        conn.close()
    response = client.request(
        "DELETE", f"/api/daily/memories/{memory['id']}",
        json={"plan_digest": preview["plan_digest"]},
    )
    assert response.status_code == 409
    assert client.get(f"/api/daily/memories/{memory['id']}").status_code == 200


def test_confirmed_deletion_resumes_after_interruption(client, settings, monkeypatch):
    persona, _conversation, turn = _persona_and_turn(client, monkeypatch)
    memory = daily_memories.create_memory(
        settings, persona["id"], "中断恢复记忆", "待删除正文",
        [{"kind": "user", "id": turn["turn"]["user_message_id"]}],
        "delete-memory-recovery-test",
    )
    preview = client.get(f"/api/daily/memories/{memory['id']}/deletion-impact").json()
    complete_delete = daily_memories._finish_memory_delete
    monkeypatch.setattr(daily_memories, "_finish_memory_delete", lambda *_args: False)
    response = client.request(
        "DELETE", f"/api/daily/memories/{memory['id']}",
        json={"plan_digest": preview["plan_digest"]},
    )
    assert response.status_code == 503
    assert client.get(f"/api/daily/memories/{memory['id']}").status_code == 404

    monkeypatch.setattr(daily_memories, "_finish_memory_delete", complete_delete)
    recovered = client.post("/api/daily/memory-store/recover")
    assert recovered.status_code == 200, recovered.text
    assert recovered.json()["deletion_recovery"]["completed_memory_ids"] == [memory["id"]]
    assert recovered.json()["integrity"]["issues"] == []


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
