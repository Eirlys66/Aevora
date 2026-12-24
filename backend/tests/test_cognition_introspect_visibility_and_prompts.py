"""Tests for Option A (atomic memory cognition introspect status/filter)
and editable nightly cognition introspection prompts."""

from __future__ import annotations

import hashlib

from app.db import connect, tx
from app.services import daily_cognition_introspect as introspect
from app.services import memory_prompts


def test_introspect_prompts_editable_and_applied(client, settings, monkeypatch):
    monkeypatch.setattr(
        introspect,
        "get_chat_profile",
        lambda _s, _role: {"provider": "openai_compatible", "model": "synthetic", "base_url": "https://example.invalid"},
    )
    listing = client.get("/api/daily/memory-prompts")
    assert listing.status_code == 200
    by_key = {item["key"]: item for item in listing.json()["items"]}
    assert "cognition_introspect_screen" in by_key
    assert "cognition_introspect_wake" in by_key
    assert by_key["cognition_introspect_screen"]["role"] == "cognition_processing"
    assert by_key["cognition_introspect_wake"]["role"] == "assistant_primary"

    # Edit screen prompt and verify _screen_quotes uses it
    scr_old = by_key["cognition_introspect_screen"]
    r1 = client.put(
        "/api/daily/memory-prompts/cognition_introspect_screen",
        json={
            "body": "自定义门卫筛选提示词：仅保留最核心的自我边界片段。",
            "expected_revision": scr_old["revision"],
            "request_id": "introspect-screen-edit-01",
        },
    )
    assert r1.status_code == 200, r1.text

    persona = client.post("/api/daily/personas", json={"label": "内省测试"}).json()
    captured_messages = []

    def fake_model(profile, messages):
        captured_messages.append(messages)
        return {"content": '{"selected_quote_ids": ["Q1"], "reason_brief": "ok"}'}

    slices = [{
        "quote_id": "Q1",
        "domains": ["心境与自我"],
        "started_at": "2026-12-22T10:00:00Z",
        "dialogue": "用户：测试原话\n助手：测试回应",
    }]
    selected, _ = introspect._screen_quotes(
        settings, persona["id"], slices, [], request_model=fake_model
    )
    assert selected == ["Q1"]
    assert "自定义门卫筛选提示词" in captured_messages[0][0]["content"]
    assert "selected_quote_ids" in captured_messages[0][0]["content"]

    # Edit wake prompt and verify _format_introspect_message uses it
    wk_old = by_key["cognition_introspect_wake"]
    r2 = client.put(
        "/api/daily/memory-prompts/cognition_introspect_wake",
        json={
            "body": "自定义唤醒递纸条：安静回看以下原话并决定是否写 T3。",
            "expected_revision": wk_old["revision"],
            "request_id": "introspect-wake-edit-01",
        },
    )
    assert r2.status_code == 200, r2.text
    wake_body = memory_prompts.load(settings, "cognition_introspect_wake").body
    msg = introspect._format_introspect_message(slices, [], intro_body=wake_body)
    assert "自定义唤醒递纸条" in msg
    assert "[片段 1]" in msg
    assert "【当前活跃 T3 自我认知简表】" in msg


