"""Phase 3 审计回归（2026-11-22）：P1-1～P1-5、P2-1～P2-5。

每条用例对应审计的一条结论，命名里带编号，便于对照。所有数据都是合成
的临时库与手写向量，不调真实模型、不碰真实资料。
"""

from __future__ import annotations

from app.services import daily_recall_engine

import asyncio
import dataclasses
import hashlib
import json

import pytest

from app.services import daily_model_io
from app.clock import utcnow_iso
from app.db import connect, tx
from app.ids import new_id
from app.services import daily_domains
from app.services import daily_recall_context as drc
from app.services import daily_recall_engine as engine
from app.services import daily_recall_fts as fts
from app.services import daily_recall_index as index
from app.services import daily_recall_retrieval as dret
from app.services import daily_recall_surface as surface
from app.services import daily_recall_t0 as drt0
from app.services import token_count
from app.services.daily_recall_index import split_passages

EMBED_MODEL = "test-embed"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _persona(client, settings, label: str = "审计回归"):
    persona = client.post("/api/daily/personas", json={
        "label": label, "ai_persona": "客观"}).json()
    domains = daily_domains.list_domains(settings, persona["id"])
    return persona["id"], {d["system_key"]: d["id"] for d in domains}


def _atomic(
    settings, persona_id: str, *, domain_id: str, content: str,
    cues: tuple[str, ...] = (), importance: float = 0.8,
) -> tuple[str, str]:
    atom_id, revision_id = new_id("atomic"), new_id("atomicrev")
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_atomic_memories "
                "(id,persona_id,status,current_revision_id,domain_id,spoken_at,"
                "created_at,updated_at) VALUES (?,?,'active',?,?,?,?,?)",
                (atom_id, persona_id, revision_id, domain_id, now, now, now))
            conn.execute(
                "INSERT INTO daily_atomic_memory_revisions "
                "(id,atomic_memory_id,persona_id,revision_no,state,content,"
                "content_sha256,event_date,event_date_precision,epistemic_status,"
                "cues_json,entities_json,importance,edit_origin,created_at) "
                "VALUES (?,?,?,1,'current',?,?,'2026-11-22','day','reported',"
                "?, '[]',?,'distill',?)",
                (revision_id, atom_id, persona_id, content, _sha(content),
                 json.dumps(list(cues), ensure_ascii=False), importance, now))
    finally:
        conn.close()
    return atom_id, revision_id


def _source_message(settings, persona_id: str, content: str) -> tuple[str, str]:
    """一条用户原话 + 一个只有它的已完成回合（外键要真行）。"""
    conversation_id = new_id("conv")
    turn_id, message_id, attempt_id = new_id("turn"), new_id("msg"), new_id("att")
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_conversations (id,persona_id,title,created_at,updated_at) "
                "VALUES (?,?,'审计',?,?)", (conversation_id, persona_id, now, now))
            conn.execute(
                "INSERT INTO daily_turns (id,conversation_id,idempotency_key,request_digest,"
                "status,seq,user_message_id,created_at,updated_at) "
                "VALUES (?,?,?,?,'completed',1,?,?,?)",
                (turn_id, conversation_id, new_id("k"), new_id("d"), message_id, now, now))
            conn.execute(
                "INSERT INTO daily_source_messages (id,conversation_id,turn_id,content,created_at) "
                "VALUES (?,?,?,?,?)", (message_id, conversation_id, turn_id, content, now))
            conn.execute(
                "INSERT INTO daily_turn_attempts (id,turn_id,attempt_no,status,"
                "context_schema_version,created_at) VALUES (?,?,1,'completed','1',?)",
                (attempt_id, turn_id, now))
    finally:
        conn.close()
    return conversation_id, message_id


def _link_source(
    settings, persona_id: str, atom_id: str, revision_id: str, message_id: str,
    content: str,
) -> None:
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_atomic_memory_sources "
                "(atomic_memory_id,revision_id,persona_id,ordinal,source_user_message_id,"
                "source_content_sha256,created_at) VALUES (?,?,?,0,?,?,?)",
                (atom_id, revision_id, persona_id, message_id, _sha(content), utcnow_iso()))
    finally:
        conn.close()


