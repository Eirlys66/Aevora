"""Explicit memory lookup: mixed directory, real ranking, and old API boundaries.

All providers are synthetic. No running-instance data or credentials are used.
"""
import json
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from app.services import daily_tool_dispatch
from app.clock import utcnow_iso
from app.db import connect, tx
from app.errors import InvalidRequest
from app.services import daily_atomic_memories as atoms, daily_domains
from app.services import daily_emotion_cards, daily_memory_lookup as lookup
from app.services import daily_recall_shared as daily_recall, daily_recall_context, daily_recall_engine
from app.services import daily_recall_rank as ranking, daily_recall_retrieval as retrieval
from app.services import daily_private_letters
from test_daily_atomic_distillation import _setup_conv_with_turns
from test_daily_builtin_tools import _model, _result, _send
from test_daily_toolset_batch2 import _call


@pytest.fixture()
def memories(client, settings):
    text = "我在首尔调试 Aevora。"
    pid, cid = _setup_conv_with_turns(client, settings, [(text, "一起完成联调。")])
    domains = daily_domains.list_domains(settings, pid)
    work = next(d["id"] for d in domains if d["system_key"] == "work")
    private = next(d["id"] for d in domains if d["system_key"] == "private")
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_distillations "
                "(id,conversation_id,persona_id,status,retain_count,first_turn_seq,last_turn_seq,"
                "message_count,char_count,digest,scope_json,output_kind,created_at,updated_at) "
                "VALUES ('lookup_batch',?,?,'succeeded',0,1,1,2,40,'lookup-digest','{\"messages\":[]}','atomic',?,?)",
                (cid, pid, now, now))
            items = atoms.insert_batch_atomic_memories_tx(
                conn, settings, batch_id="lookup_batch", persona_id=pid, conversation_id=cid,
                items=[{"content": content, "domain_id": domain, "event_date": None,
                        "event_date_precision": "unknown", "epistemic_status": "reported",
                        "cues": [], "entities": [], "importance": .8, "sources": []}
                       for content, domain in [(text, work), ("私密正文不能搜索到 Aevora。", private), ("首尔 Aevora 的独立事实。", work), ("Aevora 的进展。\n\n另一个 Aevora 细节。", work)]])
    finally:
        conn.close()
    return dict(pid=pid, cid=cid, atom=items[0], private=items[1], other=items[2],
                recent=items[3], private_domain=private)


def _api_reranker(monkeypatch, score=.9, *, hook=None):
    requests = []

    def profile(_settings, role):
        assert role == "reranker"
        return {"base_url": "https://provider.invalid/v1", "model": "synthetic-reranker",
                "protocol": "api", "threshold": .4}

    def rerank(_profile, query, documents):
        requests.append((query, documents))
        if hook:
            hook()
        return {i: score for i in range(len(documents))}

    monkeypatch.setattr(ranking, "get_chat_profile", profile)
    monkeypatch.setattr(ranking.rerank_api, "rerank_documents", rerank)
    return requests


def _no_chat(*args, **kwargs):
    pytest.fail("专用精排不应再调用聊天模型")


def test_atomic_directory_pages_without_providers(client, settings, memories, monkeypatch):
    monkeypatch.setattr(retrieval, "retrieve", _no_chat)
    got = []
    for offset in range(3):
        result = lookup.lookup(settings, memories["pid"], {"offset": offset, "limit": 1}, _no_chat)
        assert result["mode"] == "browse"
        assert len(result["memories"]) == 1
        assert result["has_more"] == (offset < 2)
        assert result["next_offset"] == (offset + 1 if offset < 2 else None)
        got.extend(result["memories"])
    assert {r["id"] for r in got} == {memories[k]["id"] for k in ("atom", "other", "recent")}
    assert {r["kind"] for r in got} == {"atomic_memory"}
    assert all(len(r["summary"]) <= lookup.SUMMARY_CHARS for r in got)


