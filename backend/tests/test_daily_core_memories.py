from __future__ import annotations

import json

import pytest

from app.errors import InvalidRequest
from app.services import daily_core_memories


def _persona(client) -> str:
    response = client.post("/api/daily/personas", json={"label": "T4 测试人格"})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _create(settings, persona_id: str, number: int) -> dict:
    return daily_core_memories.create_core_memory(
        settings, persona_id, f"核心认知 {number}", f"我认为第 {number} 条认知构成了稳定的自我理解。",
        [], f"test-core-key-{number:04d}",
    )


def test_core_memory_is_first_person_versioned_and_starts_resident(client, settings):
    persona_id = _persona(client)
    item = _create(settings, persona_id, 1)

    assert item["residency_state"] == "resident"
    assert item["revision_no"] == 1
    assert item["t3_links"] == []
    revisions = daily_core_memories.list_core_memory_revisions(settings, item["id"])
    assert [row["revision_no"] for row in revisions] == [1]
    context, ids = daily_core_memories.load_resident_context(settings, persona_id)
    assert ids == [item["id"]]
    assert "first_person_core" in context


def test_core_memory_rejects_non_first_person_body(client, settings):
    persona_id = _persona(client)
    with pytest.raises(InvalidRequest, match="第一人称"):
        daily_core_memories.create_core_memory(
            settings, persona_id, "旁观者描述", "这是一个关于稳定自我理解的描述。", [],
            "non-first-person-key",
        )


def test_residency_review_batches_only_new_overflow_candidates(client, settings):
    persona_id = _persona(client)
    initial = [_create(settings, persona_id, number) for number in range(1, 9)]
    assert [item["residency_state"] for item in initial] == [
        "resident", "resident", "resident", "resident", "resident",
        "pending_review", "pending_review", "pending_review",
    ]

    calls: list[list[dict]] = []

    def choose_new_batch(profile, messages):
        data = json.loads(messages[1]["content"])
        calls.append(data["candidates"])
        pending_ids = [row["id"] for row in data["candidates"] if row["current_state"] == "pending_review"]
        retained_ids = [item["id"] for item in initial[3:5]]
        return {"content": json.dumps({"resident_ids": pending_ids + retained_ids}), "tool_calls": []}

    reviewed = daily_core_memories.review_if_due(settings, persona_id, {"model": "chat"}, choose_new_batch)
    assert reviewed["reviewed"] is True
    assert len(calls) == 1
    assert {row["id"] for row in calls[0]} == {item["id"] for item in initial}

    next_batch = [_create(settings, persona_id, number) for number in range(9, 12)]
    assert all(item["residency_state"] == "pending_review" for item in next_batch)
    second = daily_core_memories.review_if_due(settings, persona_id, {"model": "chat"}, choose_new_batch)
    assert second["reviewed"] is True
    seen = {row["id"] for row in calls[1]}
    # The three records displaced by the first decision are not reconsidered.
    assert not ({item["id"] for item in initial[:3]} & seen)
    assert {item["id"] for item in initial[3:]} <= seen
    assert {item["id"] for item in next_batch} <= seen


def test_core_memory_failure_does_not_repeat_until_another_batch_arrives(client, settings):
    persona_id = _persona(client)
    for number in range(1, 9):
        _create(settings, persona_id, number)

    def fail(profile, messages):
        raise TimeoutError("provider timeout")

    first = daily_core_memories.review_if_due(settings, persona_id, {"model": "chat"}, fail)
    second = daily_core_memories.review_if_due(settings, persona_id, {"model": "chat"}, fail)
    assert first["reason"] == "evaluation_failed"
    assert second["reason"] == "batch_not_ready"

    for number in range(9, 12):
        _create(settings, persona_id, number)
    third = daily_core_memories.review_if_due(
        settings, persona_id, {"model": "chat"},
        lambda profile, messages: {"content": json.dumps({
            "resident_ids": [row["id"] for row in json.loads(messages[1]["content"])["candidates"][:5]]
        }), "tool_calls": []},
    )
    assert third["reviewed"] is True


def test_residency_batch_counts_new_arrivals_even_if_pending_items_are_deleted(client, settings):
    persona_id = _persona(client)
    initial = [_create(settings, persona_id, number) for number in range(1, 9)]

    def fail(profile, messages):
        raise TimeoutError("provider timeout")

    failed = daily_core_memories.review_if_due(settings, persona_id, {"model": "chat"}, fail)
    assert failed["reason"] == "evaluation_failed"
    daily_core_memories.delete_core_memory(settings, initial[5]["id"], persona_id)

    _create(settings, persona_id, 9)
    skipped = daily_core_memories.review_if_due(settings, persona_id, {"model": "chat"}, fail)
    assert skipped["reason"] == "batch_not_ready"

    _create(settings, persona_id, 10)
    _create(settings, persona_id, 11)
    reviewed = daily_core_memories.review_if_due(
        settings, persona_id, {"model": "chat"},
        lambda profile, messages: {"content": json.dumps({
            "resident_ids": [row["id"] for row in json.loads(messages[1]["content"])["candidates"][:5]]
        }), "tool_calls": []},
    )
    assert reviewed["reviewed"] is True