def _index_with_vector(
    settings, persona_id: str, atom_id: str, revision_id: str, content: str,
    vector: list[float], *, model: str = EMBED_MODEL,
) -> None:
    """段落行 + 当前模型/配方的正文向量（模拟索引任务产物）。"""
    now = utcnow_iso()
    body_sha = _sha(content)
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            for para in split_passages(content):
                passage_id = new_id("psg")
                conn.execute(
                    "INSERT INTO daily_recall_passages "
                    "(id,persona_id,source_kind,atomic_memory_id,entity_id,revision_id,"
                    "paragraph_no,char_start,char_end,parser_version,generation,"
                    "body_sha256,passage_sha256,content,state,created_at) "
                    "VALUES (?,?,'atomic_memory',?,?,?,?,?,?,'p1',1,?,?,?,'active',?)",
                    (passage_id, persona_id, atom_id, atom_id, revision_id,
                     int(para["paragraph_no"]), int(para["char_start"]),
                     int(para["char_end"]), body_sha, _sha(str(para["content"])),
                     str(para["content"]), now))
                conn.execute(
                    "INSERT INTO daily_recall_passage_embeddings "
                    "(passage_id,model,dimensions,vector_json,passage_sha256,"
                    "recipe_version,created_at) VALUES (?,?,?,?,?,?,?)",
                    (passage_id, model, len(vector), json.dumps(vector),
                     _sha(str(para["content"])), index.EMBED_RECIPE_VERSION, now))
    finally:
        conn.close()


def _probe(vector: list[float], model: str = EMBED_MODEL) -> dict:
    return {"vector": vector, "model": model, "reason": "vector"}


# ─────────────────────────────────────────────────────────────
# P1-1 共享查询向量不该把正文向量整条路判死
# ─────────────────────────────────────────────────────────────


def test_p1_1_shared_probe_still_returns_vector_hits(client, settings):
    """审计复现口径：有效向量、同维度、完全相似 → 必须真的产出候选。

    走真实 ``retrieve()`` 入口（不是直接调 ``vector_hits``）：原来的 bug 是
    ``started`` 只在"自行请求向量"的分支里赋值，共享模式走到末尾记诊断时
    NameError，被 retrieve 的兜底吞成 embedding_failed——从外面看就像"向量
    路本来就该空"。
    """
    pid, domains = _persona(client, settings, "审计 P1-1")
    content = "他当时说先别急着定。"
    atom, revision = _atomic(settings, pid, domain_id=domains["work"], content=content)
    _index_with_vector(settings, pid, atom, revision, content, [1.0, 0.0])

    result = dret.retrieve(
        settings, persona_id=pid, query="先别急着定",
         probe=_probe([1.0, 0.0]))

    assert result["vector_mode"] == "vector", "共享查询向量不该降级"
    assert result["vector"], "完全相似的正文向量必须命中"
    assert result["vector"][0]["score"] > 0.9
    assert result["cosine_scale"] == "raw"


def test_p1_1_stale_recipe_vectors_are_not_used(client, settings):
    """P2-2 的查询侧一半：配方不一致的向量不参与打分。

    旧配方向量与新配方不可比，混用等于拿两种尺子量同一批段落。过滤后
    没有可用向量时应如实报 no_vectors（纯关键词路），而不是拿旧向量凑。
    """
    pid, domains = _persona(client, settings, "审计 P2-2 查询侧")
    content = "配方升级前的正文。"
    atom, revision = _atomic(settings, pid, domain_id=domains["work"], content=content)
    _index_with_vector(settings, pid, atom, revision, content, [1.0, 0.0])
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "UPDATE daily_recall_passage_embeddings SET recipe_version='r-old'")
    finally:
        conn.close()

    result = dret.retrieve(
        settings, persona_id=pid, query="配方",
        probe=_probe([1.0, 0.0]))
    assert result["vector"] == []
    assert result["vector_mode"] == "no_vectors"


# ─────────────────────────────────────────────────────────────
# P1-2 / P2-4 原文回捞的入口
# ─────────────────────────────────────────────────────────────


