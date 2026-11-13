"""召回底座第六步：主动查询工具（docs/26 §十/§十一.6）。

覆盖：主题摘要四件套（目录 / 当前与历史版正文 / 版本列表 / 直接与沿革
来源分组）、read_memory 历史版参数、T0 追溯链可达（摘要来源 → T1
revision → T0 原文）、persona 隔离。不调用真实模型，也不发真实网络请求。
"""

from __future__ import annotations

import hashlib
import uuid
from pathlib import Path

import pytest

from app.db import connect, tx
from app.errors import NotFound
from app.services import daily as daily_svc
from app.services import daily_memories
from app.services import daily_topic_digests as dtd


# ─────────────────────────────────────────────────────────────
# 夹具助手（与召回测试族同口径）
# ─────────────────────────────────────────────────────────────


def _persona(client, label="主动查询人格"):
    response = client.post("/api/daily/personas", json={"label": label, "ai_persona": "简洁"})
    assert response.status_code == 201, response.text
    return response.json()


def _conversation(client, persona_id: str):
    response = client.post("/api/daily/conversations", json={"persona_id": persona_id})
    assert response.status_code == 201, response.text
    return response.json()


def _configure(client, role: str):
    response = client.put(f"/api/daily/model-profiles/{role}", json={
        "base_url": "https://provider.invalid/v1", "model": f"test-{role}", "api_key": "secret",
    })
    assert response.status_code == 200, response.text


def _seed_one_turn(client, settings, monkeypatch, *, key="seed-turn-0001"):
    def fake(profile, messages, tools=None):
        return {"content": "收到。", "tool_calls": []}

    monkeypatch.setattr(daily_svc, "_request_model", fake)
    for role in ("assistant_primary", "memory_processing"):
        _configure(client, role)
    persona = _persona(client)
    conv = _conversation(client, persona["id"])
    response = client.post(
        f"/api/daily/conversations/{conv['id']}/turns",
        json={"content": "带三针疫苗记录的聊天原文。", "idempotency_key": key},
    )
    assert response.status_code == 200, response.text
    conn = connect(settings.db_path)
    try:
        user_id = conn.execute("SELECT id FROM daily_source_messages LIMIT 1").fetchone()[0]
        asst_id = conn.execute("SELECT id FROM daily_messages LIMIT 1").fetchone()[0]
        turn_id = conn.execute("SELECT id FROM daily_turns LIMIT 1").fetchone()[0]
    finally:
        conn.close()
    return persona["id"], conv["id"], turn_id, user_id, asst_id


T1_BODY = "# 团子健康\n\n三针疫苗已全部接种，兽医说体重达标。\n\n下周约绝育手术。"


def _create_batch_t1(settings, persona_id, user_id, asst_id, *, key="t1-key-00000001"):
    return daily_memories.create_memory(
        settings, persona_id, "团子健康", T1_BODY,
        [{"kind": "user", "id": user_id}, {"kind": "assistant", "id": asst_id}],
        key, memory_kind="batch",
    )


DIGEST_V1 = "# 团子健康档案\n\n三针疫苗已全部接种。\n\n下周约绝育手术。"
DIGEST_V2 = "# 团子健康档案（更新）\n\n疫苗已接种且体重达标。\n\n绝育定在下周三。"


def _write_digest_file(settings, persona_id, topic_id, revision_id, body):
    relative = f"personas/{persona_id}/topic-digests/{topic_id}/revisions/{revision_id}.md"
    target = Path(settings.db_path.parent) / "memories" / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8")
    return relative


