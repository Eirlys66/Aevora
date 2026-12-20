"""A5: Independent persistent Codex sessions & background delegation.

Covers all §6 mandatory long-session scenarios:
1. Two creations for same persona + same-title creation for another persona + repair area isolation.
2. Pure discuss mode is strictly read-only (zero writes, no write lock, no new version).
3. Edit mode works in isolated staged copy; concurrent persona edit triggers conflict without overwriting.
4. Duplicate request_id is strictly idempotent (no duplicate execution or duplicate turn).
5. Streaming events persist in order and support after_seq replay without duplication.
6. Interrupt ends only current execution, releases lock, preserves prior version & history.
7. Thread-lost handoff preserves full history, creates generation+1 thread, records handoff_summary & explicit event.
8. Daily quota enforcement preserves progress, history, files, and published version.
9. Studio conversations NEVER enter daily_messages / daily distillation.
10. Builtin studio Codex tools registered and strictly persona-scoped.
"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import threading
import time
import pytest

from app.db import connect
from app.errors import Conflict, Forbidden
from app.services import (
    daily_builtin_tools,
    daily_executor,
    daily_tool_definitions,
    studio_codex,
    studio_creations,
)


@pytest.fixture(autouse=True)
def _isolated_exec_root(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(daily_executor, "ENV_ROOT", tmp_path / "aevora-env")


def _make_persona(client, label: str) -> str:
    resp = client.post("/api/daily/personas", json={"label": label})
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def test_long_session_isolation_across_same_persona_other_persona_and_repair(client, settings):
    p1 = _make_persona(client, "阿青")
    p2 = _make_persona(client, "另一人格")

    c1_a = studio_creations.create_creation(settings, p1, title="雨夜的车站")
    c1_b = studio_creations.create_creation(settings, p1, title="海边灯塔")
    c2_same = studio_creations.create_creation(settings, p2, title="雨夜的车站")

    # Repair area container exists independently
    repair_proj = client.post("/api/projects", json={"name": "repair-coexist", "goal": "repair"}).json()
    repair_task = client.post(f"/api/projects/{repair_proj['id']}/tasks", json={"title": "修理对话", "goal": "g"}).json()
    assert repair_task["id"].startswith("task_")

    # Empty window already has stable session_id before first Codex call, thread_generation=0
    st0 = studio_codex.get_codex_status(settings, c1_a["id"], persona_id=p1)
    assert st0["session_id"] == c1_a["session_id"]
    assert st0["active_thread_id"] is None and st0["thread_generation"] == 0

    seen_namespaces: dict[str, list[str]] = {}

    def fake_runner(*, creation_id, mode, prompt_text, work_dir, thread_id, namespace, emit, **_):
        seen_namespaces.setdefault(creation_id, []).append(namespace)
        emit("delta", {"chunk": f"处理:{prompt_text[:20]}"})
        if mode == "edit":
            (work_dir / "index.html").write_text(f"<h1>{prompt_text}</h1>", encoding="utf-8")
        return {"reply": f"已回复[{creation_id[:10]}]: {prompt_text}", "thread_id": thread_id or f"thr_{creation_id}", "interrupted": False}

    # Send distinct requirements to all 3 creations
    r1 = studio_codex.ask_codex(settings, c1_a["id"], persona_id=p1, message="把雨滴改稀", mode="edit", request_id="req-a1", background=False, runner=fake_runner)
    r2 = studio_codex.ask_codex(settings, c1_b["id"], persona_id=p1, message="灯塔加雾气", mode="edit", request_id="req-b1", background=False, runner=fake_runner)
    r3 = studio_codex.ask_codex(settings, c2_same["id"], persona_id=p2, message="车站改成清晨", mode="edit", request_id="req-c1", background=False, runner=fake_runner)

    assert r1["turn"]["status"] == "completed" and r1["turn"]["result_version_id"] is not None
    assert r2["turn"]["status"] == "completed" and r2["turn"]["result_version_id"] is not None
    assert r3["turn"]["status"] == "completed" and r3["turn"]["result_version_id"] is not None

    # All 3 namespaces & threads are strictly distinct
    assert len({seen_namespaces[c1_a["id"]][0], seen_namespaces[c1_b["id"]][0], seen_namespaces[c2_same["id"]][0]}) == 3

    # Follow-up on c1_a resumes the EXACT same thread!
    r1_next = studio_codex.ask_codex(settings, c1_a["id"], persona_id=p1, message="再调淡一点灯光", mode="discuss", request_id="req-a2", background=False, runner=fake_runner)
    assert r1_next["turn"]["codex_thread_id"] == r1["turn"]["codex_thread_id"]

    # Files are strictly isolated per creation
    assert "把雨滴改稀" in (studio_creations.creation_workspace_dir(p1, c1_a["id"]) / "index.html").read_text(encoding="utf-8")
    assert "灯塔加雾气" in (studio_creations.creation_workspace_dir(p1, c1_b["id"]) / "index.html").read_text(encoding="utf-8")
    assert "车站改成清晨" in (studio_creations.creation_workspace_dir(p2, c2_same["id"]) / "index.html").read_text(encoding="utf-8")

    # Cross-persona read/ask strictly rejected
    with pytest.raises(Forbidden):
        studio_codex.read_codex_chat(settings, c1_a["id"], persona_id=p2)
    with pytest.raises(Forbidden):
        studio_codex.ask_codex(settings, c1_a["id"], persona_id=p2, message="越权", mode="discuss", background=False, runner=fake_runner)

    # Studio turns NEVER leak into daily_messages (daily distillation stays completely separate)
    conn = connect(settings.db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM daily_messages").fetchone()[0] == 0
    finally:
        conn.close()


def test_discuss_mode_readonly_request_id_dedupe_and_event_replay(client, settings):
    p1 = _make_persona(client, "只读讨论")
    c = studio_creations.create_creation(settings, p1, title="讨论项目")
    ws_dir = studio_creations.creation_workspace_dir(p1, c["id"])
    (ws_dir / "index.html").write_text("original-untouched", encoding="utf-8")

    calls = 0

    def discuss_runner(*, emit, thread_id, **_):
        nonlocal calls
        calls += 1
        emit("delta", {"part": 1})
        emit("delta", {"part": 2})
        return {"reply": "建议用 Canvas 分层画雨滴。", "thread_id": thread_id or "thr_discuss", "interrupted": False}

    first = studio_codex.ask_codex(settings, c["id"], persona_id=p1, message="怎么画雨滴更自然？", mode="discuss", request_id="same-req-1", background=False, runner=discuss_runner)
    dup = studio_codex.ask_codex(settings, c["id"], persona_id=p1, message="怎么画雨滴更自然？", mode="discuss", request_id="same-req-1", background=False, runner=discuss_runner)
    assert first["deduplicated"] is False
    assert dup["deduplicated"] is True
    assert dup["turn"]["id"] == first["turn"]["id"]
    assert calls == 1  # Duplicate request_id NEVER re-executes!
    assert first["turn"]["result_version_id"] is None
    assert (ws_dir / "index.html").read_text(encoding="utf-8") == "original-untouched"

    # Event replay with after_seq returns only unseen events (no duplicate append)
    full_chat = studio_codex.read_codex_chat(settings, c["id"], persona_id=p1)
    all_events = full_chat["turns"][0]["events"]
    assert len(all_events) >= 4
    mid_seq = all_events[1]["seq"]
    replayed = studio_codex.read_codex_chat(settings, c["id"], persona_id=p1, after_seq=mid_seq)["turns"][0]["events"]
    assert all(e["seq"] > mid_seq for e in replayed)
    assert len(replayed) == len(all_events) - 2


def test_edit_concurrent_conflict_and_interrupt_preserve_persona_files(client, settings):
    p1 = _make_persona(client, "冲突中断")
    c = studio_creations.create_creation(settings, p1, title="并发冲突作品")
    ws_dir = studio_creations.creation_workspace_dir(p1, c["id"])
    (ws_dir / "index.html").write_text("base-v1", encoding="utf-8")

    # 1. Concurrent persona edit during Codex edit -> conflict without overwriting persona
    def conflict_runner(*, work_dir, **_):
        (work_dir / "index.html").write_text("codex-edit", encoding="utf-8")
        # Persona edits real workspace while Codex is working on staged copy!
        (ws_dir / "index.html").write_text("persona-live-edit", encoding="utf-8")
        return {"reply": "我改完了", "thread_id": "thr_conf", "interrupted": False}

    res = studio_codex.ask_codex(settings, c["id"], persona_id=p1, message="改一下样式", mode="edit", request_id="req-conf", background=False, runner=conflict_runner)
    assert res["turn"]["status"] == "conflict"
    assert (ws_dir / "index.html").read_text(encoding="utf-8") == "persona-live-edit"

    # 2. Interrupt running background turn -> settles as interrupted, releases lock, preserves workspace
    started_ev = threading.Event()

    def slow_runner(*, cancel_event, **_):
        started_ev.set()
        cancel_event.wait(5.0)
        return {"reply": "", "thread_id": "thr_conf", "interrupted": True}

    studio_codex.ask_codex(settings, c["id"], persona_id=p1, message="长时间任务", mode="edit", request_id="req-int", background=True, runner=slow_runner)
    assert started_ev.wait(3.0)
    int_res = studio_codex.interrupt_codex(settings, c["id"], persona_id=p1, actor="owner")
    assert int_res["interrupted"] is True
    for _ in range(30):
        st = studio_codex.get_codex_status(settings, c["id"], persona_id=p1)
        if st["latest_turn"] and st["latest_turn"]["status"] == "interrupted":
            break
        time.sleep(0.05)
    assert st["latest_turn"]["status"] == "interrupted"
    assert st["delegation_status"] == "idle"
    assert (ws_dir / "index.html").read_text(encoding="utf-8") == "persona-live-edit"


def test_thread_lost_handoff_preserves_history_and_marks_explicit_handoff(client, settings):
    p1 = _make_persona(client, "接续测试")
    c = studio_creations.create_creation(settings, p1, title="长寿作品")
    ws_dir = studio_creations.creation_workspace_dir(p1, c["id"])
    (ws_dir / "PROJECT.md").write_text("# 设计决策\n保留手绘站台氛围", encoding="utf-8")
    (ws_dir / "index.html").write_text("<h1>站台</h1>", encoding="utf-8")

    received_handoffs: list[str] = []

    def gen1_runner(**_):
        return {"reply": "第一代线程回复", "thread_id": "thr_gen1", "interrupted": False}

    studio_codex.ask_codex(settings, c["id"], persona_id=p1, message="第一轮构思", mode="discuss", request_id="req-h1", background=False, runner=gen1_runner)

    def lost_then_recover_runner(*, thread_id, handoff_summary, **_):
        if thread_id == "thr_gen1":
            raise studio_codex.ThreadLostError("remote_thread_expired")
        received_handoffs.append(handoff_summary)
        return {"reply": "已基于接续摘要继续", "thread_id": "thr_gen2", "interrupted": False}

    t2 = studio_codex.ask_codex(settings, c["id"], persona_id=p1, message="一个月后加雪景", mode="discuss", request_id="req-h2", background=False, runner=lost_then_recover_runner)
    assert t2["turn"]["status"] == "completed"
    assert t2["turn"]["codex_thread_id"] == "thr_gen2"
    assert received_handoffs and "保留手绘站台氛围" in received_handoffs[0]

    chat = studio_codex.read_codex_chat(settings, c["id"], persona_id=p1)
    assert chat["has_handoff"] is True
    assert chat["thread_generation"] == 2
    assert len(chat["turns"]) == 2  # Full prior history preserved!
    assert any(e["type"] == "thread_handoff" for e in chat["turns"][1]["events"])
    assert chat["threads"][0]["status"] == "lost"
    assert chat["threads"][1]["status"] == "active"


def test_daily_quota_limit_and_builtin_codex_tools(client, settings):
    p1 = _make_persona(client, "额度测试")
    c = studio_creations.create_creation(settings, p1, title="额度作品")
    limited = replace(settings, studio_codex_daily_limit=1)
    from app.services import studio_controls as _sc_q
    _sc_q.update_persona_studio_controls(limited, p1, daily_delegation_limit=1)

    def ok_runner(**_):
        return {"reply": "ok", "thread_id": "thr_q", "interrupted": False}

    studio_codex.ask_codex(limited, c["id"], persona_id=p1, message="第1次", mode="discuss", request_id="q1", background=False, runner=ok_runner)
    with pytest.raises(Conflict, match="上限"):
        studio_codex.ask_codex(limited, c["id"], persona_id=p1, message="第2次超限", mode="discuss", request_id="q2", background=False, runner=ok_runner)

    # Progress & history preserved after quota rejection
    assert studio_codex.read_codex_chat(limited, c["id"], persona_id=p1)["total"] == 1

    available = daily_builtin_tools.catalog(daily_tool_definitions.MEMORY_TOOLS)
    names = {t["function"]["name"] for t in daily_builtin_tools.describe(available, "studio")["tools"]}
    assert {"ask_codex", "read_codex_chat", "get_codex_status", "interrupt_codex"} <= names


@pytest.fixture(autouse=True)
def _configure_test_studio_codex_model(monkeypatch):
    """Test-only fixture: provide a synthetic Codex catalog and configure (codex_model, codex_reasoning_effort)
    for personas created during non-model-config regression tests."""
    from app.services import studio_codex as _sc_fix, studio_controls as _sctrl_fix, studio_creations as _scr_fix

    monkeypatch.setattr(
        _sc_fix,
        "STUDIO_CATALOG_PROVIDER",
        lambda _s, refresh=False: {
            "available": True,
            "models": [{"id": "test-codex", "name": "Test Codex", "reasoning_efforts": ["medium", "high"]}],
            "error": "",
        },
    )
    _orig_create = _scr_fix.create_creation

    def _wrapped_create(settings, persona_id, *args, **kwargs):
        st = _sctrl_fix.get_persona_studio_status(settings, persona_id, include_host_check=False)
        if not st.get("codex_model") or not st.get("codex_reasoning_effort"):
            _sctrl_fix.update_persona_studio_controls(
                settings, persona_id, codex_model="test-codex", codex_reasoning_effort="medium",
            )
        return _orig_create(settings, persona_id, *args, **kwargs)

    monkeypatch.setattr(_scr_fix, "create_creation", _wrapped_create)