def _engine_env(monkeypatch, *, selected: list[dict], excluded: set[str] | None = None):
    """把引擎除了 T0 之外的依赖全部替换掉，只观察 refs 与上下文。"""
    calls: dict[str, object] = {"refs": None}

    monkeypatch.setattr(dret, "resolve_query_vector",
                        lambda *_a, **_k: _probe([1.0, 0.0]))
    monkeypatch.setattr(dret, "retrieve", lambda *_a, **_k: {
        "sources": [{"source_kind": "atomic_memory", "entity_id": "a_any",
                     "revision_id": "r_any", "title": "t", "body": "正文"}],
        "dropped": [], "keyword": [], "vector": [], "cue": [], "entity": [],
        "vector_mode": "vector", "mode": "keyword_only", "cosine_scale": "raw"})
    monkeypatch.setattr(engine, "get_chat_profile", lambda *_a, **_k: {"model": "fake"})

    async def route(*_a, **_k):
        return True

    monkeypatch.setattr(engine.daily_recall_shared, "_route", route)

    async def fake_rank(*_a, **_k):
        return {"candidates": selected, "selected": selected, "rerank_mode": "reranker",
                "rerank_threshold": 0.65, "fused_count": len(selected),
                "mode": "keyword_only"}

    monkeypatch.setattr(engine.drk, "rank", fake_rank)
    monkeypatch.setattr(engine.drc, "build_injection",
                        lambda *_a, **_k: {"context": "", "injected": [], "dropped": []})
    monkeypatch.setattr(engine.drc, "recent_injected_keys", lambda *_a, **_k: set())
    monkeypatch.setattr(engine.drs, "build_surface", lambda *_a, **_k: {
        "context": "", "surfaced": [], "keys": set(), "dropped": [], "mode": "empty"})
    monkeypatch.setattr(engine.daily_recall_shared, "_record_event", lambda *_a, **_k: None)
    monkeypatch.setattr(engine.drt0, "revalidate", lambda _s, _p, t0: t0)

    def fake_t0(_settings, _pid, refs, **_k):
        calls["refs"] = list(refs)
        return {"context": "", "items": [], "dropped": [], "tokens": 0}

    monkeypatch.setattr(engine.drt0, "fetch_t0_slices", fake_t0)
    return calls


def _cand(atom_id: str, revision: str, score: float) -> dict:
    return {"source": {"source_kind": "atomic_memory", "entity_id": atom_id,
                       "revision_id": revision}, "score": score, "paragraph_no": 1}


def test_p1_2_t0_ignores_candidates_below_threshold(settings, monkeypatch):
    """精排拒绝的记忆不能从 T0 旁路进来。

    审计复现：记忆相关性 0 分、精准召回没注入，但原始对话仍被发给模型。
    """
    calls = _engine_env(monkeypatch, selected=[])
    monkeypatch.setattr(engine.drk, "rank", _rank_with(candidates=[_cand("a_low", "r1", 0.0)],
                                                      selected=[]))
    v3 = dataclasses.replace(settings, )
    asyncio.run(engine.prepare(v3, "p", "c", "t", "他当时原话怎么说？",
                               lambda *_a, **_k: {}))
    # 一个候选都没有时连调用都不该发生（P2-3 之后回捞是独立入口）：
    # None = 没调用，[] = 调用了但没给任何来源，两种都算"没进回捞"。
    assert not calls["refs"], "没过阈值的候选不得进入回捞"


def test_p2_4_directly_injected_memory_keeps_a_t0_entry(settings, monkeypatch):
    """最新直注记忆不在检索结果里，追问原话也要能回捞（审计 P2-4）。"""
    calls = _engine_env(monkeypatch, selected=[])
    v3 = dataclasses.replace(settings, )
    asyncio.run(engine.prepare(
        v3, "p", "c", "t", "最新这条记忆的原话是什么？", lambda *_a, **_k: {},
        exclude_atomic_ids={"a_direct"}))
    assert calls["refs"] == [{"atomic_memory_id": "a_direct", "revision_id": ""}]
    # 只给 id：revision 由 T0 用当前修订补齐并复核，不能凭调用方快照。
    assert calls["refs"][0]["revision_id"] == ""


def test_p1_2_selected_candidates_are_the_only_t0_sources(settings, monkeypatch):
    calls = _engine_env(monkeypatch, selected=[_cand("a_top", "r9", 0.91)])
    v3 = dataclasses.replace(settings, )
    asyncio.run(engine.prepare(v3, "p", "c", "t", "上次原话是怎么说的？",
                               lambda *_a, **_k: {}))
    assert calls["refs"] == [{"atomic_memory_id": "a_top", "revision_id": "r9"}]


def _rank_with(*, candidates: list[dict], selected: list[dict]):
    async def fake_rank(*_a, **_k):
        return {"candidates": candidates, "selected": selected,
                "rerank_mode": "reranker", "rerank_threshold": 0.65,
                "fused_count": len(candidates), "mode": "keyword_only"}
    return fake_rank


# ─────────────────────────────────────────────────────────────
# P1-3 私密域隔离
# ─────────────────────────────────────────────────────────────


