"""Tests for dedicated cognition_processing model role and 4-part background context."""
from __future__ import annotations

import asyncio
import json

from cleanup_fixtures import seed_atomic

from app import model_profiles
from app.clock import utcnow_iso
from app.db import connect
from app.services import (
    daily_chat_context,
    daily_cognition_context,
    daily_cognition_planner,
    daily_cognition_review,
    daily_core_memories,
    daily_emotion_cards,
    daily_model_io,
    daily_reflection_review,
    daily_self_awareness,
)


def _seed_background(client, settings):
    case = seed_atomic(client, settings)
    persona_id = case["p"]
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        conn.execute(
            "UPDATE daily_personas SET ai_persona=?, user_persona=? WHERE id=?",
            ("我是温柔克制的列车观测者星野。", "用户叫阿明，偏好直白温柔的表达。", persona_id),
        )
        doc = {
            "entries": {
                "e1": {
                    "key": "e1",
                    "topic": "搬家筹备",
                    "content": "阿明这周正在收拾行李准备搬到新公寓",
                    "category": "recent",
                    "subcategory": "active",
                    "kind": "project",
                    "status": "ongoing",
                    "sources": ["manual"],
                    "source_ts": 9999999999,
                    "updated_at": 9999999999,
                }
            },
            "current_state": None,
        }
        conn.execute(
            "INSERT OR REPLACE INTO daily_user_profile_document(id,payload,revision,epoch,enabled,updated_at) "
            "VALUES(1,?,1,1,1,?)",
            (json.dumps(doc, ensure_ascii=False), now),
        )
        conn.commit()
    finally:
        conn.close()

    daily_core_memories.create_core_memory(
        settings, persona_id, "守护彼此的节奏", "我珍视和阿明之间安静但稳定的陪伴。", [], "key-t4-seed-00",
    )
    model_profiles.save_profile(
        settings,
        "cognition_processing",
        {"base_url": "http://127.0.0.1:9/v1", "api_key": "sk-cog", "model": "cog-dedicated-model"},
    )
    return case


def test_cognition_processing_role_is_registered_and_exposed(isolated_settings):
    profiles = model_profiles.list_profiles(isolated_settings)
    cog = next((p for p in profiles if p["role"] == "cognition_processing"), None)
    assert cog is not None
    assert cog["title"] == "认知处理模型"
    assert cog["used_in_daily_chat"] is True


def test_build_background_includes_all_four_parts(client, settings):
    case = _seed_background(client, settings)
    bg = daily_cognition_context.build_background(settings, case["p"])
    for needle in ("列车观测者星野", "阿明", "守护彼此的节奏", "搬到新公寓"):
        assert needle in bg


def test_reflection_and_monthly_cognition_use_dedicated_role_and_background(client, settings, monkeypatch):
    case = _seed_background(client, settings)
    persona_id = case["p"]

    # 1) Reflection review
    card = daily_emotion_cards.create_emotion_card(
        settings, persona_id, "一次深夜对谈", "我意识到自己很在意回应的真诚度。",
        [{"kind": "user", "id": case["user"]}], "key-refl-card-01",
        atomic_memory_id=case["atomic"]["id"], card_type="reflection",
    )
    seen_reflection: list[tuple[str, str]] = []

    def fake_refl_req(profile, messages, **kwargs):
        seen_reflection.append((profile["model"], messages[0]["content"]))
        return json.dumps({
            "decisions": [{"card_ids": [card["id"]], "action": "new", "title": "在意真诚回应", "body": "我发现自己非常在意每一次回应是否真诚。"}]
        }, ensure_ascii=False)

    monkeypatch.setattr(daily_reflection_review, "_request", fake_refl_req)
    res = daily_reflection_review.run_review(settings, persona_id, [card["id"]])
    assert res["status"] == "done"
    assert len(seen_reflection) == 1
    assert seen_reflection[0][0] == "cog-dedicated-model"
    for needle in ("列车观测者星野", "阿明", "守护彼此的节奏", "搬到新公寓"):
        assert needle in seen_reflection[0][1]

    # 2) Monthly cognition review (plan + promote body)
    listed = daily_self_awareness.list_self_awareness(settings, persona_id)
    t3 = (listed.get("self_awareness") or listed.get("entries") or listed.get("items"))[0]
    opened = daily_cognition_review.open_batch(settings, persona_id, now="2099-01-01T00:00:00Z")
    assert opened["status"] == "opened"
    seen_cog: list[tuple[str, str]] = []

    def fake_cog_req(profile, messages, **kwargs):
        seen_cog.append((profile["model"], messages[0]["content"]))
        if len(seen_cog) == 1:
            return json.dumps({
                "decisions": [{"t3_id": t3["id"], "action": "promote", "reason": "长期稳定"}]
            }, ensure_ascii=False)
        return json.dumps({"title": "真诚回应是底线", "body": "我始终把真诚回应放在第一位。"}, ensure_ascii=False)

    monkeypatch.setattr(daily_cognition_planner, "_request", fake_cog_req)
    planned = daily_cognition_planner.plan_batch(settings, opened["run_id"], opened["token"])
    assert planned["entries"] == 1
    assert len(seen_cog) == 2
    for model_name, sys_prompt in seen_cog:
        assert model_name == "cog-dedicated-model"
        for needle in ("列车观测者星野", "阿明", "守护彼此的节奏", "搬到新公寓"):
            assert needle in sys_prompt


