"""Recheck Batch C regression tests:
- R4: Verify deploy ops doc template flags match real `studio_preview_service.server --help`
      and contain no legacy `aevora-runner` or `--allowed-snapshot-root` mismatches.
- R7: Empty `chromium-empty` directory MUST report `has_chromium=False`, `engine_ready=False`, `ok=False`;
      real Chromium binary + cached minimal static-page self-probe reports `runtime_verified=True`.
"""
from __future__ import annotations

import subprocess
import sys
from dataclasses import replace
from pathlib import Path

from app.services import studio_preview

REPO_ROOT = Path(__file__).resolve().parents[2]
DEPLOY_DOC = REPO_ROOT / "docs" / "proposals" / "工作区A3独立预览与图片依赖部署操作单.md"


def test_r4_deploy_doc_flags_match_real_preview_server_cli_and_no_legacy_mismatches():
    doc_text = DEPLOY_DOC.read_text(encoding="utf-8")
    # Must NOT mix legacy aevora-runner or non-existent --allowed-* flags
    assert "aevora-runner" not in doc_text
    assert "--allowed-snapshot-root" not in doc_text
    assert "--allowed-output-root" not in doc_text
    assert "--snapshot-root /srv/aevora-preview/exchange/in" in doc_text
    assert "--output-root /srv/aevora-preview/exchange/out" in doc_text
    assert "User=aevora-preview" in doc_text

    # Verify real CLI --help accepts every flag documented in the template
    proc = subprocess.run(
        [sys.executable, "-m", "studio_preview_service.server", "--help"],
        cwd=str(REPO_ROOT / "backend"),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    for flag in ("--socket", "--browsers-path", "--snapshot-root", "--output-root", "--max-memory-mb"):
        assert flag in proc.stdout, f"missing CLI flag {flag} in --help"


def test_r7_empty_chromium_dir_rejected_and_real_engine_probe_caches_verified_result(settings, tmp_path: Path):
    # 1. Empty `chromium-empty` dir MUST NOT be reported as engine_ready!
    fake_cache = tmp_path / "fake-browsers"
    (fake_cache / "chromium-empty").mkdir(parents=True)
    s_empty = replace(settings, studio_preview_browsers_path=str(fake_cache), studio_preview_socket="")
    res_empty = studio_preview.self_check(s_empty)
    assert res_empty["ok"] is False, res_empty
    assert res_empty["has_chromium"] is False, res_empty
    assert res_empty["engine_ready"] is False, res_empty
    assert res_empty["chromium_executable"] is None

    # 2. Real Chromium cache passes executable check + cached minimal static-page self-probe
    real_browsers = studio_preview.resolve_browsers_path(settings)
    if real_browsers is not None and studio_preview._find_chromium_executable(real_browsers) is not None:
        probe = studio_preview.probe_preview_engine(settings, force=True)
        assert probe["runtime_verified"] is True, probe
        assert probe["sandbox_enabled"] is True, probe
        health = studio_preview.self_check(settings)
        assert health["ok"] is True, health
        assert health["engine_ready"] is True
        assert health["runtime_verified"] is True
        assert health["chromium_executable"] is not None