def test_directory_is_persona_scoped_and_excludes_archived_and_private(client, settings, memories):
    other = client.post("/api/daily/personas", json={"label": "别人格"}).json()["id"]
    daily_private_letters.create_letter(settings, memories["pid"], body="Aevora 暗房正文",
                                        idempotency_key="lookup-private-letter")
    conn = connect(settings.db_path)
    try:
        conn.execute("UPDATE daily_atomic_memories SET status='archived' WHERE id=?", (memories["other"]["id"],))
    finally:
        conn.close()
    result = lookup.lookup(settings, memories["pid"], {}, _no_chat)
    assert {r["id"] for r in result["memories"]} == {memories[k]["id"] for k in ("atom", "recent")}
    assert lookup.lookup(settings, other, {}, _no_chat)["memories"] == []


def test_automatic_snapshot_contains_only_public_current_atoms(client, settings, memories):
    conn = connect(settings.db_path)
    try:
        automatic = retrieval.load_snapshot(conn, settings, persona_id=memories['pid'])
    finally:
        conn.close()
    assert {r['entity_id'] for r in automatic['sources']} == {memories[k]['id'] for k in ('atom','other','recent')}


def test_card_attachment_does_not_change_atomic_directory_kind(client, settings, memories):
    daily_emotion_cards.create_emotion_card(
        settings, memories['pid'], '心语卡', '合成感受',
        [{'kind':'user','id':'umsg_1'}], 'lookup-atomic-card',
        atomic_memory_id=memories['other']['id'])
    result = lookup.lookup(settings, memories['pid'], {}, _no_chat)
    assert {row['kind'] for row in result['memories']} == {'atomic_memory'}


def test_empty_persona_search_does_not_call_providers(client, settings, monkeypatch):
    pid = client.post("/api/daily/personas", json={"label": "空记忆"}).json()["id"]
    monkeypatch.setattr(retrieval, "resolve_query_vector", _no_chat)
    result = lookup.lookup(replace(settings, ), pid, {"query": "往事"}, _no_chat)
    assert result["memories"] == [] and result["has_more"] is False


@pytest.mark.parametrize("args", [{"limit": True}, {"limit": 11}, {"offset": -1},
                                 {"query": ""}, {"query": " "}, {"query": 1}, {"query": "问" * 501}])
def test_lookup_validates_old_and_new_arguments(client, settings, memories, args):
    with pytest.raises(InvalidRequest):
        lookup.lookup(settings, memories["pid"], args, _no_chat)


def test_search_uses_real_ranking_and_returns_unique_memory_pages(client, settings, memories, monkeypatch):
    calls = _api_reranker(monkeypatch)
    s = settings
    result = lookup.lookup(s, memories["pid"], {"query": "Aevora", "limit": 1}, _no_chat)
    second = lookup.lookup(s, memories["pid"], {"query": "Aevora", "offset": 1, "limit": 10}, _no_chat)
    entries = result["memories"] + second["memories"]
    assert result["has_more"] and result["next_offset"] == 1
    assert len(entries) == 3
    assert {r["id"] for r in entries} == {memories[k]["id"] for k in ("atom", "other", "recent")}
    assert result["rerank_mode"] == "rerank_api" and calls
    assert "私密正文" not in json.dumps(calls, ensure_ascii=False)
    assert result["candidate_limit"] == ranking.MAX_RERANK_CANDIDATES


def test_v3_search_shares_one_query_embedding_with_cue_lookup(client, settings, memories, monkeypatch):
    _api_reranker(monkeypatch)
    embedded, cue_probes = [], []
    monkeypatch.setattr(retrieval, "get_chat_profile", lambda *_: {"model": "synthetic-embedding"})
    monkeypatch.setattr(retrieval, "_request_embeddings",
                        lambda profile, texts: embedded.append(texts) or [[1., 0.]])
    original = retrieval.cue_hits

    def cues(conn, pid, sources, vector, model, **kwargs):
        cue_probes.append((vector, model))
        return original(conn, pid, sources, vector, model, **kwargs)

    monkeypatch.setattr(retrieval, "cue_hits", cues)
    lookup.lookup(replace(settings, ), memories["pid"], {"query": "Aevora"}, _no_chat)
    assert embedded == [["Aevora"]]
    assert cue_probes == [([1., 0.], "synthetic-embedding")]