def test_p1_3_cue_backfill_never_sends_private_cues(client, settings, monkeypatch):
    """线索回填不能把私密域的 cue 文本送去普通 Embedding 服务。"""
    pid, domains = _persona(client, settings, "审计 P1-3 cue")
    public, _rev = _atomic(settings, pid, domain_id=domains["work"],
                           content="公开记忆", cues=("公开线索",))
    private, _prev = _atomic(settings, pid, domain_id=domains["private"],
                             content="私密记忆", cues=("私密线索",))

    from app import model_profiles
    monkeypatch.setattr(model_profiles, "get_chat_profile",
                        lambda *_a, **_k: {"model": EMBED_MODEL})
    sent: list[str] = []

    def fake_embed(_profile, texts):
        sent.extend(texts)
        return [[0.1, 0.2] for _ in texts]

    monkeypatch.setattr(index, "_request_embeddings", fake_embed)

    fts.backfill_cues(settings)
    assert "私密线索" not in sent, "私密线索不得外发给 embedding"
    assert "公开线索" in sent

    conn = connect(settings.db_path)
    try:
        rows = {str(r[0]) for r in conn.execute(
            "SELECT atomic_memory_id FROM daily_recall_cue_embeddings").fetchall()}
    finally:
        conn.close()
    assert public in rows and private not in rows


def test_p1_3_t0_refuses_private_and_stale_references(client, settings):
    """回捞读取时按当前状态复核：私密域、换版、归档一律不发。"""
    pid, domains = _persona(client, settings, "审计 P1-3 t0")
    content = "他当时说先别急着定。"
    _conv, message_id = _source_message(settings, pid, content)

    stale, stale_rev = _atomic(settings, pid, domain_id=domains["work"], content="旧版记忆")
    _link_source(settings, pid, stale, stale_rev, message_id, content)

    moved, moved_rev = _atomic(settings, pid, domain_id=domains["work"], content="要移进私密的记忆")
    _link_source(settings, pid, moved, moved_rev, message_id, content)
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute("UPDATE daily_atomic_memories SET domain_id=? WHERE id=?",
                         (domains["private"], moved))
    finally:
        conn.close()

    result = drt0.fetch_t0_slices(
        settings, pid,
        [{"atomic_memory_id": stale, "revision_id": "rev_old"},
         {"atomic_memory_id": moved, "revision_id": moved_rev}],
        query="原话")
    assert result["items"] == []
    reasons = {row["atomic_memory_id"]: row["reason"] for row in result["dropped"]}
    assert reasons[stale] == "stale_revision"
    assert reasons[moved] == "private"


def test_p1_3_surface_never_ships_a_memory_moved_to_private(client, settings):
    """浮现装好之后再移进私密域：出站复核必须把它剔除。"""
    pid, domains = _persona(client, settings, "审计 P1-3 浮现")
    content = "窗边的旧对话。"
    atom, revision = _atomic(settings, pid, domain_id=domains["work"], content=content)
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_recall_cue_embeddings "
                "(persona_id,atomic_memory_id,revision_id,cue_no,cue_text_sha256,"
                "model,dimensions,vector_json,recipe_version,created_at) "
                "VALUES (?,?,?,1,?,?,?,?,'r1',?)",
                (pid, atom, revision, _sha("cue"), EMBED_MODEL, 2,
                 json.dumps([1.0, 0.0]), utcnow_iso()))
    finally:
        conn.close()

    built = surface.build_surface(
        settings, pid, query_vector=[1.0, 0.0], embedding_model=EMBED_MODEL)
    assert [item["atomic_memory_id"] for item in built["surfaced"]] == [atom]

    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute("UPDATE daily_atomic_memories SET domain_id=? WHERE id=?",
                         (domains["private"], atom))
    finally:
        conn.close()

    refreshed = surface.revalidate(settings, pid, built)
    assert refreshed["surfaced"] == []
    assert refreshed["context"] == ""
    assert any(row["reason"] == "private" for row in refreshed["dropped"])


# ─────────────────────────────────────────────────────────────
# P1-4 回捞预算要按整块核账
# ─────────────────────────────────────────────────────────────