def test_atomic_memory_cognition_introspect_status_and_filter(client, settings):
    persona = client.post("/api/daily/personas", json={"label": "阿青测试"}).json()
    pid = persona["id"]
    domains = client.get(f"/api/daily/personas/{pid}/memory-center/domains").json()["domains"]
    mood_domain = next(d for d in domains if d.get("system_key") == "mood")
    now = "2026-12-22T12:00:00Z"

    conn = connect(settings.db_path)
    try:
        with tx(conn):
            for idx, (aid, rev_id, text) in enumerate([
                ("atom_unscreened", "rev_unscreened", "未筛过的原子记忆"),
                ("atom_screened", "rev_screened", "已被夜间内省初筛过的原子记忆"),
                ("atom_linked", "rev_linked", "已沉淀成 T3 认知的原子记忆"),
            ], 1):
                conn.execute(
                    "INSERT INTO daily_atomic_memories "
                    "(id, item_ordinal, persona_id, status, current_revision_id, domain_id, spoken_at, triage_status, created_at, updated_at) "
                    "VALUES (?, ?, ?, 'active', ?, ?, ?, 'pending', ?, ?)",
                    (aid, idx, pid, rev_id, mood_domain["id"], now, now, now),
                )
                conn.execute(
                    "INSERT INTO daily_atomic_memory_revisions "
                    "(id, atomic_memory_id, persona_id, revision_no, state, content, content_sha256, event_date, event_date_precision, epistemic_status, cues_json, entities_json, importance, edit_origin, created_at) "
                    "VALUES (?, ?, ?, 1, 'current', ?, ?, '2026-12-22', 'day', 'confirmed', '[]', '[]', 0.7, 'distill', ?)",
                    (rev_id, aid, pid, text, hashlib.sha256(text.encode("utf-8")).hexdigest(), now),
                )
            # Mark atom_screened and atom_linked as screened
            conn.execute(
                "INSERT INTO daily_cognition_introspect_runs "
                "(id, persona_id, run_date, trigger_source, status, candidate_atom_count, created_at, updated_at) "
                "VALUES ('run_1', ?, '2026-12-22', 'nightly', 'completed', 2, ?, ?)",
                (pid, now, now),
            )
            for aid, rev_id, outcome in [
                ("atom_screened", "rev_screened", "skipped"),
                ("atom_linked", "rev_linked", "selected"),
            ]:
                conn.execute(
                    "INSERT INTO daily_cognition_screened_atoms (persona_id, atomic_memory_id, revision_id, run_id, outcome, screened_at) "
                    "VALUES (?, ?, ?, 'run_1', ?, ?)",
                    (pid, aid, rev_id, outcome, now),
                )
    finally:
        conn.close()

    # Create a real active T3 cognition via API and link atom_linked to it
    t3_resp = client.post(
        f"/api/daily/personas/{pid}/self-awareness",
        json={"title": "先想清楚再开口", "body": "先想清楚再开口，开口就自己扛。", "idempotency_key": "t3-vis-test-0001"},
    )
    assert t3_resp.status_code == 201, t3_resp.text
    t3_item = t3_resp.json()
    t3_id = t3_item["id"]
    t3_rev = t3_item.get("current_revision_id") or t3_item["revision_id"]

    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_self_awareness_atomic_sources (revision_id, self_awareness_id, persona_id, atomic_memory_id, created_at) "
                "VALUES (?, ?, ?, 'atom_linked', ?)",
                (t3_rev, t3_id, pid, now),
            )
    finally:
        conn.close()

    # Unfiltered list returns all 3 with accurate cognition_introspect_status
    r_all = client.get(f"/api/daily/personas/{pid}/memory-center/atomic")
    assert r_all.status_code == 200
    by_id = {it["id"]: it for it in r_all.json()["items"]}
    assert by_id["atom_unscreened"]["cognition_introspect_status"] == "unscreened"
    assert by_id["atom_screened"]["cognition_introspect_status"] == "screened"
    assert by_id["atom_screened"]["cognition_screened_at"] == now
    assert by_id["atom_linked"]["cognition_introspect_status"] == "linked_t3"
    assert by_id["atom_linked"]["cognition_t3_ids"] == [t3_id]
    assert by_id["atom_linked"]["cognition_t3_titles"] == ["先想清楚再开口"]

    # Detail endpoint also exposes linked T3 titles
    r_det = client.get(f"/api/daily/personas/{pid}/memory-center/atomic/atom_linked")
    assert r_det.status_code == 200
    assert r_det.json()["cognition_introspect_status"] == "linked_t3"
    assert r_det.json()["cognition_t3_titles"] == ["先想清楚再开口"]

    # Filters work accurately
    r_un = client.get(f"/api/daily/personas/{pid}/memory-center/atomic", params={"cognition_status": "unscreened"})
    assert [it["id"] for it in r_un.json()["items"]] == ["atom_unscreened"]

    r_sc = client.get(f"/api/daily/personas/{pid}/memory-center/atomic", params={"cognition_status": "screened"})
    assert set(it["id"] for it in r_sc.json()["items"]) == {"atom_screened", "atom_linked"}

    r_t3 = client.get(f"/api/daily/personas/{pid}/memory-center/atomic", params={"cognition_status": "linked_t3"})
    assert [it["id"] for it in r_t3.json()["items"]] == ["atom_linked"]