def _create_digest_two_revisions(settings, persona_id, *, now="2026-11-01T00:00:00+00:00"):
    """主题 + 摘要头 + v1(superseded) + v2(current)，返回各行 id。"""
    token = uuid.uuid4().hex[:12]
    topic_id, digest_id = f"topic_{token}", f"dgst_{token}"
    rev1, rev2 = f"drev_{token}a", f"drev_{token}b"
    rel1 = _write_digest_file(settings, persona_id, topic_id, rev1, DIGEST_V1)
    rel2 = _write_digest_file(settings, persona_id, topic_id, rev2, DIGEST_V2)
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_topics (id,persona_id,name,normalized_name,status,"
                "origin,current_round_no,round_started_at,round_expires_at,created_at,"
                "updated_at) VALUES (?,?,?,?,?,'model',1,?,?,?,?)",
                (topic_id, persona_id, f"主题{token}", f"主题{token}", "active",
                 now, "2026-11-15T00:00:00+00:00", now, now),
            )
            conn.execute(
                "INSERT INTO daily_topic_digests (id,persona_id,topic_id,"
                "current_revision_id,status,created_at,updated_at) VALUES (?,?,?,?,'ok',?,?)",
                (digest_id, persona_id, topic_id, rev2, now, now),
            )
            for rev_id, rel, no, body, state in (
                (rev1, rel1, 1, DIGEST_V1, "superseded"),
                (rev2, rel2, 2, DIGEST_V2, "current"),
            ):
                conn.execute(
                    "INSERT INTO daily_topic_digest_revisions (id,digest_id,persona_id,"
                    "topic_id,revision_no,title,relative_path,sha256,body_chars,state,"
                    "model_role,prompt_version,created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,'0',?,'topic_digest','',?)",
                    (rev_id, digest_id, persona_id, topic_id, no,
                     "团子健康档案", rel,
                     hashlib.sha256(body.encode("utf-8")).hexdigest(), state, now),
                )
    finally:
        conn.close()
    return {"topic_id": topic_id, "digest_id": digest_id,
            "revision_v1": rev1, "revision_v2": rev2}


def _create_material(settings, persona_id, memory, *, key_suffix: str, now="2026-11-01T00:00:00+00:00"):
    """给一条 T1 revision 建材料池行（judged），返回 material_id。"""
    material_id = f"mat_{uuid.uuid4().hex[:12]}"
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_material_pool (id,persona_id,memory_id,revision_id,"
                "body_sha256,paragraph_count,state,judge_attempts,judge_failures,"
                "unresolved_refs,blocked_refs,registered_at,judged_at,updated_at) "
                "VALUES (?,?,?,?,?,2,'judged',0,0,'[]','[]',?,?,?)",
                (material_id, persona_id, memory["id"], memory["revision_id"],
                 memory["sha256"], now, now, now),
            )
    finally:
        conn.close()
    assert key_suffix  # 仅用于生成不同 id 的语义占位
    return material_id


def _create_judgement(settings, persona_id, material_id, topic_id,
                      *, now="2026-11-01T00:00:00+00:00"):
    judgement_id = f"jm_{uuid.uuid4().hex[:12]}"
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_material_judgements (id,persona_id,material_id,"
                "topic_id,decision_no,is_current,judgement,paragraph_refs,decided_by,"
                "reason,created_at,last_checked_at) "
                "VALUES (?,?,?,?,1,1,'assign','[1,2]','model','',?,?)",
                (judgement_id, persona_id, material_id, topic_id, now, now),
            )
    finally:
        conn.close()
    return judgement_id


def _add_digest_source(settings, persona_id, topic_id, revision_id, material_id,
                       memory_revision_id, judgement_id, *, carried_from=None,
                       now="2026-11-01T00:00:00+00:00"):
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_topic_digest_sources (id,revision_id,persona_id,"
                "topic_id,material_id,material_revision_id,judgement_id,disposition_id,"
                "carried_from_revision_id,cited_paragraphs,created_at) "
                "VALUES (?,?,?,?,?,?,?,NULL,?,'[1,2]',?)",
                (f"src_{uuid.uuid4().hex[:12]}", revision_id, persona_id, topic_id,
                 material_id, memory_revision_id, judgement_id, carried_from, now),
            )
    finally:
        conn.close()


