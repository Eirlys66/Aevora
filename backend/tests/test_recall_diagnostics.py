"""Diagnostics distinguish rejected scores from invalid/missing scores, without changing ranking."""
import asyncio
import json
from types import SimpleNamespace

from app.services import daily_recall_diagnostics as diag
from app.services import daily_recall_rank as rank
from app.services import daily_recall_engine as engine


def candidate(n):
    src = {"source_kind": "atomic_memory", "entity_id": f"m{n}", "revision_id": f"r{n}",
           "title": "private-title", "body": "private-body"}
    return {"key": ("atomic_memory", f"m{n}", f"r{n}", 1), "source": src,
            "paragraph_no": 1, "content": "private-content", "rrf_score": .02, "paths": {"keyword"}}


def configure(monkeypatch):
    monkeypatch.setattr(rank, "get_chat_profile", lambda _, role: {"model": role, "api_key": "private-key"})
    monkeypatch.setattr(rank.memory_prompts, "load", lambda *_: SimpleNamespace(
        render=lambda: "prompt", revision="test-revision"))


def test_failed_primary_and_invalid_scores_are_visible_without_changing_result(monkeypatch, caplog):
    configure(monkeypatch)
    def request(profile, messages):
        if profile["model"] == "reranker":
            raise RuntimeError("模型服务返回 HTTP 401")
        return {"content": json.dumps({"scores": [
            {"ref": 1, "score": .2}, {"ref": 2, "score": "0.9"}, {"ref": "3", "score": .9}]})}
    with diag.capture() as trace:
        scored, mode, threshold = asyncio.run(rank.rerank(request, None, "private-query", [candidate(i) for i in range(1, 4)]))
    assert mode == "memory_processing_fallback" and threshold == .65
    assert [row["score"] for row in scored] == [.2, 0, 0]
    assert trace[0]["http_status"] == 401
    assert trace[0]["failure_step"] == "request"
    scores = trace[-1]
    assert scores["missing_refs"] == [2, 3]
    assert scores["invalid_rows"] == {"invalid_score": 1, "invalid_ref": 1}
    assert [r["score_valid"] for r in scores["candidates"]] == [True, False, False]
    serialized = json.dumps(trace) + caplog.text
    assert all(secret not in serialized for secret in ["private-title", "private-body", "private-content", "private-key", "private-query"])


def test_arbitrary_upstream_exception_is_not_logged(monkeypatch, caplog):
    configure(monkeypatch)
    def request(*_):
        raise ValueError("Bearer private-key https://secret.invalid/private-query")
    with diag.capture() as trace:
        asyncio.run(rank.rerank(request, None, "private-query", [candidate(1)]))
    # The attempt diagnostics and their warning use safe metadata only.
    warnings = [r.message for r in caplog.records if "召回精排请求失败" in r.message]
    assert warnings and all("private-key" not in message for message in warnings)
    assert "private-key" not in json.dumps(trace)
    assert "private-key" not in caplog.text


def test_context_isolation_and_to_thread_propagation():
    async def one(n):
        with diag.capture() as trace:
            await asyncio.to_thread(diag.emit, "work", key=n)
            await asyncio.sleep(0)
            return trace
    async def all_traces():
        return await asyncio.gather(one(1), one(2))
    assert asyncio.run(all_traces()) == [[{"stage": "work", "key": 1}], [{"stage": "work", "key": 2}]]


def test_diagnostics_persist_even_on_router_decline_and_do_not_break_chat(client, settings, monkeypatch):
    saved = []
    monkeypatch.setattr(engine.dret, "retrieve", lambda *a, **kw: {
        "sources": [{}], "dropped": [], "vector_mode": "vector"})
    monkeypatch.setattr(engine, "get_chat_profile", lambda *_: {})
    async def declined(*_): return False
    monkeypatch.setattr(engine.daily_recall_shared, "_route", declined)
    monkeypatch.setattr(engine.daily_recall_shared, "_record_event", lambda *a: saved.append((a[-2], a[-1])))
    result = asyncio.run(engine.prepare(settings, "p", "c", "t", "private-query", None))
    assert result["injected"] == []
    event, data = saved[-1]
    assert event == "daily.memory_recall.diagnostics"
    assert {"stage": "router", "status": "ok", "recall": False} in data["stages"]
    # 路由拒绝也要落"实际发送"：本轮只可能有背景浮现，没有精准召回。
    assert data["stages"][-1]["stage"] == "sent"
    assert "private-query" not in json.dumps(data)
    def fail(*_): raise OSError("full")
    monkeypatch.setattr(engine.daily_recall_shared, "_record_event", fail)
    assert asyncio.run(engine.prepare(settings, "p", "c", "t", "x", None))["injected"] == []


def test_full_pipeline_trace_keeps_valid_scores_and_injection_decisions(client, settings, monkeypatch):
    configure(monkeypatch)
    cand = candidate(1)
    hit = {**cand, "score": .8}
    monkeypatch.setattr(engine.dret, "retrieve", lambda *a, **kw: {
        "sources": [cand["source"]], "dropped": [], "keyword": [hit], "vector": [hit],
        "mode": "keyword+vector", "vector_mode": "vector"})
    monkeypatch.setattr(engine, "get_chat_profile", lambda *_: {})
    async def wanted(*_): return True
    monkeypatch.setattr(engine.daily_recall_shared, "_route", wanted)
    def inject(*a, **kw):
        assert kw["threshold"] == .65
        assert a[2][0]["score"] == .8
        return {"injected": a[2], "context": "context", "dropped": []}
    monkeypatch.setattr(engine.drc, "build_injection", inject)
    events = []
    monkeypatch.setattr(engine.daily_recall_shared, "_record_event", lambda *a: events.append((a[-2], a[-1])))
    result = asyncio.run(engine.prepare(settings, "p", "c", "t", "private-query", lambda *a: {
        "content": '{"scores":[{"ref":1,"score":0.8}]}'}))
    assert result["injected"][0]["score"] == .8
    trace = events[-1][1]["stages"]
    assert [x["stage"] for x in trace] == ["embedding", "surface", "router", "rerank_pool", "rerank_attempt",
                                          "rerank_scores", "rank_result", "injection",
                                          "sent"]
    injection = next(x for x in trace if x["stage"] == "injection")
    assert injection["injected"][0]["key"] == ["atomic_memory", "m1", "r1", 1]
    assert "private-content" not in json.dumps(trace)


def test_capture_is_bounded():
    with diag.capture() as trace:
        for i in range(100): diag.emit("bounded", number=i)
    assert len(trace) == diag.MAX_STAGES
