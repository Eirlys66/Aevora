"""Review-3 Batch 1 regression tests:
- #1 (P1 · R1): Require explicit writable isolated AEVORA_STUDIO_CODEX_HOME (never fall back to
  process HOME or overlap API private data/); unready blocks delegation while keeping self-creation.
- #4 (P1 · R6): Structured error code takes precedence over free-form message — e.g.
  `turn.failed` with `code="network_error"` and `message="cannot resume thread: temporary network timeout"`
  MUST stay on generation 1 and NOT trigger ThreadLostError / new thread!
"""
from __future__ import annotations

import json
import stat
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from app.errors import ServiceUnavailable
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


def test_r3_1_missing_or_overlapping_codex_home_rejected_without_falling_back_to_host_home(
    client, settings, tmp_path: Path
):
    p1 = _make_persona(client, "独立目录边界")
    fake_cli = _write_fake_cli(tmp_path / "fake-codex-bin", "import sys; sys.exit(0)")

    # 1. Empty studio_codex_home MUST report ready=False (never fall back to process HOME!)
    s_no_home = replace(settings, studio_codex_bin=str(fake_cli), studio_codex_home="")
    av1 = studio_codex.check_codex_availability(s_no_home)
    assert av1["ready"] is False
    assert av1["isolated_home"] is False
    assert any("AEVORA_STUDIO_CODEX_HOME" in m for m in av1["issues"])

    # Self-creation remains available even when delegation is unready
    c = studio_creations.create_creation(s_no_home, p1, title="独立自制作品")
    with pytest.raises(ServiceUnavailable):
        studio_codex.ask_codex(s_no_home, c["id"], persona_id=p1, message="委托", mode="discuss", background=False)

    # 2. Overlapping with API private data/ dir MUST be rejected
    s_overlap = replace(settings, studio_codex_bin=str(fake_cli), studio_codex_home=str(settings.db_path.parent))
    av2 = studio_codex.check_codex_availability(s_overlap)
    assert av2["ready"] is False
    assert any("重叠" in m for m in av2["issues"])

    # 3. Dedicated writable isolated directory -> ready=True
    iso_home = tmp_path / "isolated-codex-home"
    iso_home.mkdir()
    s_ok = replace(settings, studio_codex_bin=str(fake_cli), studio_codex_home=str(iso_home))
    av3 = studio_codex.check_codex_availability(s_ok)
    assert av3["ready"] is True, av3
    assert av3["isolated_home"] is True


def test_r3_4_transient_network_error_with_cannot_resume_phrase_never_replaces_thread(
    client, settings, tmp_path: Path
):
    p1 = _make_persona(client, "错误码优先分类")
    cid = studio_creations.create_creation(settings, p1, title="不误换线程作品")["id"]

    mode_file = tmp_path / "mode.txt"
    mode_file.write_text("seed", encoding="utf-8")
    calls_log = tmp_path / "calls.jsonl"

    fake_cli = _write_fake_cli(
        tmp_path / "fake-codex-r3-4",
        f"""
import json, sys
from pathlib import Path
argv = sys.argv[1:]
mode = Path({json.dumps(str(mode_file))}).read_text(encoding="utf-8").strip()
is_resume = "resume" in argv
with Path({json.dumps(str(calls_log))}).open("a", encoding="utf-8") as f:
    f.write(json.dumps({{"is_resume": is_resume, "mode": mode}}) + "\\n")

if mode == "network_conflict" and is_resume:
    # Exact reproduction from audit: structured network_error + message containing "cannot resume thread"
    print(json.dumps({{
        "type": "turn.failed",
        "error": {{"code": "network_error", "message": "cannot resume thread: temporary network timeout"}},
    }}))
    sys.exit(1)

if mode == "unknown_code_conflict" and is_resume:
    # Unknown structured code MUST also stay conservative and NOT replace thread
    print(json.dumps({{
        "type": "turn.failed",
        "error": {{"code": "unexpected_backend_glitch", "message": "thread not found maybe"}},
    }}))
    sys.exit(1)

if mode == "confirmed_lost" and is_resume:
    print(json.dumps({{
        "type": "turn.failed",
        "error": {{"code": "thread_not_found", "message": "thread not found"}},
    }}))
    sys.exit(1)

tid = "thr_r3_gen1" if mode == "seed" else "thr_r3_gen2"
print(json.dumps({{"type": "thread.started", "thread_id": tid}}))
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": f"ok:{{tid}}"}}}}))
""",
    )
    home = tmp_path / "iso_home"
    home.mkdir()
    s = replace(settings, studio_codex_bin=str(fake_cli), studio_codex_home=str(home), studio_codex_daily_limit=10)

    # Turn 1: seed gen 1
    r1 = studio_codex.ask_codex(s, cid, persona_id=p1, message="首轮", mode="discuss", background=False)
    assert r1["turn"]["status"] == "completed"
    assert studio_codex.get_codex_status(s, cid)["active_thread_id"] == "thr_r3_gen1"

    # Turn 2: network_error + "cannot resume thread: temporary network timeout" -> MUST fail & keep gen 1!
    mode_file.write_text("network_conflict", encoding="utf-8")
    r2 = studio_codex.ask_codex(s, cid, persona_id=p1, message="网络波动", mode="edit", background=False)
    assert r2["turn"]["status"] == "failed", r2
    st2 = studio_codex.get_codex_status(s, cid)
    assert st2["active_thread_id"] == "thr_r3_gen1"
    assert st2["thread_generation"] == 1

    # Turn 3: unknown structured code -> MUST fail conservatively & keep gen 1!
    mode_file.write_text("unknown_code_conflict", encoding="utf-8")
    r3 = studio_codex.ask_codex(s, cid, persona_id=p1, message="未知错误码", mode="discuss", background=False)
    assert r3["turn"]["status"] == "failed", r3
    st3 = studio_codex.get_codex_status(s, cid)
    assert st3["active_thread_id"] == "thr_r3_gen1"
    assert st3["thread_generation"] == 1

    # Turn 4: confirmed thread_not_found code -> hands off to gen 2
    mode_file.write_text("confirmed_lost", encoding="utf-8")
    r4 = studio_codex.ask_codex(s, cid, persona_id=p1, message="确认丢失", mode="discuss", background=False)
    assert r4["turn"]["status"] == "completed", r4
    st4 = studio_codex.get_codex_status(s, cid)
    assert st4["active_thread_id"] == "thr_r3_gen2"
    assert st4["thread_generation"] == 2

    # Verify Turn 2 and Turn 3 each made ONLY ONE resume call (never silently retried with exec!)
    calls = [json.loads(ln) for ln in calls_log.read_text(encoding="utf-8").splitlines()]
    assert len(calls) == 5  # seed(1) + net(1) + unknown(1) + lost_resume(1) + handoff_exec(1)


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