def _call_tool(settings, persona_id, name, args):
    return daily_svc._execute_memory_tool(
        settings, persona_id, "tool-turn", 1, name, args,
        set(), {"used": 0},
    )


# ─────────────────────────────────────────────────────────────
# 目录与版本列表
# ─────────────────────────────────────────────────────────────


def test_list_topic_digests_directory_and_isolation(client, settings, monkeypatch):
    persona_id, _, _, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    _create_batch_t1(settings, persona_id, user_id, asst_id)
    fixture = _create_digest_two_revisions(settings, persona_id)

    listing = _call_tool(settings, persona_id, "list_topic_digests", {})
    assert listing["total"] == 1 and len(listing["items"]) == 1
    item = listing["items"][0]
    assert item["topic_id"] == fixture["topic_id"]
    assert item["revision_id"] == fixture["revision_v2"] and item["revision_no"] == 2
    assert "body" not in item, "目录不返回正文"

    other = _persona(client, "隔离人格")
    assert _call_tool(settings, other["id"], "list_topic_digests", {})["total"] == 0


def test_list_topic_digest_revisions_lists_history(client, settings, monkeypatch):
    persona_id, _, _, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    _create_batch_t1(settings, persona_id, user_id, asst_id)
    fixture = _create_digest_two_revisions(settings, persona_id)

    result = _call_tool(settings, persona_id, "list_topic_digest_revisions",
                        {"topic_id": fixture["topic_id"]})
    by_no = {r["revision_no"]: r for r in result["revisions"]}
    assert by_no[1]["state"] == "superseded" and by_no[1]["id"] == fixture["revision_v1"]
    assert by_no[2]["state"] == "current" and by_no[2]["id"] == fixture["revision_v2"]
    assert all("body" not in r for r in result["revisions"])


# ─────────────────────────────────────────────────────────────
# 正文读取：当前版与历史版
# ─────────────────────────────────────────────────────────────


def test_read_topic_digest_current_and_historical_body(client, settings, monkeypatch):
    persona_id, _, _, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    _create_batch_t1(settings, persona_id, user_id, asst_id)
    fixture = _create_digest_two_revisions(settings, persona_id)

    current = _call_tool(settings, persona_id, "read_topic_digest",
                         {"topic_id": fixture["topic_id"]})
    assert current["revision_id"] == fixture["revision_v2"]
    assert current["body"] == DIGEST_V2 and current["revision_state"] == "current"

    historical = _call_tool(settings, persona_id, "read_topic_digest", {
        "topic_id": fixture["topic_id"], "revision_id": fixture["revision_v1"]})
    assert historical["body"] == DIGEST_V1 and historical["revision_state"] == "superseded"

    with pytest.raises(NotFound):
        _call_tool(settings, persona_id, "read_topic_digest", {
            "topic_id": fixture["topic_id"], "revision_id": "drev_not_here"})


# ─────────────────────────────────────────────────────────────
# 来源分组与 T0 追溯链
# ─────────────────────────────────────────────────────────────


def _build_digest_with_sources(settings, persona_id, user_id, asst_id):
    """T1 ×2、材料 ×2（各挂一条判定）、摘要 v1/v2，v2 上一条直接一条沿革。"""
    memory_a = _create_batch_t1(settings, persona_id, user_id, asst_id, key="t1-key-a0000001")
    memory_b = _create_batch_t1(settings, persona_id, user_id, asst_id, key="t1-key-b0000001")
    fixture = _create_digest_two_revisions(settings, persona_id)
    mat_a = _create_material(settings, persona_id, memory_a, key_suffix="a")
    mat_b = _create_material(settings, persona_id, memory_b, key_suffix="b")
    jm_a = _create_judgement(settings, persona_id, mat_a, fixture["topic_id"])
    jm_b = _create_judgement(settings, persona_id, mat_b, fixture["topic_id"])
    _add_digest_source(settings, persona_id, fixture["topic_id"], fixture["revision_v2"],
                       mat_a, memory_a["revision_id"], jm_a)
    _add_digest_source(settings, persona_id, fixture["topic_id"], fixture["revision_v2"],
                       mat_b, memory_b["revision_id"], jm_b,
                       carried_from=fixture["revision_v1"])
    return {"memory_a": memory_a, "memory_b": memory_b, "fixture": fixture,
            "mat_a": mat_a, "mat_b": mat_b}


