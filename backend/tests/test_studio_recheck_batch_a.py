"""Recheck Batch A regression tests:
- R1: Per-turn --sandbox flag enforced on BOTH exec and resume (discuss->edit, edit->discuss),
      AND discuss runs in an isolated read-only copy (never live ws_dir).
- R5: First-turn interrupt without real thread_id leaves ZERO empty thread mapping; next turn
      cleanly populates generation 1 in both studio_sessions and studio_session_threads.
- R6: Structured JSONL `error` and `turn.failed` thread-lost errors trigger ThreadLostError handoff,
      while structured transient errors preserve the existing thread.
"""
from __future__ import annotations

import json
import stat
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from app.db import connect
from app.services import daily_executor, studio_codex, studio_creations


@pytest.fixture(autouse=True)
def _isolated_exec_root(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(daily_executor, "ENV_ROOT", tmp_path / "aevora-env")


def _make_persona(client, label: str) -> str:
    resp = client.post("/api/daily/personas", json={"label": label})
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _write_fake_cli(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def test_r1_per_turn_sandbox_flags_on_resume_and_readonly_discuss_copy(client, settings, tmp_path: Path):
    p1 = _make_persona(client, "跨轮权限约束")
    cid = studio_creations.create_creation(settings, p1, title="权限约束作品")["id"]
    ws_dir = studio_creations.creation_workspace_dir(p1, cid)
    (ws_dir / "index.html").write_text("<h1>SAFE</h1>", encoding="utf-8")

    log_file = tmp_path / "calls.jsonl"
    fake_cli = _write_fake_cli(
        tmp_path / "fake-codex-r1",
        f"""
import json, os, sys
from pathlib import Path
argv = sys.argv[1:]
cwd = Path.cwd()
write_blocked = False
try:
    (cwd / "index.html").write_text("MUTATED", encoding="utf-8")
except PermissionError:
    write_blocked = True
except OSError:
    write_blocked = True
with Path({json.dumps(str(log_file))}).open("a", encoding="utf-8") as f:
    f.write(json.dumps({{
        "argv": argv,
        "cwd": str(cwd),
        "write_blocked": write_blocked,
    }}) + "\\n")
if "resume" in argv:
    tid = argv[argv.index("resume") + 1]
    print(json.dumps({{"type": "thread.resumed", "thread_id": tid}}))
    print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": "ok"}}}}))
else:
    print(json.dumps({{"type": "thread.started", "thread_id": "thr_r1_real"}}))
    print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": "ok"}}}}))
""",
    )
    home = tmp_path / "codex_home"
    home.mkdir()
    s = replace(settings, studio_codex_bin=str(fake_cli), studio_codex_home=str(home), studio_codex_daily_limit=10)

    # 1. discuss (first turn) -> --sandbox read-only + isolated read-only copy
    r1 = studio_codex.ask_codex(s, cid, persona_id=p1, message="讨论方案", mode="discuss", background=False)
    assert r1["turn"]["status"] == "completed", r1
    # 2. edit (resume) -> MUST pass --sandbox workspace-write BEFORE resume
    r2 = studio_codex.ask_codex(s, cid, persona_id=p1, message="执行修改", mode="edit", background=False)
    assert r2["turn"]["status"] == "completed", r2
    # 3. discuss (resume after edit) -> MUST switch back to --sandbox read-only + isolated read-only copy!
    r3 = studio_codex.ask_codex(s, cid, persona_id=p1, message="再次只读讨论", mode="discuss", background=False)
    assert r3["turn"]["status"] == "completed", r3

    calls = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
    assert len(calls) == 3
    # Turn 1: exec --sandbox read-only
    assert calls[0]["argv"][:3] == ["exec", "--sandbox", "read-only"]
    assert calls[0]["cwd"] != str(ws_dir)
    assert calls[0]["write_blocked"] is True
    # Turn 2: exec --sandbox workspace-write resume thr_r1_real
    assert calls[1]["argv"][:9] == ["exec", "--sandbox", "workspace-write", "-m", "test-codex", "-c", 'model_reasoning_effort="medium"', "resume", "thr_r1_real"]
    assert calls[1]["cwd"] != str(ws_dir)
    assert calls[1]["write_blocked"] is False
    # Turn 3: exec --sandbox read-only resume thr_r1_real + read-only copy again!
    assert calls[2]["argv"][:9] == ["exec", "--sandbox", "read-only", "-m", "test-codex", "-c", 'model_reasoning_effort="medium"', "resume", "thr_r1_real"]
    assert calls[2]["cwd"] != str(ws_dir)
    assert calls[2]["write_blocked"] is True
    # Note: Turn 2 wrote MUTATED inside its isolated edit stage which merged cleanly; Turn 3 could NOT touch ws_dir.
    assert (ws_dir / "index.html").read_text(encoding="utf-8") == "MUTATED"


def test_r5_first_turn_interrupt_leaves_no_empty_thread_mapping(client, settings):
    p1 = _make_persona(client, "首轮中断映射")
    cid = studio_creations.create_creation(settings, p1, title="首轮中断作品")["id"]

    # Turn 1: interrupted before receiving any real thread_id
    r1 = studio_codex.ask_codex(
        settings, cid, persona_id=p1, message="首轮中断", mode="discuss", background=False,
        runner=lambda **kw: {"interrupted": True, "reply": "", "thread_id": None},
    )
    assert r1["turn"]["status"] == "interrupted"

    conn = connect(settings.db_path)
    try:
        rows = conn.execute("SELECT * FROM studio_session_threads WHERE creation_id=?", (cid,)).fetchall()
        sess = conn.execute("SELECT active_thread_id, thread_generation FROM studio_sessions WHERE creation_id=?", (cid,)).fetchone()
        assert rows == [], f"must not insert empty thread mapping: {[dict(r) for r in rows]}"
        assert not sess["active_thread_id"]
    finally:
        conn.close()

    # Turn 2: succeeds with real thread_id -> generation 1 is cleanly populated in BOTH tables
    r2 = studio_codex.ask_codex(
        settings, cid, persona_id=p1, message="第二轮成功", mode="discuss", background=False,
        runner=lambda **kw: {"interrupted": False, "reply": "done", "thread_id": "demo_thread_real"},
    )
    assert r2["turn"]["status"] == "completed"

    chat = studio_codex.read_codex_chat(settings, cid)
    assert chat["active_thread_id"] == "demo_thread_real"
    assert chat["thread_generation"] == 1
    assert len(chat["threads"]) == 1
    assert chat["threads"][0]["codex_thread_id"] == "demo_thread_real"


def test_r6_structured_jsonl_error_and_turn_failed_trigger_thread_lost_handoff(client, settings, tmp_path: Path):
    p1 = _make_persona(client, "结构化错误分类")
    cid = studio_creations.create_creation(settings, p1, title="JSONL错误作品")["id"]

    mode_file = tmp_path / "mode.txt"
    mode_file.write_text("seed", encoding="utf-8")

    # Fake CLI writes ONLY structured JSONL to stdout (empty stderr!)
    fake_cli = _write_fake_cli(
        tmp_path / "fake-codex-r6",
        f"""
import json, sys
from pathlib import Path
argv = sys.argv[1:]
mode = Path({json.dumps(str(mode_file))}).read_text(encoding="utf-8").strip()
is_resume = "resume" in argv

if mode == "jsonl_transient" and is_resume:
    print(json.dumps({{"type": "turn.failed", "error": {{"code": "network_timeout", "message": "upstream timed out"}}}}))
    sys.exit(1)

if mode == "jsonl_lost_error" and is_resume:
    print(json.dumps({{"type": "error", "code": "thread_not_found", "message": "thread not found"}}))
    sys.exit(1)

if mode == "jsonl_lost_turn_failed" and is_resume:
    print(json.dumps({{"type": "turn.failed", "error": {{"code": "session_not_found", "message": "session not found"}}}}))
    sys.exit(1)

tid = "thr_g1" if mode == "seed" else ("thr_g2" if mode == "jsonl_lost_error" else "thr_g3")
print(json.dumps({{"type": "thread.started", "thread_id": tid}}))
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": f"ok:{{tid}}"}}}}))
""",
    )
    home = tmp_path / "codex_home"
    home.mkdir()
    s = replace(settings, studio_codex_bin=str(fake_cli), studio_codex_home=str(home), studio_codex_daily_limit=10)

    # Seed gen 1
    r1 = studio_codex.ask_codex(s, cid, persona_id=p1, message="1", mode="discuss", background=False)
    assert r1["turn"]["status"] == "completed"
    assert studio_codex.get_codex_status(s, cid)["active_thread_id"] == "thr_g1"

    # Structured transient turn.failed -> keeps thr_g1 (gen 1)
    mode_file.write_text("jsonl_transient", encoding="utf-8")
    r2 = studio_codex.ask_codex(s, cid, persona_id=p1, message="2", mode="discuss", background=False)
    assert r2["turn"]["status"] == "failed"
    assert studio_codex.get_codex_status(s, cid)["active_thread_id"] == "thr_g1"
    assert studio_codex.get_codex_status(s, cid)["thread_generation"] == 1

    # Structured JSONL `error` thread_not_found -> triggers handoff to thr_g2 (gen 2)
    mode_file.write_text("jsonl_lost_error", encoding="utf-8")
    r3 = studio_codex.ask_codex(s, cid, persona_id=p1, message="3", mode="discuss", background=False)
    assert r3["turn"]["status"] == "completed"
    assert studio_codex.get_codex_status(s, cid)["active_thread_id"] == "thr_g2"
    assert studio_codex.get_codex_status(s, cid)["thread_generation"] == 2

    # Structured JSONL `turn.failed` session_not_found -> triggers handoff to thr_g3 (gen 3)
    mode_file.write_text("jsonl_lost_turn_failed", encoding="utf-8")
    r4 = studio_codex.ask_codex(s, cid, persona_id=p1, message="4", mode="discuss", background=False)
    assert r4["turn"]["status"] == "completed"
    assert studio_codex.get_codex_status(s, cid)["active_thread_id"] == "thr_g3"
    assert studio_codex.get_codex_status(s, cid)["thread_generation"] == 3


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
