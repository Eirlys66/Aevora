"""Dedicated tests for user-specified per-persona Codex model & reasoning effort:
- No defaults on new/old personas, zero-creation usable, strict paired validation,
  catalog unavailable / delisted / incompatible combination rejection (0 quota, 0 failures).
- Rejects override fields in both daily_studio_tools and HTTP turn API.
- Real fake-CLI subprocess argv capture for discuss & edit initial exec, exec resume,
  thread-lost handoff mid-turn config change (A stays A in-turn, next turn uses B),
  and honest runtime verification badges (user_specified / verified / mismatch).
"""
from __future__ import annotations

import json
import os
import stat
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from app.api.deps import settings_dep
from app.errors import Conflict, InvalidRequest
from app.services import (
    daily_executor,
    daily_studio_tools,
    studio_codex,
    studio_controls,
    studio_creations,
)


@pytest.fixture(autouse=True)
def _isolated_exec_root(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(daily_executor, "ENV_ROOT", tmp_path / "aevora-env")


def _make_persona(client, label: str) -> str:
    r = client.post("/api/daily/personas", json={"label": label})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _setup_fake_codex_env(tmp_path: Path, settings, *, emit_actual: tuple[str, str] | None = None):
    codex_home = tmp_path / "studio-codex-home"
    codex_home.mkdir(parents=True, exist_ok=True)
    os.chmod(codex_home, 0o700)
    (codex_home / "models_cache.json").write_text(
        json.dumps({
            "models": [
                {
                    "id": "gpt-5-codex",
                    "displayName": "GPT-5 Codex",
                    "supportedReasoningEfforts": [
                        {"reasoningEffort": "medium"},
                        {"reasoningEffort": "high"},
                    ],
                },
                {
                    "id": "gpt-5-mini",
                    "displayName": "GPT-5 Mini",
                    "supportedReasoningEfforts": [
                        {"reasoningEffort": "low"},
                        {"reasoningEffort": "medium"},
                    ],
                },
            ]
        }),
        encoding="utf-8",
    )
    argv_log = tmp_path / "codex_argv.jsonl"
    fake_bin = tmp_path / "fake-codex"
    actual_m, actual_e = emit_actual if emit_actual else ("", "")
    fake_bin.write_text(
        f"#!{sys.executable}\n"
        "import json, sys, os\n"
        f"log_path = {str(argv_log)!r}\n"
        "with open(log_path, 'a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps(sys.argv[1:], ensure_ascii=False) + '\\n')\n"
        f"am, ae = {actual_m!r}, {actual_e!r}\n"
        "ev = {'type': 'thread.started', 'thread_id': 'thr_real_cli_1'}\n"
        "if am: ev['model'] = am\n"
        "if ae: ev['reasoning_effort'] = ae\n"
        "print(json.dumps(ev), flush=True)\n"
        "print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'cli ok'}}), flush=True)\n",
        encoding="utf-8",
    )
    fake_bin.chmod(fake_bin.stat().st_mode | stat.S_IXUSR)
    s = replace(
        settings,
        studio_codex_enabled=True,
        studio_codex_bin=str(fake_bin),
        studio_codex_home=str(codex_home),
    )
    return s, codex_home, argv_log


def test_model_config_no_defaults_strict_validation_and_persona_isolation(client, settings, tmp_path: Path):
    s, codex_home, _ = _setup_fake_codex_env(tmp_path, settings)
    client.app.dependency_overrides[settings_dep] = lambda: s
    try:
        p_a = _make_persona(client, "人格甲")
        p_b = _make_persona(client, "人格乙")

        # 1. Catalog endpoint returns studio's own models without defaults
        r_cat = client.get("/api/studio/codex/catalog")
        assert r_cat.status_code == 200, r_cat.text
        cat = r_cat.json()
        assert cat["available"] is True
        assert [m["id"] for m in cat["models"]] == ["gpt-5-codex", "gpt-5-mini"]

        # 2. Fresh persona has NULL model & effort, cannot delegate even with 0 creations
        r_get = client.get(f"/api/studio/personas/{p_a}/controls")
        assert r_get.status_code == 200
        d0 = r_get.json()
        assert d0["codex_model"] is None
        assert d0["codex_reasoning_effort"] is None
        assert d0["codex_config_valid"] is False
        assert d0["can_delegate"] is False
        assert d0["block_message"] == "当前没有可用的用户指定执行配置，请等待用户设置，无需重试。"

        # 3. Reject partial, unknown, incompatible, non-string values
        for bad_body in (
            {"codex_model": "gpt-5-codex"},
            {"codex_reasoning_effort": "high"},
            {"codex_model": "gpt-5-codex", "codex_reasoning_effort": ""},
            {"codex_model": "unknown-model", "codex_reasoning_effort": "high"},
            {"codex_model": "gpt-5-codex", "codex_reasoning_effort": "low"},  # incompatible!
            {"codex_model": "gpt-5-mini", "codex_reasoning_effort": "high"},  # incompatible!
            {"codex_model": 123, "codex_reasoning_effort": "high"},
        ):
            r_bad = client.patch(f"/api/studio/personas/{p_a}/controls", json=bad_body)
            assert r_bad.status_code == 422, f"Expected 422 for {bad_body}, got {r_bad.status_code}: {r_bad.text}"

        # 4. Saving quota/switch alone MUST NOT fill model/effort
        r_q = client.patch(f"/api/studio/personas/{p_a}/controls", json={"daily_delegation_limit": 7})
        assert r_q.status_code == 200
        assert r_q.json()["codex_model"] is None and r_q.json()["codex_reasoning_effort"] is None

        # 5. Unconfigured delegation rejected with 0 quota & 0 failures
        cid_a = studio_creations.create_creation(s, p_a, title="甲作品")["id"]
        with pytest.raises(Conflict) as ei:
            studio_codex.ask_codex(s, cid_a, persona_id=p_a, message="hi", request_id="u1", background=False)
        assert ei.value.detail["code_hint"] == "codex_config_required"
        st_a = studio_controls.get_persona_studio_status(s, p_a, include_host_check=False)
        assert st_a["daily_used"] == 0 and st_a["consecutive_failures"] == 0

        # 6. Save valid pair for A -> B remains unconfigured!
        r_ok = client.patch(
            f"/api/studio/personas/{p_a}/controls",
            json={"codex_model": "gpt-5-codex", "codex_reasoning_effort": "high"},
        )
        assert r_ok.status_code == 200, r_ok.text
        assert r_ok.json()["codex_model"] == "gpt-5-codex"
        assert r_ok.json()["codex_reasoning_effort"] == "high"
        assert r_ok.json()["codex_config_valid"] is True

        st_b = studio_controls.get_persona_studio_status(s, p_b, include_host_check=False)
        assert st_b["codex_model"] is None and st_b["codex_config_valid"] is False

        # 7. Override attempts via tool and HTTP API are strictly rejected
        with pytest.raises(InvalidRequest):
            daily_studio_tools.execute_tool(
                s, p_a, "ask_codex",
                {"creation_id": cid_a, "message": "hi", "model": "gpt-5-mini"},
            )
        r_api_ovr = client.post(
            f"/api/studio/creations/{cid_a}/codex/turns",
            json={"persona_id": p_a, "message": "hi", "mode": "discuss", "codex_model": "gpt-5-mini"},
        )
        assert r_api_ovr.status_code == 422

        # 8. Delisting saved model in catalog immediately blocks new delegation (0 quota, 0 failures)
        (codex_home / "models_cache.json").write_text(
            json.dumps({"models": [{"id": "gpt-5-mini", "supportedReasoningEfforts": [{"reasoningEffort": "low"}]}]}),
            encoding="utf-8",
        )
        with pytest.raises(Conflict) as ei_delist:
            studio_codex.ask_codex(s, cid_a, persona_id=p_a, message="delisted", request_id="u2", background=False)
        assert ei_delist.value.detail["code_hint"] == "codex_config_required"
        assert ei_delist.value.detail["codex_config_issue"] == "model_unavailable"
        st_a2 = studio_controls.get_persona_studio_status(s, p_a, include_host_check=False)
        assert st_a2["daily_used"] == 0 and st_a2["consecutive_failures"] == 0
    finally:
        client.app.dependency_overrides.pop(settings_dep, None)


def test_real_cli_argv_explicit_model_effort_on_exec_resume_and_midturn_change(client, settings, tmp_path: Path):
    s, _, argv_log = _setup_fake_codex_env(tmp_path, settings, emit_actual=None)
    p = _make_persona(client, "真实参数人格")
    studio_controls.update_persona_studio_controls(
        s, p, daily_delegation_limit=10, codex_model="gpt-5-codex", codex_reasoning_effort="high",
    )
    cid = studio_creations.create_creation(s, p, title="参数作品")["id"]

    # 1. Discuss initial exec -> explicit -m & -c & --sandbox read-only, badge == user_specified
    r1 = studio_codex.ask_codex(s, cid, persona_id=p, message="discuss 1", mode="discuss", request_id="c1", background=False)
    assert r1["turn"]["status"] == "completed"
    assert r1["turn"]["codex_model"] == "gpt-5-codex"
    assert r1["turn"]["codex_reasoning_effort"] == "high"
    assert r1["turn"]["config_verification"] == "user_specified"

    # 2. Discuss resume -> explicit -m & -c & --sandbox read-only & resume thr_real_cli_1
    r2 = studio_codex.ask_codex(s, cid, persona_id=p, message="discuss 2", mode="discuss", request_id="c2", background=False)
    assert r2["turn"]["status"] == "completed"

    # 3. Edit resume -> explicit -m & -c & --sandbox workspace-write & resume thr_real_cli_1
    r3 = studio_codex.ask_codex(s, cid, persona_id=p, message="edit 1", mode="edit", request_id="c3", background=False)
    assert r3["turn"]["status"] == "completed"

    lines = [json.loads(x) for x in argv_log.read_text(encoding="utf-8").splitlines() if x.strip()]
    assert len(lines) == 3
    # Initial discuss exec
    assert lines[0][:7] == ["exec", "--sandbox", "read-only", "-m", "gpt-5-codex", "-c", 'model_reasoning_effort="high"']
    assert "resume" not in lines[0]
    # Resume discuss
    assert lines[1][:9] == ["exec", "--sandbox", "read-only", "-m", "gpt-5-codex", "-c", 'model_reasoning_effort="high"', "resume", "thr_real_cli_1"]
    # Resume edit
    assert lines[2][:9] == ["exec", "--sandbox", "workspace-write", "-m", "gpt-5-codex", "-c", 'model_reasoning_effort="high"', "resume", "thr_real_cli_1"]

    # 4. Mid-turn config switch A -> B during thread-lost handoff:
    #    Turn 4's handoff retry MUST STILL use A; Turn 5 (same creation!) MUST use B!
    seen_calls: list[tuple[str | None, str, str]] = []

    def handoff_runner(**kw):
        seen_calls.append((kw["thread_id"], kw["codex_model"], kw["codex_reasoning_effort"]))
        if len(seen_calls) == 1:
            # User changes persona config to B while Turn 4 is in progress!
            studio_controls.update_persona_studio_controls(
                s, p, codex_model="gpt-5-mini", codex_reasoning_effort="low",
            )
            raise studio_codex.ThreadLostError("thread_not_found")
        return {
            "reply": "ok",
            "thread_id": f"thr_new_{len(seen_calls)}",
            "interrupted": False,
            "actual_model": kw["codex_model"],
            "actual_reasoning_effort": kw["codex_reasoning_effort"],
        }

    r4 = studio_codex.ask_codex(
        s, cid, persona_id=p, message="handoff turn", mode="discuss", request_id="c4", background=False, runner=handoff_runner,
    )
    assert r4["turn"]["codex_model"] == "gpt-5-codex"
    assert r4["turn"]["codex_reasoning_effort"] == "high"
    assert r4["turn"]["config_verification"] == "verified"
    assert seen_calls[0] == ("thr_real_cli_1", "gpt-5-codex", "high")
    assert seen_calls[1] == (None, "gpt-5-codex", "high")  # Handoff STILL used A!

    r5 = studio_codex.ask_codex(
        s, cid, persona_id=p, message="next turn", mode="discuss", request_id="c5", background=False, runner=handoff_runner,
    )
    assert r5["turn"]["codex_model"] == "gpt-5-mini"
    assert r5["turn"]["codex_reasoning_effort"] == "low"
    assert seen_calls[2][1:] == ("gpt-5-mini", "low")  # Next turn used B!

    # 5. Runtime mismatch detection
    def mismatch_runner(**kw):
        return {
            "reply": "ok",
            "thread_id": "thr_mm",
            "interrupted": False,
            "actual_model": "gpt-5-codex",
            "actual_reasoning_effort": "high",
        }

    r6 = studio_codex.ask_codex(
        s, cid, persona_id=p, message="mm", mode="discuss", request_id="c6", background=False, runner=mismatch_runner,
    )
    assert r6["turn"]["config_verification"] == "mismatch"
    assert "模型不一致" in (r6["turn"]["config_mismatch_detail"] or "")
    assert "思考等级不一致" in (r6["turn"]["config_mismatch_detail"] or "")


def test_read_rollout_actual_model_effort_uses_latest_turn_context_and_rejects_traversal(tmp_path):
    import json
    from app.services.studio_codex import _read_rollout_actual_model_effort

    codex_home = tmp_path / "studio-codex"
    tid = "01a2945a-ebb0-7410-b868-64ee1ca55b53"
    rollout_dir = codex_home / "sessions" / "2026" / "12" / "21"
    rollout_dir.mkdir(parents=True)
    rollout_file = rollout_dir / f"rollout-2026-12-21T00-48-37-{tid}.jsonl"
    rollout_file.write_text(
        "\n".join([
            json.dumps({"type": "session_meta", "payload": {"id": tid}}),
            json.dumps({"type": "turn_context", "payload": {"model": "gpt-6-astra", "effort": "high"}}),
            json.dumps({"type": "turn_context", "payload": {"model": "gpt-6-sol", "effort": "medium"}}),
        ]) + "\n",
        encoding="utf-8",
    )

    assert _read_rollout_actual_model_effort(str(codex_home), tid) == ("gpt-6-sol", "medium")
    assert _read_rollout_actual_model_effort(str(codex_home), "nonexistent-tid") == (None, None)
    assert _read_rollout_actual_model_effort(str(codex_home), "../escape") == (None, None)