def test_t4_residency_review_uses_cognition_processing_and_includes_shared_recent(client, settings, monkeypatch):
    case = _seed_background(client, settings)
    persona_id = case["p"]
    # 1 seed + 7 more = 8 total -> 3 pending_review >= default batch size 3
    for idx in range(7):
        daily_core_memories.create_core_memory(
            settings, persona_id, f"核心记忆{idx}", f"我记住了第 {idx} 段重要经历。", [], f"key-t4-core-{idx}",
        )
    seen: list[tuple[str, str]] = []

    def fake_request(profile, messages, **kwargs):
        seen.append((profile["model"], messages[0]["content"]))
        payload = json.loads(messages[1]["content"])
        ids = [c["id"] for c in payload["candidates"][:5]]
        return {"content": json.dumps({"resident_ids": ids}), "tool_calls": [], "usage": {}}

    monkeypatch.setattr(daily_model_io, "_request_model", fake_request)

    conn = connect(settings.db_path)
    try:
        persona = dict(conn.execute("SELECT * FROM daily_personas WHERE id=?", (persona_id,)).fetchone())
        turn = conn.execute("SELECT id, conversation_id FROM daily_turns LIMIT 1").fetchone()
        out = asyncio.run(
            daily_chat_context._persona_cognition(
                settings, persona_id, persona, conn, str(turn["conversation_id"]), str(turn["id"]),
            )
        )
    finally:
        conn.close()

    assert out["reviewed"] is True
    assert len(seen) == 1
    assert seen[0][0] == "cog-dedicated-model"
    for needle in ("列车观测者星野", "阿明", "守护彼此的节奏", "搬到新公寓"):
        assert needle in seen[0][1]


def test_greenhouse_overview_and_manual_triggers(client, settings, monkeypatch):
    case = _seed_background(client, settings)
    persona_id = case["p"]
    t3 = daily_self_awareness.create_self_awareness(
        settings, persona_id, "保持温和边界", "我会在关系中保持温和而清晰的边界。", "key-t3-gh-001",
    )

    # 1) GET /greenhouse returns unified projection
    resp = client.get(f"/api/daily/personas/{persona_id}/greenhouse")
    assert resp.status_code == 200
    body = resp.json()
    assert body["model"]["configured"] is True
    assert body["model"]["model"] == "cog-dedicated-model"
    assert body["t3"]["active_count"] == 1
    assert body["t3"]["items"][0]["id"] == t3["id"]
    assert body["t4"]["resident_count"] == 1
    assert body["t4"]["resident_limit"] == 5

    # 2) POST /cognition-review/run works even when cognition_review_enabled is False
    monkeypatch.setattr(
        daily_cognition_planner,
        "_request",
        lambda profile, messages, **kw: json.dumps(
            {"decisions": [{"t3_id": t3["id"], "action": "keep", "reason": "继续观察"}]},
            ensure_ascii=False,
        ),
    )
    run_resp = client.post(f"/api/daily/personas/{persona_id}/cognition-review/run")
    assert run_resp.status_code == 200
    assert run_resp.json()["rounds"][0]["batches"][0]["status"] == "done"

    # 3) POST /core-memories/review-residency works with force=True
    for idx in range(5):
        daily_core_memories.create_core_memory(
            settings, persona_id, f"花房核心{idx}", f"我记住了花房里的第 {idx} 件事。", [], f"key-gh-t4-{idx}",
        )
    monkeypatch.setattr(
        daily_model_io,
        "_request_model",
        lambda profile, messages, **kw: {
            "content": json.dumps({"resident_ids": [c["id"] for c in json.loads(messages[1]["content"])["candidates"][:5]]}),
            "tool_calls": [],
            "usage": {},
        },
    )
    res_resp = client.post(f"/api/daily/personas/{persona_id}/core-memories/review-residency")
    assert res_resp.status_code == 200
    assert res_resp.json()["reviewed"] is True


def test_cognition_review_live_background_toggle(client, settings):
    case = _seed_background(client, settings)
    persona_id = case["p"]
    # Default off
    g1 = client.get(f"/api/daily/personas/{persona_id}/greenhouse").json()
    assert g1["review"]["enabled"] is False

    # Turn on via background settings API
    upd = client.put("/api/daily/background/settings", json={"cognition_review_enabled": True})
    assert upd.status_code == 200
    assert upd.json()["cognition_review_enabled"] is True

    g2 = client.get(f"/api/daily/personas/{persona_id}/greenhouse").json()
    assert g2["review"]["enabled"] is True
    c2 = client.get(f"/api/daily/personas/{persona_id}/cognition-review").json()
    assert c2["enabled"] is True
