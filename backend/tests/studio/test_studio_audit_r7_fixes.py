"""Regression tests for all 6 audit findings on bc36c1e:
- P1-1: Slow/silent Codex catalog probe NEVER holds SQLite write lock or blocks user pause,
        and enforces an interruptible hard timeout on stalled subprocesses.
- P1-2: User interrupt endpoint rejects missing turn_id (422) and stale turn_id (turn_mismatch),
        preventing accidental interruption of a newly started turn.
- P1-3: Semantic placeholders (default/auto/none/inherit/system) are stripped from catalog and
        rejected on save/admission; refresh=True bypasses models_cache.json to probe live.
- P2-2: Failed last-quota delegation does NOT create a false Starcore quota-exhausted notice;
        raising daily limit clears an existing quota-exhausted notice.
- P2-3: scripts/aevora-exec inner script succeeds with AEVORA_RO_SUBPATHS unset AND remounts
        creations read-only when AEVORA_RO_SUBPATHS=creations.
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from app.api.deps import settings_dep
from app.errors import Conflict
from app.services import (
    daily_executor,
    notifications,
    studio_codex,
    studio_controls,
    studio_creations,
)

REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(autouse=True)
def _isolated_exec_root(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(daily_executor, "ENV_ROOT", tmp_path / "aevora-env")


def _make_persona(client, label: str) -> str:
    r = client.post("/api/daily/personas", json={"label": label})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def test_p1_1_slow_silent_catalog_never_blocks_pause_or_locks_db(client, settings, tmp_path: Path):
    codex_home = tmp_path / "slow-codex-home"
    codex_home.mkdir()
    os.chmod(codex_home, 0o700)
    # Silent binary that sleeps 7s with zero stdout (simulates stalled Codex app-server)
    slow_bin = tmp_path / "slow-codex"
    slow_bin.write_text(f"#!{sys.executable}\nimport time; time.sleep(7)\n", encoding="utf-8")
    slow_bin.chmod(slow_bin.stat().st_mode | stat.S_IXUSR)

    s_slow = replace(
        settings,
        studio_codex_enabled=True,
        studio_codex_bin=str(slow_bin),
        studio_codex_home=str(codex_home),
    )
    client.app.dependency_overrides[settings_dep] = lambda: s_slow
    try:
        pid = _make_persona(client, "防锁死人格")
        cid = studio_creations.create_creation(s_slow, pid, title="防锁死作品")["id"]

        ask_err: list[Exception] = []
        ask_started = threading.Event()

        def _bg_ask():
            ask_started.set()
            try:
                studio_codex.ask_codex(
                    s_slow, cid, persona_id=pid, message="try", request_id="slow1", background=False,
                )
            except Exception as exc:
                ask_err.append(exc)

        th = threading.Thread(target=_bg_ask, daemon=True)
        th.start()
        assert ask_started.wait(timeout=2)
        time.sleep(0.25)

        # User pauses WHILE slow catalog probe is running -> MUST succeed fast with ZERO DB lock!
        t0 = time.monotonic()
        r_pause = client.patch(f"/api/studio/personas/{pid}/controls", json={"enabled": False})
        elapsed_pause = time.monotonic() - t0
        assert r_pause.status_code == 200, r_pause.text
        assert r_pause.json()["enabled"] is False
        assert elapsed_pause < 2.0, f"Pause took too long ({elapsed_pause:.2f}s) during slow catalog probe"

        # Background ask_codex MUST hit the hard timeout (< 6s, never 7s) and fail cleanly without accepting
        th.join(timeout=6.0)
        assert not th.is_alive(), "Catalog probe failed to enforce hard timeout on silent subprocess"
        assert ask_err and isinstance(ask_err[0], Conflict)
        assert studio_controls.get_persona_studio_status(s_slow, pid, include_host_check=False, include_catalog_check=False)["enabled"] is False
    finally:
        client.app.dependency_overrides.pop(settings_dep, None)


def test_p1_2_user_interrupt_endpoint_requires_turn_id_and_rejects_stale(client, settings, monkeypatch):
    monkeypatch.setattr(
        studio_codex,
        "STUDIO_CATALOG_PROVIDER",
        lambda _s, refresh=False: {
            "available": True,
            "models": [{"id": "gpt-5-codex", "name": "GPT-5 Codex", "reasoning_efforts": ["high"]}],
            "error": "",
        },
    )
    s_on = replace(settings, studio_codex_enabled=True)
    client.app.dependency_overrides[settings_dep] = lambda: s_on
    try:
        pid = _make_persona(client, "中断绑定人格")
        studio_controls.update_persona_studio_controls(
            s_on, pid, codex_model="gpt-5-codex", codex_reasoning_effort="high",
        )
        cid = studio_creations.create_creation(s_on, pid, title="中断作品")["id"]

        started = threading.Event()
        release = threading.Event()

        def _blocking_runner(**kw):
            started.set()
            while not kw["cancel_event"].is_set() and not release.is_set():
                time.sleep(0.02)
            return {"reply": "stopped", "thread_id": "thr_b", "interrupted": kw["cancel_event"].is_set()}

        res = studio_codex.ask_codex(
            s_on, cid, persona_id=pid, message="turn B", request_id="tb1", background=True, runner=_blocking_runner,
        )
        tb_id = res["turn"]["id"]
        assert started.wait(timeout=3)

        # 1. Missing turn_id for user interrupt -> MUST return 422, leaving B running!
        r_no_tid = client.post(f"/api/studio/creations/{cid}/codex/interrupt", json={"actor": "owner"})
        assert r_no_tid.status_code == 422, r_no_tid.text

        # 2. Stale turn_id -> turn_mismatch, leaving B running!
        r_stale = client.post(
            f"/api/studio/creations/{cid}/codex/interrupt",
            json={"actor": "owner", "turn_id": "cturn_old_a"},
        )
        assert r_stale.status_code == 200 and r_stale.json()["interrupted"] is False
        assert r_stale.json()["reason"] == "turn_mismatch"

        # 3. Exact turn_id -> interrupts B cleanly!
        r_ok = client.post(
            f"/api/studio/creations/{cid}/codex/interrupt",
            json={"actor": "owner", "turn_id": tb_id},
        )
        assert r_ok.status_code == 200 and r_ok.json()["interrupted"] is True
        release.set()
        for _ in range(40):
            if not studio_codex.active_turn_ids():
                break
            time.sleep(0.05)
    finally:
        client.app.dependency_overrides.pop(settings_dep, None)


def test_p1_3_rejects_default_auto_placeholders_and_refresh_bypasses_stale_cache(client, settings, tmp_path: Path):
    codex_home = tmp_path / "p13-home"
    codex_home.mkdir()
    os.chmod(codex_home, 0o700)
    # Cache contains forbidden placeholders default/auto alongside valid gpt-5-codex/high
    (codex_home / "models_cache.json").write_text(
        json.dumps({
            "models": [
                {"id": "default", "supportedReasoningEfforts": [{"reasoningEffort": "high"}]},
                {"id": "auto", "supportedReasoningEfforts": [{"reasoningEffort": "auto"}]},
                {
                    "id": "gpt-5-codex",
                    "supportedReasoningEfforts": [
                        {"reasoningEffort": "auto"},
                        {"reasoningEffort": "default"},
                        {"reasoningEffort": "high"},
                    ],
                },
            ]
        }),
        encoding="utf-8",
    )
    # Failing live binary (simulates live service unreachable when refresh=True)
    dead_bin = tmp_path / "dead-codex"
    dead_bin.write_text(f"#!{sys.executable}\nimport sys; sys.exit(1)\n", encoding="utf-8")
    dead_bin.chmod(dead_bin.stat().st_mode | stat.S_IXUSR)

    s = replace(
        settings,
        studio_codex_enabled=True,
        studio_codex_bin=str(dead_bin),
        studio_codex_home=str(codex_home),
    )
    client.app.dependency_overrides[settings_dep] = lambda: s
    try:
        pid = _make_persona(client, "占位符拒绝人格")

        # 1. Normalized catalog strips default/auto models and default/auto efforts
        cat = studio_codex.get_studio_codex_catalog(s, refresh=False)
        assert cat["available"] is True
        assert [m["id"] for m in cat["models"]] == ["gpt-5-codex"]
        assert cat["models"][0]["reasoning_efforts"] == ["high"]

        # 2. Saving default/auto placeholders is strictly rejected (422)
        for bad_m, bad_e in [("default", "high"), ("auto", "high"), ("gpt-5-codex", "auto"), ("gpt-5-codex", "default")]:
            r = client.patch(
                f"/api/studio/personas/{pid}/controls",
                json={"codex_model": bad_m, "codex_reasoning_effort": bad_e},
            )
            assert r.status_code == 422, f"Expected 422 for ({bad_m}, {bad_e}), got {r.status_code}: {r.text}"

        # 3. refresh=True MUST bypass models_cache.json and probe live (reporting unavailable when live fails!)
        cat_refreshed = studio_codex.get_studio_codex_catalog(s, refresh=True)
        assert cat_refreshed["available"] is False
        assert cat_refreshed["models"] == []
    finally:
        client.app.dependency_overrides.pop(settings_dep, None)


def test_p2_2_failed_last_slot_never_leaves_false_quota_exhausted_starcore_notice(client, settings, monkeypatch):
    monkeypatch.setattr(
        studio_codex,
        "STUDIO_CATALOG_PROVIDER",
        lambda _s, refresh=False: {
            "available": True,
            "models": [{"id": "gpt-5-codex", "name": "GPT-5 Codex", "reasoning_efforts": ["high"]}],
            "error": "",
        },
    )
    s_on = replace(settings, studio_codex_enabled=True)
    pid = _make_persona(client, "额度通知准确人格")
    studio_controls.update_persona_studio_controls(
        s_on, pid, daily_delegation_limit=1, codex_model="gpt-5-codex", codex_reasoning_effort="high",
    )
    cid = studio_creations.create_creation(s_on, pid, title="额度通知作品")["id"]

    # 1. Last slot FAILS -> quota refunded -> MUST have 0 quota_exhausted Starcore notices!
    r_fail = studio_codex.ask_codex(
        s_on, cid, persona_id=pid, message="fail last", request_id="qf1", background=False,
        runner=lambda **kw: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    assert r_fail["turn"]["status"] == "failed"
    assert r_fail["persona_controls"]["daily_remaining"] == 1
    feed1 = notifications.feed(s_on, category="recovered", limit=20)
    assert [x for x in feed1["items"] if x["kind"] == "studio_quota_exhausted" and x["persona_id"] == pid] == []

    # 2. Next turn COMPLETES -> quota truly exhausted -> 1 Starcore notice!
    r_ok = studio_codex.ask_codex(
        s_on, cid, persona_id=pid, message="ok last", request_id="qo1", background=False,
        runner=lambda **kw: {"reply": "ok", "thread_id": "thr_q", "interrupted": False},
    )
    assert r_ok["turn"]["status"] == "completed"
    feed2 = notifications.feed(s_on, category="recovered", limit=20)
    assert len([x for x in feed2["items"] if x["kind"] == "studio_quota_exhausted" and x["persona_id"] == pid]) == 1

    # 3. User raises daily limit to 3 -> stale quota_exhausted notice cleared!
    studio_controls.update_persona_studio_controls(s_on, pid, daily_delegation_limit=3)
    feed3 = notifications.feed(s_on, category="recovered", limit=20)
    assert [x for x in feed3["items"] if x["kind"] == "studio_quota_exhausted" and x["persona_id"] == pid] == []


def test_p2_3_aevora_exec_handles_unset_and_set_ro_subpaths(tmp_path: Path):
    from test_executor_hardening import _inner_script

    tools = tmp_path / "tools"
    tools.mkdir()
    log = tmp_path / "calls.log"
    for cmd in ("mount", "umount"):
        f = tools / cmd
        f.write_text(f"#!/bin/bash\nprintf '{cmd} %s\\n' \"$*\" >> {log}\n", encoding="utf-8")
        f.chmod(0o755)
    setpriv = tools / "setpriv"
    setpriv.write_text("#!/bin/bash\nshift 4\nexec \"$@\"\n", encoding="utf-8")
    setpriv.chmod(0o755)

    (tmp_path / "creations").mkdir()
    ro_conf = tmp_path / "ro.conf"
    ro_conf.write_text("", encoding="utf-8")

    base_env = {
        **os.environ,
        "PATH": f"{tools}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "AEVORA_WORKSPACE": str(tmp_path),
        "AEVORA_EXEC_ROOT": str(tmp_path),
        "AEVORA_RO_CONF": str(ro_conf),
        "AEVORA_ATTACH_MAP": "",
        "AEVORA_DNS_SOURCE": "",
        "AEVORA_DNS_TARGET": "",
        "AEVORA_EXEC_CWD": str(tmp_path),
        "AEVORA_EXEC_CMD": f"printf 'payload\\n' >> {log}",
        "AEVORA_EXEC_PROBE_PORT": "0",
    }
    base_env.pop("AEVORA_RO_SUBPATHS", None)

    # 1. Unset AEVORA_RO_SUBPATHS succeeds under set -u
    r1 = subprocess.run(["/bin/bash", "-euc", _inner_script()], env=base_env, capture_output=True, text=True)
    assert r1.returncode == 0, r1.stderr

    # 2. AEVORA_RO_SUBPATHS=creations remounts creations read-only before payload
    log.write_text("", encoding="utf-8")
    env_ro = {**base_env, "AEVORA_RO_SUBPATHS": "creations"}
    r2 = subprocess.run(["/bin/bash", "-euc", _inner_script()], env=env_ro, capture_output=True, text=True)
    assert r2.returncode == 0, r2.stderr
    calls = log.read_text(encoding="utf-8").splitlines()
    target_dir = str(tmp_path / "creations")
    assert f"mount --bind {target_dir} {target_dir}" in calls
    assert f"mount -o remount,bind,ro {target_dir}" in calls
    assert calls[-1] == "payload"


def test_r8_p1_get_controls_returns_immediately_even_when_codex_catalog_stalls(client, settings, tmp_path: Path):
    codex_home = tmp_path / "r8-slow-home"
    codex_home.mkdir()
    os.chmod(codex_home, 0o700)
    slow_bin = tmp_path / "r8-slow-codex"
    slow_bin.write_text(f"#!{sys.executable}\nimport time; time.sleep(7)\n", encoding="utf-8")
    slow_bin.chmod(slow_bin.stat().st_mode | stat.S_IXUSR)

    s_slow = replace(
        settings,
        studio_codex_enabled=True,
        studio_codex_bin=str(slow_bin),
        studio_codex_home=str(codex_home),
    )
    client.app.dependency_overrides[settings_dep] = lambda: s_slow
    try:
        pid = _make_persona(client, "快速读取控制状态人格")
        t0 = time.monotonic()
        r = client.get(f"/api/studio/personas/{pid}/controls")
        elapsed = time.monotonic() - t0
        assert r.status_code == 200, r.text
        assert elapsed < 1.0, f"GET /controls blocked on slow catalog ({elapsed:.2f}s)"
        data = r.json()
        assert data["enabled"] is True
        assert data["running_task_count"] == 0
        assert data["pending_delivery_count"] == 0
    finally:
        client.app.dependency_overrides.pop(settings_dep, None)


def test_r8_p2_refresh_catalog_takes_precedence_over_stale_models_cache_for_save_and_admission(
    client, settings, tmp_path: Path
):
    codex_home = tmp_path / "r8-refresh-home"
    codex_home.mkdir()
    os.chmod(codex_home, 0o700)
    # Stale models_cache.json has ONLY model-old-a
    (codex_home / "models_cache.json").write_text(
        json.dumps({
            "models": [
                {"id": "model-old-a", "displayName": "Old A", "supportedReasoningEfforts": [{"reasoningEffort": "high"}]},
            ]
        }),
        encoding="utf-8",
    )

    # Live app-server returns ONLY model-new-b (model-old-a has been delisted!)
    live_bin = tmp_path / "r8-live-codex"
    live_bin.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    obj = json.loads(line)\n"
        "    m = obj.get('method')\n"
        "    if m == 'initialize':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': obj['id'], 'result': {}}), flush=True)\n"
        "    elif m == 'model/list':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': obj['id'], 'result': {'data': [{'model': 'model-new-b', 'displayName': 'New B', 'supportedReasoningEfforts': [{'reasoningEffort': 'medium'}]}]}}), flush=True)\n"
        "        break\n",
        encoding="utf-8",
    )
    live_bin.chmod(live_bin.stat().st_mode | stat.S_IXUSR)

    s_live = replace(
        settings,
        studio_codex_enabled=True,
        studio_codex_bin=str(live_bin),
        studio_codex_home=str(codex_home),
    )
    client.app.dependency_overrides[settings_dep] = lambda: s_live
    try:
        p1 = _make_persona(client, "刷新选新人格")
        p2 = _make_persona(client, "旧模型已下架人格")

        # Before refresh, p2 saved model-old-a from stale cache
        r_old_save = client.patch(
            f"/api/studio/personas/{p2}/controls",
            json={"codex_model": "model-old-a", "codex_reasoning_effort": "high"},
        )
        assert r_old_save.status_code == 200, r_old_save.text
        cid2 = studio_creations.create_creation(s_live, p2, title="旧模型作品")["id"]

        # 1. Explicit refresh fetches model-new-b from live app-server
        r_ref = client.get("/api/studio/codex/catalog?refresh=true")
        assert r_ref.status_code == 200, r_ref.text
        assert [m["id"] for m in r_ref.json()["models"]] == ["model-new-b"]

        # 2. User saves model-new-b -> MUST succeed (NOT fall back to stale models_cache.json!)
        r_save_b = client.patch(
            f"/api/studio/personas/{p1}/controls",
            json={"codex_model": "model-new-b", "codex_reasoning_effort": "medium"},
        )
        assert r_save_b.status_code == 200, r_save_b.text
        assert r_save_b.json()["codex_model"] == "model-new-b"

        # 3. Saving delisted model-old-a is now REJECTED (422)
        r_save_a = client.patch(
            f"/api/studio/personas/{p1}/controls",
            json={"codex_model": "model-old-a", "codex_reasoning_effort": "high"},
        )
        assert r_save_a.status_code == 422

        # 4. Delisted model-old-a on p2 is now REJECTED on ask_codex!
        with pytest.raises(Conflict) as ei:
            studio_codex.ask_codex(s_live, cid2, persona_id=p2, message="old", request_id="old1", background=False)
        assert ei.value.detail["code_hint"] == "codex_config_required"
        assert ei.value.detail["codex_config_issue"] == "model_unavailable"
    finally:
        client.app.dependency_overrides.pop(settings_dep, None)


def test_r9_p2_catalog_ttl_expiry_never_falls_back_to_older_models_cache(client, settings, tmp_path: Path):
    codex_home = tmp_path / "r9-ttl-home"
    codex_home.mkdir()
    os.chmod(codex_home, 0o700)
    # Stale models_cache.json has ONLY model-old-a
    (codex_home / "models_cache.json").write_text(
        json.dumps({
            "models": [
                {"id": "model-old-a", "displayName": "Old A", "supportedReasoningEfforts": [{"reasoningEffort": "high"}]},
            ]
        }),
        encoding="utf-8",
    )

    live_bin = tmp_path / "r9-live-codex"
    live_bin.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "if 'app-server' in sys.argv:\n"
        "    for line in sys.stdin:\n"
        "        obj = json.loads(line)\n"
        "        m = obj.get('method')\n"
        "        if m == 'initialize':\n"
        "            print(json.dumps({'jsonrpc': '2.0', 'id': obj['id'], 'result': {}}), flush=True)\n"
        "        elif m == 'model/list':\n"
        "            print(json.dumps({'jsonrpc': '2.0', 'id': obj['id'], 'result': {'data': [{'model': 'model-new-b', 'displayName': 'New B', 'supportedReasoningEfforts': [{'reasoningEffort': 'medium'}]}]}}), flush=True)\n"
        "            break\n",
        encoding="utf-8",
    )
    live_bin.chmod(live_bin.stat().st_mode | stat.S_IXUSR)

    s_live = replace(
        settings,
        studio_codex_enabled=True,
        studio_codex_bin=str(live_bin),
        studio_codex_home=str(codex_home),
    )
    client.app.dependency_overrides[settings_dep] = lambda: s_live
    try:
        pid = _make_persona(client, "过期不回退旧缓存人格")
        cid = studio_creations.create_creation(s_live, pid, title="过期测试作品")["id"]

        # 1. Refresh gets model-new-b and user saves it
        r_ref = client.get("/api/studio/codex/catalog?refresh=true")
        assert r_ref.status_code == 200 and [m["id"] for m in r_ref.json()["models"]] == ["model-new-b"]
        r_save = client.patch(
            f"/api/studio/personas/{pid}/controls",
            json={"codex_model": "model-new-b", "codex_reasoning_effort": "medium"},
        )
        assert r_save.status_code == 200

        # 2. Simulate 61 seconds elapsed -> expire _CATALOG_CACHE entry!
        with studio_codex._CATALOG_CACHE_LOCK:
            for k, (exp, val) in list(studio_codex._CATALOG_CACHE.items()):
                studio_codex._CATALOG_CACHE[k] = (0.0, val)

        # 3. After TTL expiry, catalog MUST re-probe live (NOT fall back to older models_cache.json!)
        cat_after = studio_codex.get_studio_codex_catalog(s_live, refresh=False)
        assert cat_after["available"] is True
        assert [m["id"] for m in cat_after["models"]] == ["model-new-b"]

        # 4. Delegation with model-new-b STILL succeeds after TTL expiry!
        res = studio_codex.ask_codex(
            s_live, cid, persona_id=pid, message="after 61s", request_id="ttl1", background=False,
            runner=lambda **kw: {"reply": "ok", "thread_id": "thr_ttl", "interrupted": False},
        )
        assert res["turn"]["status"] == "completed"
        assert res["turn"]["codex_model"] == "model-new-b"
    finally:
        client.app.dependency_overrides.pop(settings_dep, None)


def test_r10_p2_refreshed_catalog_survives_process_restart_over_stale_models_cache(client, settings, tmp_path: Path):
    codex_home = tmp_path / "r10-restart-home"
    codex_home.mkdir()
    os.chmod(codex_home, 0o700)
    # Stale models_cache.json has ONLY model-old-a
    (codex_home / "models_cache.json").write_text(
        json.dumps({
            "models": [
                {"id": "model-old-a", "displayName": "Old A", "supportedReasoningEfforts": [{"reasoningEffort": "high"}]},
            ]
        }),
        encoding="utf-8",
    )
    live_bin = tmp_path / "r10-live-codex"
    live_bin.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "if 'app-server' in sys.argv:\n"
        "    for line in sys.stdin:\n"
        "        obj = json.loads(line)\n"
        "        m = obj.get('method')\n"
        "        if m == 'initialize':\n"
        "            print(json.dumps({'jsonrpc': '2.0', 'id': obj['id'], 'result': {}}), flush=True)\n"
        "        elif m == 'model/list':\n"
        "            print(json.dumps({'jsonrpc': '2.0', 'id': obj['id'], 'result': {'data': [{'model': 'model-new-b', 'displayName': 'New B', 'supportedReasoningEfforts': [{'reasoningEffort': 'medium'}]}]}}), flush=True)\n"
        "            break\n",
        encoding="utf-8",
    )
    live_bin.chmod(live_bin.stat().st_mode | stat.S_IXUSR)

    s_live = replace(
        settings,
        studio_codex_enabled=True,
        studio_codex_bin=str(live_bin),
        studio_codex_home=str(codex_home),
    )
    client.app.dependency_overrides[settings_dep] = lambda: s_live
    try:
        pid = _make_persona(client, "重启保留目录人格")
        cid = studio_creations.create_creation(s_live, pid, title="重启测试作品")["id"]

        # Process 1: Refresh gets model-new-b and user saves it
        r_ref = client.get("/api/studio/codex/catalog?refresh=true")
        assert r_ref.status_code == 200 and [m["id"] for m in r_ref.json()["models"]] == ["model-new-b"]
        assert (codex_home / "studio_models_cache.json").is_file()
        assert (client.patch(
            f"/api/studio/personas/{pid}/controls",
            json={"codex_model": "model-new-b", "codex_reasoning_effort": "medium"},
        )).status_code == 200

        # Simulate FULL PROCESS RESTART: wipe all in-memory catalog state!
        with studio_codex._CATALOG_CACHE_LOCK:
            studio_codex._CATALOG_CACHE.clear()
            studio_codex._LAST_LIVE_PROBE_WALL.clear()

        # Process 2: Even though stale models_cache.json (model-old-a) is still on disk,
        # new process sees model-new-b (NOT delisted!) and accepts delegation!
        r_ctrl = client.get(f"/api/studio/personas/{pid}/controls")
        assert r_ctrl.status_code == 200
        assert r_ctrl.json()["codex_config_valid"] is True
        assert r_ctrl.json()["codex_model"] == "model-new-b"

        res = studio_codex.ask_codex(
            s_live, cid, persona_id=pid, message="after restart", request_id="rst1", background=False,
            runner=lambda **kw: {"reply": "ok", "thread_id": "thr_rst", "interrupted": False},
        )
        assert res["turn"]["status"] == "completed"
        assert res["turn"]["codex_model"] == "model-new-b"
    finally:
        client.app.dependency_overrides.pop(settings_dep, None)
