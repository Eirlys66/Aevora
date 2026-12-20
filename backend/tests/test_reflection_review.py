"""用户整理：反思心语卡 → 认知条目（reflection 渠道）。"""

from __future__ import annotations

import json

import pytest

from app.db import connect
from app.errors import InvalidRequest
from app.services import daily_emotion_cards
from app.services import daily_reflection_review as reflection
from app.services import daily_self_awareness
from test_cognition_layer import _persona_and_turn


def _memory(client, settings, monkeypatch, key: str) -> tuple[dict, dict, str]:
    from cleanup_fixtures import seed_atomic
    case = seed_atomic(client, settings)
    return {'id':case['p']}, case['atomic'], case['user']


def _card(settings, persona, memory, user_id: str, title: str, key: str,
          *, card_type: str = "reflection") -> dict:
    return daily_emotion_cards.create_emotion_card(
        settings, persona["id"], title, f"{title}的正文",
        [{"kind": "user", "id": user_id}], key,
        atomic_memory_id=memory["id"], card_type=card_type,
    )


def _profile(settings) -> None:
    """只为让 get_chat_profile 不报"未配置"；请求会被替换。"""
    path = settings.db_path.parent / "model_profiles.json"
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    data["cognition_processing"] = {"base_url": "http://127.0.0.1:9/v1", "api_key": "k", "model": "m"}
    data["memory_processing"] = {"base_url": "http://127.0.0.1:9/v1",
                                 "model": "fake-reflection", "api_key": "x",
                                 "max_input_tokens": 30000}
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _fake(monkeypatch, payload) -> list:
    calls: list[list[dict]] = []

    def fake(profile, messages, *, timeout=180):
        calls.append(messages)
        return payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)

    monkeypatch.setattr(reflection, "_request", fake)
    return calls