def test_p1_4_t0_budget_counts_wrapper_and_locators(client, settings):
    pid, domains = _persona(client, settings, "审计 P1-4")
    content = "他当时说先别急着定。"
    _conv, message_id = _source_message(settings, pid, content)
    atom, revision = _atomic(settings, pid, domain_id=domains["work"], content="记忆")
    _link_source(settings, pid, atom, revision, message_id, content)
    refs = [{"atomic_memory_id": atom, "revision_id": revision}]

    full = drt0.fetch_t0_slices(settings, pid, refs, query="原话")
    assert full["items"], "样本本身要能装下"
    whole = token_count.estimate_tokens(full["context"])
    assert full["tokens"] == whole, "tokens 报的必须是整块（含包装与定位）"
    assert whole > sum(int(item["tokens"]) for item in full["items"]), \
        "整块比正文之和大——差额就是包装与定位信息"

    # 预算恰好等于正文之和、但小于整块：必须判 over_budget，不能按正文放行。
    body_only = sum(int(item["tokens"]) for item in full["items"])
    tight = drt0.fetch_t0_slices(settings, pid, refs, query="原话", max_tokens=body_only)
    assert tight["items"] == [] and tight["context"] == ""
    assert any(row["reason"] == "over_budget" for row in tight["dropped"])


# ─────────────────────────────────────────────────────────────
# P1-5 浮现与回捞要进发送快照
# ─────────────────────────────────────────────────────────────


def test_p1_5_surface_and_t0_are_recorded_in_the_snapshot(client, monkeypatch):
    """模型收到浮现，召回记录却回 state="empty" —— 这条要闭合。"""
    from app.services import daily

    persona = client.post("/api/daily/personas", json={
        "label": "审计 P1-5", "ai_persona": "客观"}).json()
    conversation = client.post("/api/daily/conversations", json={
        "persona_id": persona["id"], "title": "快照"}).json()
    client.put("/api/daily/model-profiles/assistant_primary", json={
        "base_url": "https://provider.invalid/v1", "model": "test-model",
        "api_key": "test-secret"})

    monkeypatch.setattr(daily_model_io, "_request_model",
                        lambda *_a, **_k: {"content": "收到。", "tool_calls": []})

    async def fake_prepare(*_a, **_k):
        return {
            "context": "[背景浮现] 浮现块\n\n[原文回捞] 回捞块",
            "reserved": [], "scores": {}, "injected": [], "engine": "v3",
            "surface": {
                "ids": ["a_surface"], "mode": "weak",
                "items": [{"atomic_memory_id": "a_surface", "revision_id": "r1",
                           "surfaced_by": "weak_topic", "score": 0.61, "tokens": 9}],
                "blocks": [{"atomic_memory_id": "a_surface", "revision_id": "r1",
                            "domain_name": "工作", "content": "浮现出来的旧记忆正文。",
                            "importance": 0.8, "surfaced_by": "weak_topic",
                            "relevance_score": 0.61,
                            "keys": [["atomic_memory", "a_surface", "r1", 1]]}],
            },
            "_t0": {"context": "[原文回捞] 回捞块", "tokens": 12,
                    "items": [{"atomic_memory_id": "a_t0", "revision_id": "r2",
                               "message_id": "m1", "role": "user", "ordinal": 0,
                               "created_at": utcnow_iso(),
                               "content": "他当时的原话。", "tokens": 8}],
                    "dropped": []},
            "t0": {"ids": ["a_t0"], "tokens": 12},
        }

    monkeypatch.setattr(daily_recall_engine, "prepare", fake_prepare)

    response = client.post(
        f"/api/daily/conversations/{conversation['id']}/turns",
        json={"content": "上次他原话怎么说？", "idempotency_key": "audit-p15-1"})
    assert response.status_code == 200, response.text
    message_id = response.json()["turn"]["assistant_message_id"]

    recall = client.get(
        f"/api/daily/conversations/{conversation['id']}/messages/{message_id}/recall")
    assert recall.status_code == 200, recall.text
    body = recall.json()
    assert body["state"] == "available", "浮现+回捞都发了，就不能说没召回"
    layers = {item["layer"] for item in body["items"]}
    assert layers == {"surface", "t0"}
    contents = " ".join(item["content"] for item in body["items"])
    assert "浮现出来的旧记忆正文" in contents and "他当时的原话" in contents


# ─────────────────────────────────────────────────────────────
# P2-1 分批回填不能互相覆盖
# ─────────────────────────────────────────────────────────────