def test_fts_hits_follow_current_atomic_sources(client, settings, memories, monkeypatch):
    _api_reranker(monkeypatch)
    def indexed_atoms(conn, pid, sources, query, **kwargs):
        return retrieval.keyword_hits(query, [s for s in sources if s['entity_id'] == memories['recent']['id']])
    monkeypatch.setattr(retrieval, 'fts_hits', indexed_atoms)
    result = lookup.lookup(replace(settings, ), memories['pid'],
                           {'query':'Aevora'}, _no_chat)
    assert {row['id'] for row in result['memories']} == {memories['recent']['id']}


def test_search_can_find_semantic_match_without_keyword_hit(client, settings, memories, monkeypatch):
    _api_reranker(monkeypatch)
    monkeypatch.setattr(retrieval, "get_chat_profile", lambda *_: {"model": "synthetic-embedding"})
    monkeypatch.setattr(retrieval, "_request_embeddings", lambda *_: [[1., 0.]])
    # A real current passage/vector row; query has no lexical overlap with its body.
    conn = connect(settings.db_path)
    atom = memories["atom"]
    try:
        body = conn.execute("SELECT content,content_sha256 FROM daily_atomic_memory_revisions WHERE id=?",
                            (atom["revision_id"],)).fetchone()
        conn.execute(
            "INSERT INTO daily_recall_passages "
            "(id,persona_id,source_kind,entity_id,atomic_memory_id,revision_id,paragraph_no,"
            "char_start,char_end,content,passage_sha256,body_sha256,parser_version,generation,state,created_at) "
            "VALUES ('lookup-passage',?,'atomic_memory',?,?,?,1,0,?,?,?,?,'p1',1,'active',?)",
            (memories["pid"], atom["id"], atom["id"], atom["revision_id"], len(body["content"]),
             body["content"], body["content_sha256"], body["content_sha256"], utcnow_iso()))
        conn.execute(
            "INSERT INTO daily_recall_passage_embeddings "
            "(passage_id,model,dimensions,vector_json,passage_sha256,created_at,recipe_version) "
            "VALUES ('lookup-passage','synthetic-embedding',2,'[1,0]',?,?,'r1')",
            (body["content_sha256"], utcnow_iso()))
    finally:
        conn.close()
    result = lookup.lookup(settings, memories["pid"], {"query": "服务器上的那件事"}, _no_chat)
    assert memories["atom"]["id"] in {r["id"] for r in result["memories"]}
    assert result["vector_mode"] == "vector"


def test_low_rerank_scores_and_empty_results_are_not_errors(client, settings, memories, monkeypatch):
    _api_reranker(monkeypatch, score=.1)
    result = lookup.lookup(settings, memories["pid"], {"query": "Aevora"}, _no_chat)
    assert result["memories"] == [] and result["has_more"] is False
    assert result["next_offset"] is None


def test_failed_dedicated_rerank_degrades_without_chat_scoring(client, settings, memories, monkeypatch):
    _api_reranker(monkeypatch)

    def unavailable(*args):
        raise TimeoutError("synthetic")

    monkeypatch.setattr(ranking.rerank_api, "rerank_documents", unavailable)
    result = lookup.lookup(settings, memories["pid"], {"query": "Aevora"}, _no_chat)
    assert result["rerank_mode"] == "rerank_api_failed"
    assert result["mode"].endswith("degraded")


@pytest.mark.parametrize("change", ["archive", "delete", "private", "revise"])
def test_results_recheck_current_status_domain_and_revision(client, settings, memories, monkeypatch, change):
    atom = memories["atom"]

    def edit():
        if change == "revise":
            atoms.revise_atomic_memory(settings, memories["pid"], atom["id"], content="修改后的全新事实",
                                       expected_revision_id=atom["revision_id"])
        else:
            conn = connect(settings.db_path)
            try:
                if change in {"archive", "delete"}:
                    conn.execute("UPDATE daily_atomic_memories SET status=? WHERE id=?",
                                 ("archived" if change == "archive" else "deleted", atom["id"]))
                else:
                    conn.execute("UPDATE daily_atomic_memories SET domain_id=? WHERE id=?",
                                 (memories["private_domain"], atom["id"]))
            finally:
                conn.close()

    _api_reranker(monkeypatch, hook=edit)
    result = lookup.lookup(settings, memories["pid"], {"query": "Aevora"}, _no_chat)
    assert atom["id"] not in {r["id"] for r in result["memories"]}


