"""召回底座第二步：双来源检索（docs/26 §六/§九/§十一.2）。

覆盖：来源边界（只收批次 T1 与 active 主题摘要；event/独立体系不进）、
最新直注排除、哈希/版本核验丢弃、persona 隔离、关键词路不依赖索引表、
向量路模型过滤与当前版本过滤、配置接口换模型即时生效、向量路四种
vector_mode（vector / profile_missing / embedding_failed / no_vectors）。
不调用真实模型，也不发真实网络请求。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from pathlib import Path

from app.db import connect, tx
from app.services import daily as daily_svc
from app.services import daily_memories
from app.services import daily_recall_index as dri
from app.services import daily_recall_retrieval as drr


# ─────────────────────────────────────────────────────────────
# 夹具助手（与 test_recall_index 同口径）
# ─────────────────────────────────────────────────────────────


def _persona(client):
    response = client.post("/api/daily/personas", json={"label": "检索测试人格", "ai_persona": "简洁"})
    assert response.status_code == 201, response.text
    return response.json()


def _conversation(client, persona_id: str):
    response = client.post("/api/daily/conversations", json={"persona_id": persona_id})
    assert response.status_code == 201, response.text
    return response.json()


def _configure(client, role: str, model: str | None = None):
    payload = {
        "base_url": "https://provider.invalid/v1",
        "model": model or f"test-{role}",
        "api_key": "secret",
    }
    response = client.put(f"/api/daily/model-profiles/{role}", json=payload)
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
        json={"content": "检索测试的消息内容，一句话。", "idempotency_key": key},
    )
    assert response.status_code == 200, response.text
    conn = connect(settings.db_path)
    try:
        user_id = conn.execute("SELECT id FROM daily_source_messages LIMIT 1").fetchone()[0]
        asst_id = conn.execute("SELECT id FROM daily_messages LIMIT 1").fetchone()[0]
    finally:
        conn.close()
    return persona["id"], user_id, asst_id


def _turn_for(client, settings, persona_id: str, key: str):
    """给已有人格再发一轮消息，返回 (user_id, asst_id)。"""
    conv = _conversation(client, persona_id)
    response = client.post(
        f"/api/daily/conversations/{conv['id']}/turns",
        json={"content": f"补充轮次内容 {key}。", "idempotency_key": key},
    )
    assert response.status_code == 200, response.text
    conn = connect(settings.db_path)
    try:
        user_id = conn.execute(
            "SELECT id FROM daily_source_messages WHERE conversation_id=? "
            "ORDER BY created_at DESC LIMIT 1", (conv["id"],)).fetchone()[0]
        asst_id = conn.execute(
            "SELECT id FROM daily_messages WHERE conversation_id=? "
            "ORDER BY created_at DESC LIMIT 1", (conv["id"],)).fetchone()[0]
    finally:
        conn.close()
    return user_id, asst_id


T1_BODY = "# 搬家第一批\n\n签约文华苑，定金交了三成。\n\n物业说下月一号可以收房。"
DIGEST_BODY = "# 团子健康档案\n\n三针疫苗已全部接种，兽医说体重达标。\n\n下周约绝育手术。"


def _create_batch_t1(settings, persona_id, user_id, asst_id, *,
                     key="t1-key-00000001", body=T1_BODY):
    return daily_memories.create_memory(
        settings, persona_id, "搬家执行与待办", body,
        [{"kind": "user", "id": user_id}, {"kind": "assistant", "id": asst_id}],
        key, memory_kind="batch",
    )


def _create_event_memory(settings, persona_id, user_id, asst_id, *,
                         key="event-key-0000001"):
    return daily_memories.create_memory(
        settings, persona_id, "一条旧 event", "旧架构事件记忆正文。",
        [{"kind": "user", "id": user_id}, {"kind": "assistant", "id": asst_id}],
        key,
    )


def _create_active_digest(settings, persona_id, *, body=DIGEST_BODY,
                          topic_status="active", digest_status="ok",
                          revision_state="current"):
    """直插主题 + 摘要 + current 版本，并落正文文件。返回 digest_id。"""
    token = uuid.uuid4().hex[:12]
    topic_id, digest_id, rev_id = f"topic_{token}", f"dgst_{token}", f"drev_{token}"
    relative = f"personas/{persona_id}/topic-digests/{topic_id}/revisions/{rev_id}.md"
    root = Path(settings.db_path.parent) / "memories"
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8")
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_topics (id,persona_id,name,normalized_name,status,"
                "origin,current_round_no,round_started_at,round_expires_at,created_at,"
                "updated_at) VALUES (?,?,?,?,?,'model',1,?,?,?,?)",
                (topic_id, persona_id, f"主题{token}", f"主题{token}", topic_status,
                 "2026-11-01T00:00:00+00:00", "2026-11-15T00:00:00+00:00",
                 "2026-11-01T00:00:00+00:00", "2026-11-01T00:00:00+00:00"),
            )
            conn.execute(
                "INSERT INTO daily_topic_digests (id,persona_id,topic_id,"
                "current_revision_id,status,created_at,updated_at) "
                "VALUES (?,?,?,NULL,?,?,?)",
                (digest_id, persona_id, topic_id, digest_status,
                 "2026-11-01T00:00:00+00:00", "2026-11-01T00:00:00+00:00"),
            )
            conn.execute(
                "INSERT INTO daily_topic_digest_revisions (id,digest_id,persona_id,"
                "topic_id,revision_no,title,relative_path,sha256,body_chars,state,"
                "model_role,prompt_version,created_at) "
                "VALUES (?,?,?,?,1,'团子健康档案',?,?,?,?,'topic_digest','',?)",
                (rev_id, digest_id, persona_id, topic_id, relative,
                 hashlib.sha256(body.encode("utf-8")).hexdigest(), len(body),
                 revision_state, "2026-11-01T00:00:00+00:00"),
            )
            conn.execute(
                "UPDATE daily_topic_digests SET current_revision_id=? WHERE id=?",
                (rev_id, digest_id),
            )
    finally:
        conn.close()
    return digest_id


def _snapshot_sources(settings, persona_id, **kwargs):
    conn = connect(settings.db_path)
    try:
        return drr.load_snapshot(conn, settings, persona_id=persona_id, **kwargs)
    finally:
        conn.close()


def _t1_revision_path(settings, memory_id):
    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            "SELECT r.relative_path FROM daily_memories m "
            "JOIN daily_memory_revisions r ON r.id=m.current_revision_id WHERE m.id=?",
            (memory_id,),
        ).fetchone()
        return Path(settings.db_path.parent) / "memories" / str(row["relative_path"])
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────
# 来源边界
# ─────────────────────────────────────────────────────────────


def test_snapshot_only_batch_and_active_digests(client, settings, monkeypatch):
    """event、独立体系、材料结论一律不进快照；只有批次 T1 与当前摘要。"""
    persona_id, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    memory = _create_batch_t1(settings, persona_id, user_id, asst_id)
    _create_event_memory(settings, persona_id, user_id, asst_id)
    digest_id = _create_active_digest(settings, persona_id)
    snapshot = _snapshot_sources(settings, persona_id)
    kinds = {(s["source_kind"], s["entity_id"]) for s in snapshot["sources"]}
    assert (drr.SOURCE_BATCH, memory["id"]) in kinds
    assert (drr.SOURCE_DIGEST, digest_id) in kinds
    assert len(snapshot["sources"]) == 2, "旧 event 不得混入"
    assert snapshot["dropped"] == []
    # 每条来源的正文都验过：body 与 sha256 自洽
    for src in snapshot["sources"]:
        assert hashlib.sha256(src["body"].encode("utf-8")).hexdigest() == src["body_sha256"]


def test_absorbed_t1_still_recallable(client, settings, monkeypatch):
    """被摘要吸收的 T1 不因 disposition 丢召回资格：T1 与摘要并列于快照。"""
    persona_id, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    memory = _create_batch_t1(settings, persona_id, user_id, asst_id)
    _create_active_digest(settings, persona_id)
    snapshot = _snapshot_sources(settings, persona_id)
    kinds = {(s["source_kind"], s["entity_id"]) for s in snapshot["sources"]}
    assert (drr.SOURCE_BATCH, memory["id"]) in kinds, "T1 被吸收后仍在快照"
    assert len(kinds) == 2, "T1 与摘要同时在场，互不排挤"


def test_snapshot_excludes_latest_injected(client, settings, monkeypatch):
    """最新直注 T1 通过 exclude_memory_ids 排除，并记录丢弃原因。"""
    persona_id, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    latest = _create_batch_t1(settings, persona_id, user_id, asst_id, key="t1-key-latest")
    older = _create_batch_t1(
        settings, persona_id, user_id, asst_id, key="t1-key-older",
        body="# 往期批次\n\n更早的批次正文，供检索测试。",
    )
    snapshot = _snapshot_sources(
        settings, persona_id, exclude_memory_ids=(latest["id"],))
    ids = {s["entity_id"] for s in snapshot["sources"]}
    assert older["id"] in ids and latest["id"] not in ids
    assert {"source_kind": drr.SOURCE_BATCH, "entity_id": latest["id"],
            "reason": "excluded_latest_injected"} in snapshot["dropped"]


def test_snapshot_drops_tampered_body(client, settings, monkeypatch):
    """正文被篡改（哈希不符）的来源丢弃，绝不注入旧正文。"""
    persona_id, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    memory = _create_batch_t1(settings, persona_id, user_id, asst_id)
    path = _t1_revision_path(settings, memory["id"])
    path.write_text(path.read_text(encoding="utf-8") + "\n被篡改的一行。", encoding="utf-8")
    snapshot = _snapshot_sources(settings, persona_id)
    assert snapshot["sources"] == []
    assert snapshot["dropped"][0]["reason"] == "unverifiable"


def test_snapshot_drops_non_current_revision(client, settings, monkeypatch):
    """版本指针漂移（revision 非 current 状态）的来源丢弃。"""
    persona_id, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    _create_batch_t1(settings, persona_id, user_id, asst_id)
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute("UPDATE daily_memory_revisions SET state='superseded'")
    finally:
        conn.close()
    snapshot = _snapshot_sources(settings, persona_id)
    assert snapshot["sources"] == []


def test_snapshot_drops_inactive_topic_digest(client, settings, monkeypatch):
    """主题归档（或摘要状态异常）后其摘要不进快照。"""
    persona_id, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    _create_active_digest(settings, persona_id, topic_status="archived")
    _create_active_digest(settings, persona_id, digest_status="needs_recheck")
    snapshot = _snapshot_sources(settings, persona_id)
    assert snapshot["sources"] == []


def test_persona_isolation(client, settings, monkeypatch):
    persona_id, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    other = _persona(client)
    other_user, other_asst = _turn_for(client, settings, other["id"], "turn-other-p")
    _create_batch_t1(settings, other["id"], other_user, other_asst, key="t1-key-other-p")
    mine = _create_batch_t1(settings, persona_id, user_id, asst_id)
    snapshot = _snapshot_sources(settings, persona_id)
    assert {s["entity_id"] for s in snapshot["sources"]} == {mine["id"]}


# ─────────────────────────────────────────────────────────────
# 关键词路
# ─────────────────────────────────────────────────────────────


def test_keyword_hits_rank_units(client, settings, monkeypatch):
    persona_id, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    _create_batch_t1(settings, persona_id, user_id, asst_id)
    _create_active_digest(settings, persona_id)
    snapshot = _snapshot_sources(settings, persona_id)
    hits = drr.keyword_hits("文华苑 定金", snapshot["sources"])
    assert hits, "命中段落不能为空"
    top = hits[0]
    assert "文华苑" in top["content"]
    assert top["source"]["source_kind"] == drr.SOURCE_BATCH
    assert top["score"] > 0
    # 标题与其正文是同一结构单元
    assert any("团子健康档案" in h["content"] or "疫苗" in h["content"]
               for h in drr.keyword_hits("疫苗 接种", snapshot["sources"]))


def test_keyword_works_without_index(client, settings, monkeypatch):
    """索引表完全为空（从未构建/重建中）关键词路照常可用。"""
    persona_id, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    _create_batch_t1(settings, persona_id, user_id, asst_id)
    conn = connect(settings.db_path)
    try:
        count = conn.execute("SELECT COUNT(*) FROM daily_recall_passages").fetchone()[0]
    finally:
        conn.close()
    assert count == 0
    result = drr.retrieve(settings, persona_id=persona_id, query="文华苑 定金")
    assert result["keyword"], "关键词路不得依赖派生索引"
    assert result["mode"] == "keyword_only"


# ─────────────────────────────────────────────────────────────
# 向量路与配置接口
# ─────────────────────────────────────────────────────────────


def _build_index_vectors(monkeypatch):
    """索引侧向量注入：文华苑单元 → [1,0]，其余 → [0,1]。"""
    def fake(profile, texts):
        return [[1.0, 0.0] if "文华苑" in t else [0.0, 1.0] for t in texts]
    monkeypatch.setattr(dri, "_request_embeddings", fake)


def test_vector_hits_with_model_filter(client, settings, monkeypatch):
    """配置接口正常路径：profile 解析 → 查询向量 → 与当前模型向量比对。"""
    persona_id, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    _configure(client, "embedding")
    memory = _create_batch_t1(settings, persona_id, user_id, asst_id)
    _build_index_vectors(monkeypatch)
    summary = dri.run_index_round(settings)
    assert summary["succeeded"] == 1

    monkeypatch.setattr(drr, "_request_embeddings",
                        lambda profile, texts: [[1.0, 0.0] for _ in texts])
    conn = connect(settings.db_path)
    try:
        snapshot = drr.load_snapshot(conn, settings, persona_id=persona_id)
        hits, mode = drr.vector_hits(
            settings, conn, persona_id, snapshot["sources"], "文华苑 定金")
    finally:
        conn.close()
    assert mode == "vector"
    assert hits, "向量路必须产出候选"
    assert "文华苑" in hits[0]["content"], "查询向量应最贴近文华苑单元"
    assert hits[0]["source"]["entity_id"] == memory["id"]
    assert 0.0 < hits[0]["score"] <= 1.0


def test_profile_swap_changes_vector_source(client, settings, monkeypatch):
    """配置接口换模型即时生效：旧模型向量被过滤（no_vectors），不报错。"""
    persona_id, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    _configure(client, "embedding")
    _create_batch_t1(settings, persona_id, user_id, asst_id)
    _build_index_vectors(monkeypatch)
    assert dri.run_index_round(settings)["succeeded"] == 1

    _configure(client, "embedding", model="test-embedding-v2")
    monkeypatch.setattr(drr, "_request_embeddings",
                        lambda profile, texts: [[1.0, 0.0] for _ in texts])
    conn = connect(settings.db_path)
    try:
        snapshot = drr.load_snapshot(conn, settings, persona_id=persona_id)
        hits, mode = drr.vector_hits(
            settings, conn, persona_id, snapshot["sources"], "文华苑 定金")
    finally:
        conn.close()
    assert mode == "no_vectors", "换模型后旧向量必须整体失效，而不是混着比"
    assert hits == []


def test_stale_vectors_filtered_after_revision(client, settings, monkeypatch):
    """换版后未重建索引：旧代次向量被当前版本过滤（revision+哈希双闸）。"""
    persona_id, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    _configure(client, "embedding")
    memory = _create_batch_t1(settings, persona_id, user_id, asst_id)
    _build_index_vectors(monkeypatch)
    assert dri.run_index_round(settings)["succeeded"] == 1
    daily_memories.revise_memory(
        settings, memory["id"], persona_id, "搬家执行与待办",
        "# 搬家第一批\n\n签约文华苑，定金交了三成。有修订。\n\n物业说下月一号可以收房。",
        [{"kind": "user", "id": user_id}, {"kind": "assistant", "id": asst_id}],
        "revise-key-0000001", memory["revision_id"],
    )
    monkeypatch.setattr(drr, "_request_embeddings",
                        lambda profile, texts: [[1.0, 0.0] for _ in texts])
    conn = connect(settings.db_path)
    try:
        snapshot = drr.load_snapshot(conn, settings, persona_id=persona_id)
        hits, mode = drr.vector_hits(
            settings, conn, persona_id, snapshot["sources"], "文华苑 定金")
    finally:
        conn.close()
    assert mode == "no_vectors", "旧版本向量不得冒充当前版本"
    assert hits == []
    # 但关键词路读当前正文，不受影响
    assert drr.keyword_hits("文华苑 有修订", snapshot["sources"])


def test_retrieve_degrades_when_profile_missing(client, settings, monkeypatch):
    persona_id, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    _create_batch_t1(settings, persona_id, user_id, asst_id)
    # settings/client 夹具不清理 model_profiles.json：其他用例配置过的
    # embedding 档案会泄漏过来，这里显式摘掉，保证「档案缺失」可复现。
    profile_path = settings.db_path.parent / "model_profiles.json"
    data = json.loads(profile_path.read_text(encoding="utf-8")) if profile_path.exists() else {}
    data.pop("embedding", None)
    profile_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    result = drr.retrieve(settings, persona_id=persona_id, query="文华苑 定金")
    assert result["vector_mode"] == "profile_missing"
    assert result["mode"] == "keyword_only"
    assert result["keyword"], "降级后关键词路仍可用"


def test_retrieve_degrades_on_embedding_failure(client, settings, monkeypatch):
    """查询向量请求失败按 §九 降级，不抛异常、聊天不中断。"""
    persona_id, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    _configure(client, "embedding")
    _create_batch_t1(settings, persona_id, user_id, asst_id)

    def broken(profile, texts):
        raise ConnectionError("embedding provider down")
    monkeypatch.setattr(drr, "_request_embeddings", broken)
    result = drr.retrieve(settings, persona_id=persona_id, query="文华苑 定金")
    assert result["vector_mode"] == "embedding_failed"
    assert result["mode"] == "keyword_only"
    assert result["keyword"]


def test_retrieve_dual_source_end_to_end(client, settings, monkeypatch):
    """顶层入口：双来源同场，两路候选都带来源定位。"""
    persona_id, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    memory = _create_batch_t1(settings, persona_id, user_id, asst_id)
    digest_id = _create_active_digest(settings, persona_id)
    result = drr.retrieve(settings, persona_id=persona_id, query="文华苑 定金")
    assert len(result["sources"]) == 2
    assert {s["source_kind"] for s in result["sources"]} == {drr.SOURCE_BATCH, drr.SOURCE_DIGEST}
    assert result["keyword"]
    assert all("source" in h and "paragraph_no" in h for h in result["keyword"])
    # 摘要来源的候选必须带 topic_id/digest_id 定位
    digest_sources = {s["digest_id"] for s in result["sources"] if s["source_kind"] == drr.SOURCE_DIGEST}
    assert digest_sources == {digest_id}