def test_read_topic_digest_sources_split_direct_and_carried(client, settings, monkeypatch):
    persona_id, _, _, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    built = _build_digest_with_sources(settings, persona_id, user_id, asst_id)

    result = _call_tool(settings, persona_id, "read_topic_digest_sources", {
        "topic_id": built["fixture"]["topic_id"],
        "revision_id": built["fixture"]["revision_v2"]})
    assert [s["material_id"] for s in result["direct"]] == [built["mat_a"]]
    assert [s["material_id"] for s in result["carried"]] == [built["mat_b"]]
    assert result["direct"][0]["cited_paragraphs"] == [1, 2]
    assert result["direct"][0]["memory_revision_id"] == built["memory_a"]["revision_id"]


def test_digest_chain_reaches_t0(client, settings, monkeypatch):
    """追溯链端到端：摘要来源 → T1 revision 来源索引 → T0 原文。"""
    persona_id, _, _, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    built = _build_digest_with_sources(settings, persona_id, user_id, asst_id)

    sources = _call_tool(settings, persona_id, "read_topic_digest_sources", {
        "topic_id": built["fixture"]["topic_id"],
        "revision_id": built["fixture"]["revision_v2"]})
    direct = sources["direct"][0]

    # 链的下一环：read_memory 读 T1（带来源索引），再 read_memory_sources 读 T0
    memory_view = _call_tool(settings, persona_id, "read_memory",
                             {"memory_id": direct["memory_id"]})
    assert memory_view["source_index"], "T1 必须带来源索引"
    ref = memory_view["source_index"][0]["ref"]

    t0 = daily_memories.read_memory_source_messages(
        settings, direct["memory_id"], persona_id,
        direct["memory_revision_id"], [ref])
    contents = [str(m["content"]) for m in t0["messages"]]
    assert any("三针疫苗" in c for c in contents), "T0 原文必须可达"
    assert t0["messages"][0]["ref"] == ref


def test_read_memory_historical_revision_via_tool(client, settings, monkeypatch):
    """read_memory 新增可选 revision_id：读历史正文；别人的版本读不到。"""
    persona_id, _, _, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    memory = _create_batch_t1(settings, persona_id, user_id, asst_id)
    revised = daily_memories.revise_memory(
        settings, memory["id"], persona_id, "团子健康",
        "# 团子健康\n\n疫苗记录有更新：第三针提前打完了。\n\n绝育照旧。",
        [{"kind": "user", "id": user_id}], "revise-key-0000009", memory["revision_id"],
    )

    historical = _call_tool(settings, persona_id, "read_memory", {
        "memory_id": memory["id"], "revision_id": memory["revision_id"]})
    assert historical["revision_id"] == memory["revision_id"]
    assert historical["revision_state"] == "superseded"
    assert "下周约绝育手术" in historical["body"]
    assert historical["source_index"], "历史版同样带来源索引"

    current = _call_tool(settings, persona_id, "read_memory", {"memory_id": memory["id"]})
    assert current["revision_id"] == revised["revision_id"]
    assert current["revision_state"] == "current"
    assert "第三针提前打完了" in current["body"]
    assert current["latest_emotion_card"] is None

    # 版本不属于这条记忆 → 拒绝
    other = _create_batch_t1(settings, persona_id, user_id, asst_id, key="t1-key-z0000001")
    with pytest.raises(NotFound):
        _call_tool(settings, persona_id, "read_memory", {
            "memory_id": memory["id"], "revision_id": other["revision_id"]})
