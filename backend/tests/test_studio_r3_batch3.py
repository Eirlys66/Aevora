"""Review-3 Batch 3 regression tests:
- #3 (P1 · R4): Deploy template includes PrivateNetwork=yes, CPUQuota=100%, and distinguishes
  systemd Environment="KEY=VALUE" vs EnvironmentFile KEY=VALUE syntax.
- #6 (P2 · R7): Production health endpoint (both direct & Unix-socket preview daemon) executes
  real runtime browser self-probe, rejects an executable stub that fails to launch Chromium,
  and forwards chromium_executable & runtime_verified.
"""
from __future__ import annotations

import stat
import threading
from dataclasses import replace
from pathlib import Path

from app.services import studio_preview
from studio_preview_service.server import _PreviewServer

REPO_ROOT = Path(__file__).resolve().parents[2]
DEPLOY_DOC = REPO_ROOT / "docs" / "proposals" / "工作区A3独立预览与图片依赖部署操作单.md"


def test_r3_3_deploy_template_restores_network_and_cpu_limits_and_env_syntax():
    text = DEPLOY_DOC.read_text(encoding="utf-8")
    assert "PrivateNetwork=yes" in text
    assert "CPUQuota=100%" in text
    assert "EnvironmentFile" in text
    assert 'Environment="AEVORA_STUDIO_PREVIEW_SOCKET=/run/aevora-preview/preview.sock"' in text
    assert "AEVORA_STUDIO_PREVIEW_SOCKET=/run/aevora-preview/preview.sock" in text


def test_r3_6_health_check_runs_real_runtime_probe_and_rejects_broken_executable_stub(
    settings, tmp_path: Path
):
    # Create an executable stub at the expected Chromium path that exits 1 (has +x bit, cannot launch!)
    fake_cache = tmp_path / "broken-browsers"
    fake_bin = fake_cache / "chromium_headless_shell-9999" / "chrome-headless-shell-linux64" / "chrome-headless-shell"
    fake_bin.parent.mkdir(parents=True)
    fake_bin.write_text("#!/bin/sh\necho broken_browser >&2\nexit 1\n", encoding="utf-8")
    fake_bin.chmod(fake_bin.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    # 1. Direct mode self_check MUST execute real probe and report ok=False, engine_ready=False, runtime_verified=False
    s_broken = replace(settings, studio_preview_browsers_path=str(fake_cache), studio_preview_socket="")
    res_direct = studio_preview.self_check(s_broken)
    assert res_direct["has_chromium"] is True
    assert res_direct["chromium_executable"] == str(fake_bin)
    assert res_direct["runtime_verified"] is False
    assert res_direct["engine_ready"] is False
    assert res_direct["ok"] is False

    # 2. Socket daemon health MUST also run real probe and forward chromium_executable & runtime_verified=False
    sock_path = tmp_path / "broken.sock"
    srv = _PreviewServer(
        str(sock_path),
        browsers_path=str(fake_cache),
        allowed_snapshot_root=tmp_path / "in",
        allowed_output_root=tmp_path / "out",
        max_memory_mb=512,
    )
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        res_sock = studio_preview.self_check(replace(settings, studio_preview_socket=str(sock_path)))
        assert res_sock["socket_reachable"] is True
        assert res_sock["chromium_executable"] == str(fake_bin)
        assert res_sock["runtime_verified"] is False
        assert res_sock["engine_ready"] is False
        assert res_sock["ok"] is False
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=3.0)

    # 3. Live healthy socket with real Chromium cache forwards runtime_verified=True & chromium_executable
    real_browsers = studio_preview.resolve_browsers_path(settings)
    if real_browsers is not None and studio_preview._find_chromium_executable(real_browsers) is not None:
        good_sock = tmp_path / "good.sock"
        good_srv = _PreviewServer(
            str(good_sock),
            browsers_path=str(real_browsers),
            allowed_snapshot_root=tmp_path / "in",
            allowed_output_root=tmp_path / "out",
            max_memory_mb=512,
        )
        tg = threading.Thread(target=good_srv.serve_forever, daemon=True)
        tg.start()
        try:
            res_good = studio_preview.self_check(replace(settings, studio_preview_socket=str(good_sock)))
            assert res_good["ok"] is True, res_good
            assert res_good["runtime_verified"] is True
            assert res_good["engine_ready"] is True
            assert res_good["sandbox_enabled"] is True
            assert res_good["chromium_executable"] is not None
        finally:
            good_srv.shutdown()
            good_srv.server_close()
            tg.join(timeout=3.0)