def test_p2_1_fts_backfill_is_per_passage(client, settings):
    """同一修订跨两批时，后一批不能把前一批写的删掉。"""
    pid, domains = _persona(client, settings, "审计 P2-1")
    content = "第一段内容。\n\n第二段内容。\n\n第三段内容。"
    atom, revision = _atomic(settings, pid, domain_id=domains["work"], content=content)
    paragraphs = split_passages(content)
    assert len(paragraphs) >= 3, "样本要真的拆出多段"

    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            for para in paragraphs:
                conn.execute(
                    "INSERT INTO daily_recall_passages "
                    "(id,persona_id,source_kind,atomic_memory_id,entity_id,revision_id,"
                    "paragraph_no,char_start,char_end,parser_version,generation,"
                    "body_sha256,passage_sha256,content,state,created_at) "
                    "VALUES (?,?,'atomic_memory',?,?,?,?,?,?,'p1',1,?,?,?,'active',?)",
                    (new_id("psg"), pid, atom, atom, revision, int(para["paragraph_no"]),
                     int(para["char_start"]), int(para["char_end"]), _sha(content),
                     _sha(str(para["content"])), str(para["content"]), now))
    finally:
        conn.close()

    # batch=1 强制一件一批：老实现会在第二批把第一批的行删掉。
    fts.backfill_fts(settings, batch=1)
    conn = connect(settings.db_path)
    try:
        rows = conn.execute(
            "SELECT count(*) FROM daily_recall_fts WHERE revision_id=?", (revision,)
        ).fetchone()[0]
    finally:
        conn.close()
    assert rows == len(paragraphs), "整份修订的每一段都要在索引里"


# ─────────────────────────────────────────────────────────────
# P2-2 配方升级要真的重建向量
# ─────────────────────────────────────────────────────────────


def test_p2_2_recipe_upgrade_overwrites_existing_vector(client, settings, monkeypatch):
    """冲突时 DO NOTHING 会让任务"成功"却留着旧配方向量，永远补不回来。"""
    pid, domains = _persona(client, settings, "审计 P2-2 写入侧")
    content = "配方升级后的正文。"
    atom, revision = _atomic(settings, pid, domain_id=domains["work"], content=content)
    _index_with_vector(settings, pid, atom, revision, content, [0.0, 1.0])
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute("UPDATE daily_recall_passage_embeddings SET recipe_version='r-old'")
    finally:
        conn.close()

    # 模拟"同 passage_id 同 model 再写一次"：直接走索引提交路径里的那段 SQL
    # 等价语句，避免拉起整个任务（任务本身的登记/栅栏由 test_recall_index 覆盖）。
    conn = connect(settings.db_path)
    try:
        passage_id = conn.execute(
            "SELECT passage_id FROM daily_recall_passage_embeddings").fetchone()[0]
        with tx(conn):
            index.store_passage_vector(
                conn, passage_id=passage_id, model=EMBED_MODEL,
                vector=[1.0, 0.0], passage_sha=_sha("x"),
                recipe_version="r-new", created_at=utcnow_iso())
        row = conn.execute(
            "SELECT recipe_version, vector_json FROM daily_recall_passage_embeddings "
            "WHERE passage_id=? AND model=?", (passage_id, EMBED_MODEL)).fetchone()
    finally:
        conn.close()
    assert row["recipe_version"] == "r-new"
    assert json.loads(row["vector_json"]) == [1.0, 0.0]


# ─────────────────────────────────────────────────────────────
# P2-3 FTS 命中后不该再做全量现场扫描
# ─────────────────────────────────────────────────────────────


def test_p2_3_fts_hit_skips_legacy_keyword_scan(client, settings, monkeypatch):
    pid, domains = _persona(client, settings, "审计 P2-3")
    content = "窗边的旧对话说过要早点睡。"
    atom, revision = _atomic(settings, pid, domain_id=domains["work"], content=content)
    _index_with_vector(settings, pid, atom, revision, content, [1.0, 0.0])
    conn = connect(settings.db_path)
    try:
        passage_id = conn.execute(
            "SELECT id FROM daily_recall_passages WHERE entity_id=?", (atom,)).fetchone()[0]
        with tx(conn):
            fts.replace_revision(conn, [{
                "passage_id": passage_id, "persona_id": pid,
                "source_kind": "atomic_memory", "entity_id": atom,
                "revision_id": revision, "paragraph_no": 1, "parser_version": "p1",
                "generation": 1, "tokens": fts.tokenized(content),
            }])
    finally:
        conn.close()

    def boom(*_a, **_k):
        raise AssertionError("FTS 命中后不应再做全量现场词面扫描")

    monkeypatch.setattr(dret, "keyword_hits", boom)
    result = dret.retrieve(
        settings, persona_id=pid, query="早点睡",
        probe=_probe([1.0, 0.0]))
    assert result["keyword"], "关键词路应由 FTS 提名产出"