def _conn_rows(settings, sql: str, args: tuple) -> list[dict]:
    conn = connect(settings.db_path)
    try:
        return [dict(row) for row in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


# ── 待整理池 ──────────────────────────────────────────────────────


def test_pending_lists_only_reflection_cards(client, settings, monkeypatch):
    persona, memory, user_id = _memory(client, settings, monkeypatch, "refl-pool-turn-001")
    thought = _card(settings, persona, memory, user_id, "一段随想", "refl-pool-exp-0001",
                    card_type="expression")
    insight = _card(settings, persona, memory, user_id, "我总在回避冲突", "refl-pool-ref-0001")

    pending = reflection.pending_cards(settings, persona["id"])
    assert [row["id"] for row in pending] == [insight["id"]]
    assert reflection.pending_count(settings, persona["id"]) == 1
    assert thought["id"] not in [row["id"] for row in pending]

    overview = reflection.overview(settings, persona["id"])
    assert overview["pending_count"] == 1
    assert overview["should_remind"] is False


def test_batch_size_and_card_type_are_enforced(client, settings, monkeypatch):
    persona, memory, user_id = _memory(client, settings, monkeypatch, "refl-limit-turn-001")
    cards = [
        _card(settings, persona, memory, user_id, f"反思{index}", f"refl-limit-bulk-{index:04d}")
        for index in range(reflection.MAX_BATCH_CARDS + 1)
    ]
    with pytest.raises(InvalidRequest, match="最多整理"):
        reflection.run_review(settings, persona["id"], [card["id"] for card in cards])

    expression = _card(settings, persona, memory, user_id, "只是随想", "refl-limit-exp-0002",
                       card_type="expression")
    with pytest.raises(InvalidRequest, match="不是反思卡"):
        reflection.run_review(settings, persona["id"], [expression["id"]])


# ── 三种动作 ──────────────────────────────────────────────────────


def test_new_decision_creates_reflection_entry(client, settings, monkeypatch):
    persona, memory, user_id = _memory(client, settings, monkeypatch, "refl-new-turn-001")
    card = _card(settings, persona, memory, user_id, "我总在回避冲突", "refl-new-card-0001")
    _profile(settings)
    _fake(monkeypatch, {"decisions": [{
        "card_ids": [card["id"]], "action": "new",
        "title": "我用沉默换取安全", "body": "每次快要争执时我都先退开，代价是话一直没说出口。",
        "reason": "反复出现，够稳定",
    }]})

    review = reflection.run_review(settings, persona["id"], [card["id"]])

    assert review["status"] == "done"
    item = review["items"][0]
    assert item["action"] == "new"
    assert item["produced_t3_title"] == "我用沉默换取安全"
    produced = item["produced_t3_id"]

    rows = _conn_rows(
        settings,
        "SELECT origin,status FROM daily_self_awareness WHERE id=?", (produced,),
    )
    assert rows[0]["origin"] == "reflection"
    assert rows[0]["status"] == "active"
    sources = _conn_rows(
        settings,
        "SELECT card_id,card_revision_id FROM daily_self_awareness_card_sources "
        "WHERE self_awareness_id=?", (produced,),
    )
    assert [(s["card_id"], s["card_revision_id"]) for s in sources] == [
        (card["id"], card["revision_id"]),
    ]

    # 整理过的卡离开待整理池，进入已整理列表
    assert reflection.pending_count(settings, persona["id"]) == 0
    reviewed = reflection.reviewed_cards(settings, persona["id"])
    assert [row["id"] for row in reviewed] == [card["id"]]
    assert reviewed[0]["action"] == "new"
    assert reviewed[0]["produced_t3_title"] == "我用沉默换取安全"

    # 反思渠道的条目必须有卡片出处：空来源不会被接收
    with pytest.raises(InvalidRequest, match="至少一张反思心语卡"):
        daily_self_awareness.create_reflection_self_awareness(
            settings, persona["id"], "无出处", "正文", [], "refl-new-nosource-0001",
        )


def test_merge_decision_revises_existing_entry(client, settings, monkeypatch):
    persona, memory, user_id = _memory(client, settings, monkeypatch, "refl-merge-turn-001")
    first = _card(settings, persona, memory, user_id, "我总在回避冲突", "refl-merge-card-0001")
    second = _card(settings, persona, memory, user_id, "争执时我先退开", "refl-merge-card-0002")
    _profile(settings)
    calls = _fake(monkeypatch, {"decisions": [{
        "card_ids": [first["id"]], "action": "new",
        "title": "我用沉默换取安全", "body": "每次快要争执时我都先退开。", "reason": "初次形成",
    }]})
    created = reflection.run_review(settings, persona["id"], [first["id"]])
    target_id = created["items"][0]["produced_t3_id"]

    second_calls = _fake(monkeypatch, {"decisions": [{
        "card_ids": [second["id"]], "action": "merge", "target_t3_id": target_id,
        "title": "我用沉默换取安全", "body": "每次快要争执时我都先退开，代价是话没有说出口。",
        "reason": "说的是同一件事",
    }]})
    merged = reflection.run_review(settings, persona["id"], [second["id"]])

    item = merged["items"][0]
    assert item["action"] == "merge"
    assert item["target_t3_id"] == target_id
    assert item["produced_t3_id"] == target_id

    view = daily_self_awareness.read_self_awareness(settings, target_id)
    assert view["revision_no"] == 2
    assert "代价是话没有说出口" in view["markdown"]
    assert {row["id"] for row in reflection.reviewed_cards(settings, persona["id"])} == {
        first["id"], second["id"],
    }
    # 模型输入里要能看到已有认知的标题，供 merge 判断
    assert "我用沉默换取安全" in second_calls[0][1]["content"]


def test_skip_marks_card_but_creates_nothing(client, settings, monkeypatch):
    persona, memory, user_id = _memory(client, settings, monkeypatch, "refl-skip-turn-001")
    card = _card(settings, persona, memory, user_id, "今天有点烦", "refl-skip-card-0001")
    _profile(settings)
    _fake(monkeypatch, {"decisions": [{
        "card_ids": [card["id"]], "action": "skip", "reason": "只是情绪，没有稳定认识",
    }]})

    review = reflection.run_review(settings, persona["id"], [card["id"]])
    assert review["items"][0]["action"] == "skip"
    assert review["items"][0]["produced_t3_id"] is None
    assert reflection.pending_count(settings, persona["id"]) == 0
    assert _conn_rows(settings, "SELECT id FROM daily_self_awareness", ()) == []


def test_cards_missing_from_plan_are_marked_skip(client, settings, monkeypatch):
    persona, memory, user_id = _memory(client, settings, monkeypatch, "refl-omit-turn-001")
    first = _card(settings, persona, memory, user_id, "我总在回避冲突", "refl-omit-card-0001")
    second = _card(settings, persona, memory, user_id, "最近睡得晚", "refl-omit-card-0002")
    _profile(settings)
    _fake(monkeypatch, {"decisions": [{
        "card_ids": [first["id"]], "action": "new",
        "title": "我用沉默换取安全", "body": "先退开，话没说出口。", "reason": "够稳定",
    }]})

    review = reflection.run_review(settings, persona["id"], [first["id"], second["id"]])
    by_card = {item["card_id"]: item for item in review["items"]}
    assert by_card[first["id"]]["action"] == "new"
    assert by_card[second["id"]]["action"] == "skip"
    assert "模型未给出结论" in by_card[second["id"]]["reason"]
    assert review["status"] == "done"


# ── 边界 ──────────────────────────────────────────────────────────


def test_revised_card_returns_to_pending(client, settings, monkeypatch):
    """整理过的卡再改一版，就是新的素材，要重新进待整理。"""
    persona, memory, user_id = _memory(client, settings, monkeypatch, "refl-rev-turn-001")
    card = _card(settings, persona, memory, user_id, "我总在回避冲突", "refl-rev-card-0001")
    _profile(settings)
    _fake(monkeypatch, {"decisions": [{
        "card_ids": [card["id"]], "action": "skip", "reason": "还不够清楚",
    }]})
    reflection.run_review(settings, persona["id"], [card["id"]])
    assert reflection.pending_count(settings, persona["id"]) == 0

    daily_emotion_cards.revise_emotion_card(
        settings, card["id"], persona["id"], "我总在回避冲突", "补充：其实我知道自己在躲",
        [{"kind": "user", "id": user_id}], "refl-rev-card-0002", card["revision_id"],
        atomic_memory_id=memory["id"],
    )
    pending = reflection.pending_cards(settings, persona["id"])
    assert [row["id"] for row in pending] == [card["id"]]
    assert reflection.reviewed_cards(settings, persona["id"]) == []


def test_aborted_review_leaves_card_pending(client, settings, monkeypatch):
    """模型失败整轮作废：卡不留整理痕迹，下次还能进同一批。"""
    persona, memory, user_id = _memory(client, settings, monkeypatch, "refl-abort-turn-001")
    card = _card(settings, persona, memory, user_id, "我总在回避冲突", "refl-abort-card-0001")
    _profile(settings)

    def broken(profile, messages, *, timeout=180):
        raise RuntimeError("provider down")

    monkeypatch.setattr(reflection, "_request", broken)
    with pytest.raises(RuntimeError):
        reflection.run_review(settings, persona["id"], [card["id"]])

    reviews = reflection.list_reviews(settings, persona["id"])
    assert reviews[0]["status"] == "aborted"
    assert reviews[0]["error"] is not None
    assert reflection.pending_count(settings, persona["id"]) == 1
    assert reflection.reviewed_cards(settings, persona["id"]) == []


@pytest.fixture(autouse=True)
def no_retired_schema(client, settings):
    from cleanup_fixtures import without_legacy_tables
    without_legacy_tables(settings)


def test_reflection_files_are_prepared_without_database_write_lock(client,settings,monkeypatch):
    from app.services import daily_memory_store
    persona,memory,user_id=_memory(client,settings,monkeypatch,'reflection-file-lock')
    card=_card(settings,persona,memory,user_id,'认识','reflection-file-card')
    _profile(settings)
    _fake(monkeypatch,{'decisions':[{'card_ids':[card['id']],'action':'new','title':'认识','body':'我想先确认。'}]})
    real=daily_memory_store._atomic_write
    def write(*args,**kwargs):
        conn=connect(settings.db_path)
        try:
            conn.execute('PRAGMA busy_timeout=0')
            conn.execute('BEGIN IMMEDIATE')
        finally:
            conn.rollback();conn.close()
        return real(*args,**kwargs)
    monkeypatch.setattr(daily_memory_store,'_atomic_write',write)
    assert reflection.run_review(settings,persona['id'],[card['id']])['status']=='done'


def test_reflection_merge_rejects_target_changed_during_model_call(client,settings,monkeypatch):
    persona,memory,user_id=_memory(client,settings,monkeypatch,'reflection-target-race')
    card=_card(settings,persona,memory,user_id,'原始认识','reflection-target-card')
    target=daily_self_awareness.create_reflection_self_awareness(settings,persona['id'],'目标','我会先确认。',[card['id']],'reflection-target-t3')
    _profile(settings)
    def model(*args,**kwargs):
        daily_self_awareness.revise_self_awareness(settings,target['id'],persona['id'],'用户新版','我已经更新判断。','reflection-target-edit',target['revision_id'])
        return json.dumps({'decisions':[{'card_ids':[card['id']],'action':'merge','target_t3_id':target['id'],'title':'过期判断','body':'我不应覆盖新版。'}]})
    monkeypatch.setattr(reflection,'_request',model)
    from app.errors import Conflict
    with pytest.raises(Conflict,match='期间已更新'):
        reflection.run_review(settings,persona['id'],[card['id']])
    assert daily_self_awareness.read_self_awareness(settings,target['id'],persona_id=persona['id'])['title']=='用户新版'
    assert reflection.pending_count(settings,persona['id'])==1