def test_search_never_reserves_or_grants_original_source_reads(client, settings, memories, monkeypatch):
    _api_reranker(monkeypatch)
    monkeypatch.setattr(daily_recall_engine, "prepare", _no_chat)
    monkeypatch.setattr(daily_recall_context, "reserve_units", _no_chat)
    conn = connect(settings.db_path)
    try:
        conn.execute(
            "INSERT INTO daily_recall_state (persona_id,source_kind,entity_id,revision_id,"
            "reserved_turn_id,reserved_until,recall_count,updated_at) "
            "VALUES (?,'atomic_memory',?,?,'another-turn','2099-01-01T00:00:00Z',7,?)",
            (memories["pid"], memories["atom"]["id"], memories["atom"]["revision_id"], utcnow_iso()))
        before = [dict(row) for row in conn.execute("SELECT * FROM daily_recall_state")]
    finally:
        conn.close()
    grants = set()
    result = daily_tool_dispatch._run_memory_tool(
        settings, memories["pid"], memories["cid"], "turn_1", 1,
        _call("list_memories", {"query": "Aevora"}), grants, set(), set(),
        {"used": 0}, {"used": 0}, {"used": 0}, {"used": 0})
    assert json.loads(result)["ok"] and grants == set()
    conn = connect(settings.db_path)
    try:
        assert [dict(row) for row in conn.execute("SELECT * FROM daily_recall_state")] == before
        assert conn.execute("SELECT COUNT(*) FROM daily_turn_context_items").fetchone()[0] == 0
    finally:
        conn.close()
    with pytest.raises(InvalidRequest, match="本轮已经读取"):
        daily_tool_dispatch._execute_memory_tool(settings, memories["pid"], "turn_1", 2, "save_emotion_card", {
            "operation": "create", "title": "合成", "body": "合成正文",
            "memory_sources": [{"memory_id": memories["atom"]["id"],
                                "revision_id": memories["atom"]["revision_id"], "source_refs": [1]}]},
            grants, {"used": 0})


@pytest.mark.parametrize("wrapped", [False, True])
def test_real_chat_search_then_read_keeps_the_native_tool_set(client, settings, memories, monkeypatch, wrapped):
    assert client.put("/api/daily/model-profiles/assistant_primary", json={
        "base_url": "https://provider.invalid/v1", "model": "synthetic-chat"}).status_code == 200
    _api_reranker(monkeypatch)
    search_args = {"query": "Aevora", "limit": 2}
    search = _call("call_internal_tool", {"tool_name": "list_memories", "arguments": search_args}) if wrapped else _call("list_memories", search_args)
    read = _call("read_memory", {"memory_id": memories["atom"]["id"]})
    seen = _model(monkeypatch, [[search], [read]])
    _send(client, memories["cid"], key="lookup-real-chat")
    assert _result(seen, search["id"])["ok"]
    assert _result(seen, read["id"])["result"]["memory_id"] == memories["atom"]["id"]
    assert seen[0][1] == seen[1][1] == seen[2][1]


def test_slow_search_does_not_block_the_api_event_loop(client, settings, memories, monkeypatch):
    assert client.put("/api/daily/model-profiles/assistant_primary", json={
        "base_url": "https://provider.invalid/v1", "model": "synthetic-chat"}).status_code == 200
    started, release = Event(), Event()

    def wait():
        started.set()
        assert release.wait(5), "测试必须释放模拟精排"

    _api_reranker(monkeypatch, hook=wait)
    _model(monkeypatch, [[_call("list_memories", {"query": "Aevora"})]])
    with ThreadPoolExecutor(max_workers=2) as pool:
        turn = pool.submit(_send, client, memories["cid"], "lookup-slow-search")
        try:
            assert started.wait(5)
            # A second request on the same TestClient event loop must finish
            # while rerank is still waiting, without relying on timing margins.
            health = pool.submit(client.get, "/api/health")
            assert health.result(timeout=2).status_code == 200
        finally:
            release.set()
        turn.result(timeout=5)


@pytest.fixture(autouse=True)
def no_retired_schema(client, settings):
    from cleanup_fixtures import without_legacy_tables
    without_legacy_tables(settings)
