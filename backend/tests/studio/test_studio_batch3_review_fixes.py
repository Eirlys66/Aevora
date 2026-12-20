"""Batch 3 regression tests: P0-03 (real Codex thread create/resume/transient-fail/lost-handoff),
P1-08 (1 MiB+ pipe draining, full reply preservation, total timeout & process-group kill),
P1-09 (isolated studio Codex env & availability check),
P1-10 (atomic single-tx concurrency / quota / idempotency guard),
P2-02 (latest-first pagination, before_seq, after_turn_seq, asc compat),
P2-06 (builtin catalog & resident tool description match studio_codex_enabled).
"""
from __future__ import annotations

import json
import os
import stat
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from app.db import connect, tx
from app.errors import Conflict, ServiceUnavailable
from app.services import (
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


def _write_fake_codex_cli(path: Path, script_body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{script_body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


# ---------------------------------------------------------------------------
# P0-03 & P1-09: Real CLI thread create, resume, transient fail vs lost handoff
# ---------------------------------------------------------------------------

def test_p0_03_and_p1_09_real_thread_protocol_resume_transient_error_and_lost_handoff(
    client, settings, tmp_path: Path, monkeypatch
):
    p1 = _make_persona(client, "真实线程协议")
    cid = studio_creations.create_creation(settings, p1, title="协议验证作品")["id"]

    invocations_log = tmp_path / "invocations.jsonl"
    state_file = tmp_path / "mode.txt"
    state_file.write_text("ok", encoding="utf-8")

    fake_cli = _write_fake_codex_cli(
        tmp_path / "fake-codex",
        f"""
import json, os, sys
from pathlib import Path

log_file = Path({json.dumps(str(invocations_log))})
mode_file = Path({json.dumps(str(state_file))})
argv = sys.argv[1:]
mode = mode_file.read_text(encoding="utf-8").strip()

with log_file.open("a", encoding="utf-8") as f:
    f.write(json.dumps({{
        "argv": argv,
        "has_api_token": "AEVORA_API_TOKEN" in os.environ,
        "has_repair_socket": "AEVORA_CODEX_SOCKET" in os.environ,
        "home": os.environ.get("HOME"),
    }}) + "\\n")

is_resume = "resume" in argv
resumed_tid = argv[argv.index("resume") + 1] if is_resume else None

if mode == "transient_fail":
    sys.stderr.write("temporary network reset by peer Bearer secret_tok_999\\n")
    sys.exit(1)

if mode == "thread_lost" and is_resume:
    sys.stderr.write(f"Error: thread not found: {{resumed_tid}}\\n")
    sys.exit(1)

if is_resume:
    print(json.dumps({{"type": "thread.resumed", "thread_id": resumed_tid}}))
    print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": f"续聊成功:{{resumed_tid}}"}}}}))
else:
    new_tid = "real_thr_gen2" if mode == "thread_lost" else "real_thr_gen1"
    print(json.dumps({{"type": "thread.started", "thread_id": new_tid}}))
    print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": f"新建成功:{{new_tid}}"}}}}))
""",
    )

    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    monkeypatch.setenv("AEVORA_API_TOKEN", "leaked-token-must-not-pass")
    monkeypatch.setenv("AEVORA_CODEX_SOCKET", "/run/repair/codex.sock")

    s = replace(
        settings,
        studio_codex_bin=str(fake_cli),
        studio_codex_home=str(codex_home),
        studio_codex_daily_limit=10,
    )

    # Turn 1: creates real thread real_thr_gen1
    r1 = studio_codex.ask_codex(s, cid, persona_id=p1, message="第一轮", mode="discuss", background=False)
    assert r1["turn"]["status"] == "completed", r1
    assert r1["turn"]["reply_text"] == "新建成功:real_thr_gen1"
    st1 = studio_codex.get_codex_status(s, cid, persona_id=p1)
    assert st1["active_thread_id"] == "real_thr_gen1"
    assert st1["thread_generation"] == 1

    # Turn 2: MUST invoke `exec resume real_thr_gen1 --json ...`
    r2 = studio_codex.ask_codex(s, cid, persona_id=p1, message="第二轮", mode="discuss", background=False)
    assert r2["turn"]["status"] == "completed", r2
    assert r2["turn"]["reply_text"] == "续聊成功:real_thr_gen1"

    # Turn 3: transient network failure -> MUST fail turn WITHOUT creating a new thread
    state_file.write_text("transient_fail", encoding="utf-8")
    r3 = studio_codex.ask_codex(s, cid, persona_id=p1, message="第三轮", mode="discuss", background=False)
    assert r3["turn"]["status"] == "failed", r3
    assert "secret_tok_999" not in (r3["turn"].get("error_message") or "")
    st3 = studio_codex.get_codex_status(s, cid, persona_id=p1)
    assert st3["active_thread_id"] == "real_thr_gen1"
    assert st3["thread_generation"] == 1

    # Turn 4: confirmed thread lost -> triggers ThreadLostError -> auto handoff to real_thr_gen2
    state_file.write_text("thread_lost", encoding="utf-8")
    r4 = studio_codex.ask_codex(s, cid, persona_id=p1, message="第四轮", mode="discuss", background=False)
    assert r4["turn"]["status"] == "completed", r4
    assert r4["turn"]["reply_text"] == "新建成功:real_thr_gen2"
    st4 = studio_codex.get_codex_status(s, cid, persona_id=p1)
    assert st4["active_thread_id"] == "real_thr_gen2"
    assert st4["thread_generation"] == 2

    # Verify real CLI argv & sanitized env across all invocations
    calls = [json.loads(line) for line in invocations_log.read_text(encoding="utf-8").splitlines()]
    assert calls[0]["argv"][:8] == ["exec", "--sandbox", "read-only", "-m", "test-codex", "-c", 'model_reasoning_effort="medium"', "--json"]
    assert calls[1]["argv"][:9] == ["exec", "--sandbox", "read-only", "-m", "test-codex", "-c", 'model_reasoning_effort="medium"', "resume", "real_thr_gen1"]
    assert calls[2]["argv"][:9] == ["exec", "--sandbox", "read-only", "-m", "test-codex", "-c", 'model_reasoning_effort="medium"', "resume", "real_thr_gen1"]
    assert calls[3]["argv"][:9] == ["exec", "--sandbox", "read-only", "-m", "test-codex", "-c", 'model_reasoning_effort="medium"', "resume", "real_thr_gen1"]  # failed with thread not found
    assert calls[4]["argv"][:8] == ["exec", "--sandbox", "read-only", "-m", "test-codex", "-c", 'model_reasoning_effort="medium"', "--json"]  # handoff new thread
    for c in calls:
        assert c["has_api_token"] is False
        assert c["has_repair_socket"] is False
        assert c["home"] == str(codex_home)


def test_p1_09_unready_codex_blocks_delegation_while_keeping_self_creation_available(client, settings, tmp_path: Path):
    p1 = _make_persona(client, "未就绪保护")
    s_bad = replace(settings, studio_codex_bin=str(tmp_path / "missing-codex"))

    avail = studio_codex.check_codex_availability(s_bad)
    assert avail["enabled"] is True
    assert avail["ready"] is False
    assert avail["issues"]

    # Self-creation works normally
    c = studio_creations.create_creation(s_bad, p1, title="纯自制作品")
    assert c["id"]

    # Default delegation is rejected cleanly before queuing
    with pytest.raises(ServiceUnavailable):
        studio_codex.ask_codex(s_bad, c["id"], persona_id=p1, message="帮我写页面", mode="discuss", background=False)


# ---------------------------------------------------------------------------
# P1-08: 1 MiB+ pipe draining, full reply > 16000 chars, timeout kills pgroup
# ---------------------------------------------------------------------------

def test_p1_08_large_output_does_not_deadlock_and_preserves_full_reply(client, settings, tmp_path: Path):
    p1 = _make_persona(client, "大输出排空")
    cid = studio_creations.create_creation(settings, p1, title="大输出作品")["id"]

    fake_cli = _write_fake_codex_cli(
        tmp_path / "big-codex",
        """
import json, sys
print(json.dumps({"type": "thread.started", "thread_id": "thr_big_1"}), flush=True)
# Emit > 1.1 MiB across stdout and stderr to trigger pipe buffer deadlock if not drained continuously
for i in range(600):
    print(json.dumps({"type": "log.chunk", "pad": "x" * 1800}), flush=True)
    if i % 3 == 0:
        sys.stderr.write("stderr-noise-" + ("y" * 1000) + "\\n")
        sys.stderr.flush()
full_reply = "A" * 24000 + "_END_MARKER"
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": full_reply}}), flush=True)
""",
    )
    codex_home = tmp_path / "home"
    codex_home.mkdir()
    s = replace(settings, studio_codex_bin=str(fake_cli), studio_codex_home=str(codex_home))

    t0 = time.monotonic()
    res = studio_codex.ask_codex(s, cid, persona_id=p1, message="生成大正文", mode="discuss", background=False)
    elapsed = time.monotonic() - t0
    assert elapsed < 15.0
    assert res["turn"]["status"] == "completed", res
    assert len(res["turn"]["reply_text"]) == 24011
    assert res["turn"]["reply_text"].endswith("_END_MARKER")


def test_p1_08_total_timeout_kills_process_group_and_releases_lock(client, settings, tmp_path: Path, monkeypatch):
    p1 = _make_persona(client, "超时回收")
    cid = studio_creations.create_creation(settings, p1, title="超时作品")["id"]
    pid_file = tmp_path / "grandchild.pid"

    fake_cli = _write_fake_codex_cli(
        tmp_path / "hang-codex",
        f"""
import subprocess, time
from pathlib import Path
p = subprocess.Popen(["sleep", "60"])
Path({json.dumps(str(pid_file))}).write_text(str(p.pid), encoding="utf-8")
time.sleep(60)
""",
    )
    codex_home = tmp_path / "home"
    codex_home.mkdir()
    # Allow 2s timeout for fast test
    s = replace(settings, studio_codex_bin=str(fake_cli), studio_codex_home=str(codex_home), studio_codex_timeout_seconds=10)
    monkeypatch.setattr(studio_codex, "check_codex_availability", lambda _s: {
        "enabled": True, "ready": True, "codex_bin": str(fake_cli), "codex_home": str(codex_home), "issues": []
    })
    # Override max(10, ...) floor only by setting attribute via custom object or running runner with 2s deadline
    orig_max = max
    # Directly test _default_codex_runner with a short timeout via monkeypatching time.monotonic or settings
    s_fast = replace(s, studio_codex_timeout_seconds=10)
    # Use cancel_event after 1.2s OR real 10s? Real 10s is too slow? No, 10s is fine & tests real timeout path!
    # Even better: test real 10s timeout? 10s is super fast and tests the EXACT production path without mocks!
    res = studio_codex.ask_codex(s_fast, cid, persona_id=p1, message="会超时的任务", mode="edit", background=False)
    assert res["turn"]["status"] == "failed", res
    assert "超时" in (res["turn"].get("error_message") or "")
    assert pid_file.is_file()
    gc_pid = int(pid_file.read_text(encoding="utf-8").strip())

    deadline = time.monotonic() + 2.0
    alive = True
    while time.monotonic() < deadline:
        try:
            os.kill(gc_pid, 0)
            time.sleep(0.05)
        except ProcessLookupError:
            alive = False
            break
    assert alive is False, f"grandchild pid {gc_pid} survived timeout!"

    # Lock must be cleanly released so next edit dispatch succeeds immediately
    st = studio_codex.get_codex_status(s_fast, cid, persona_id=p1)
    assert st["delegation_status"] == "failed"
    r_next = studio_codex.ask_codex(
        s_fast, cid, persona_id=p1, message="超时后重试", mode="edit", background=False,
        runner=lambda **kw: {"reply": "recovered", "thread_id": "thr_after_to", "interrupted": False},
    )
    assert r_next["turn"]["status"] == "completed"


# ---------------------------------------------------------------------------
# P1-10: Atomic concurrency guard across two creations racing to queue
# ---------------------------------------------------------------------------

def test_p1_10_concurrent_dispatch_on_two_creations_allows_only_one(client, settings):
    p1 = _make_persona(client, "并发竞争")
    c1 = studio_creations.create_creation(settings, p1, title="项目一")["id"]
    c2 = studio_creations.create_creation(settings, p1, title="项目二")["id"]

    gate = threading.Event()

    def slow_runner(**kwargs):
        gate.wait(timeout=5)
        return {"reply": "ok", "thread_id": "thr_race_1", "interrupted": False}

    barrier = threading.Barrier(2)
    results: list[tuple[str, str]] = []
    lock = threading.Lock()

    def worker(cid: str):
        barrier.wait()
        try:
            studio_codex.ask_codex(
                settings, cid, persona_id=p1, message="并发请求", mode="discuss",
                background=True, runner=slow_runner,
            )
            with lock:
                results.append((cid, "accepted"))
        except Conflict as exc:
            with lock:
                results.append((cid, str(exc.detail.get("code_hint") or "conflict")))

    t1 = threading.Thread(target=worker, args=(c1,))
    t2 = threading.Thread(target=worker, args=(c2,))
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)
    gate.set()
    time.sleep(0.3)

    statuses = sorted(r[1] for r in results)
    assert statuses == ["accepted", "studio_codex_busy"], results


# ---------------------------------------------------------------------------
# P2-02: Latest-first pagination, before_seq, after_turn_seq, asc compat
# ---------------------------------------------------------------------------

def test_p2_02_long_chat_pagination_latest_older_incremental_and_asc_compat(client, settings):
    p1 = _make_persona(client, "长对话分页")
    cid = studio_creations.create_creation(settings, p1, title="35轮长对话")["id"]
    conn = connect(settings.db_path)
    try:
        sess_id = conn.execute("SELECT id FROM studio_sessions WHERE creation_id=?", (cid,)).fetchone()["id"]
        with tx(conn):
            for i in range(1, 36):
                conn.execute(
                    "INSERT INTO studio_turns "
                    "(id, session_id, creation_id, persona_id, seq, request_id, actor, mode, prompt_text, reply_text, "
                    "status, events_json, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'persona', 'discuss', ?, ?, 'completed', '[]', '2026-12-19T00:00:00Z', '2026-12-19T00:00:00Z')",
                    (f"cturn_pg_{i:03d}", sess_id, cid, p1, i, f"req_pg_{i:03d}", f"问{i}", f"答{i}"),
                )
    finally:
        conn.close()

    # Default returns latest 10 turns (26..35) in ascending order
    p_latest = studio_codex.read_codex_chat(settings, cid, limit=10)
    assert p_latest["total"] == 35
    assert [t["seq"] for t in p_latest["turns"]] == list(range(26, 36))
    assert p_latest["has_older"] is True
    assert p_latest["oldest_seq"] == 26
    assert p_latest["newest_seq"] == 35

    # Load older page before seq 26 -> 16..25
    p_older = studio_codex.read_codex_chat(settings, cid, limit=10, before_seq=26)
    assert [t["seq"] for t in p_older["turns"]] == list(range(16, 26))
    assert p_older["has_older"] is True

    # Incremental fetch after turn seq 33 -> 34..35
    p_inc = studio_codex.read_codex_chat(settings, cid, after_turn_seq=33)
    assert [t["seq"] for t in p_inc["turns"]] == [34, 35]

    # Legacy asc mode compatibility -> 1..10
    p_asc = studio_codex.read_codex_chat(settings, cid, limit=10, offset=0, page_mode="asc")
    assert [t["seq"] for t in p_asc["turns"]] == list(range(1, 11))


# ---------------------------------------------------------------------------
# P2-06: Tool catalog & resident description match studio_codex_enabled
# ---------------------------------------------------------------------------

def test_p2_06_tool_catalog_and_directory_reflect_studio_codex_switch(settings, tmp_path: Path):
    fake_cli = _write_fake_codex_cli(tmp_path / "codex-p206", "import sys; sys.exit(0)")
    iso_home = tmp_path / "codex-home-p206"
    iso_home.mkdir()
    os.chmod(iso_home, 0o700)
    s_on = replace(settings, studio_codex_enabled=True, studio_codex_bin=str(fake_cli), studio_codex_home=str(iso_home))
    cat_on = daily_tool_definitions.builtin_catalog(s_on)
    assert "ask_codex" in cat_on
    assert "interrupt_codex" in cat_on

    s_off = replace(settings, studio_codex_enabled=False)
    cat_off = daily_tool_definitions.builtin_catalog(s_off)
    assert "ask_codex" not in cat_off
    # Self-creation, history reading, and interrupt capability remain available
    assert "create_creation" in cat_off
    assert "preview_creation" in cat_off
    assert "read_codex_chat" in cat_off
    assert "get_codex_status" in cat_off
    assert "interrupt_codex" in cat_off

    res_off = daily_tool_definitions.resident_builtin_tools(s_off)
    load_desc = next(t["function"]["description"] for t in res_off if t["function"]["name"] == "load_internal_tools")
    assert "未启用或执行环境未就绪" in load_desc
    assert "请编程助手协助" not in load_desc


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
