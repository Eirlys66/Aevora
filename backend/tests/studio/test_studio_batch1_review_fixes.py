"""Batch 1 regression tests: P0-01 (real Chromium sandbox flags), P1-04 (handoff isolation),
P1-05 (response-level sandbox & direct top-level Chromium isolation), P2-01 (real socket health).
"""
from __future__ import annotations

import io
import json
import os
import shutil
import socket
import subprocess
import threading
import time
from dataclasses import replace
from pathlib import Path

from PIL import Image
import pytest

from app.services import daily_executor, studio_creations, studio_preview, studio_publish
from studio_preview_service.server import _PreviewServer


REPO_ROOT = Path(__file__).resolve().parents[3]
RUNNER_SCRIPT = REPO_ROOT / "scripts" / "studio_preview_runner.mjs"


@pytest.fixture(autouse=True)
def _isolated_exec_root(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(daily_executor, "ENV_ROOT", tmp_path / "aevora-env")


def _make_persona(client, label: str) -> str:
    resp = client.post("/api/daily/personas", json={"label": label})
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _png_bytes(width: int = 32, height: int = 32, color=(30, 140, 220)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# P0-01: Real Chromium launch arguments MUST NOT contain --no-sandbox
# ---------------------------------------------------------------------------

def test_p0_01_real_chromium_launch_flags_enable_native_sandbox(tmp_path: Path, settings):
    browsers = studio_preview.resolve_browsers_path(settings)
    node_bin = shutil.which("node")
    if browsers is None or not node_bin:
        pytest.skip("playwright browsers or node not available")

    snap_dir = tmp_path / "snap"
    out_dir = tmp_path / "out"
    snap_dir.mkdir()
    out_dir.mkdir()
    (snap_dir / "index.html").write_text(
        "<!doctype html><html><head><title>Sandbox Flag Check</title></head><body><h1>Sandbox OK</h1></body></html>",
        encoding="utf-8",
    )

    tmp_root = tmp_path / "env_tmp"
    env = studio_preview._build_isolated_preview_env(tmp_root, browsers, max_memory_mb=512)
    env["DEBUG"] = "pw:browser"

    proc = subprocess.run(
        [
            node_bin,
            str(RUNNER_SCRIPT),
            "--snapshot", str(snap_dir),
            "--output", str(out_dir),
            "--entry", "index.html",
            "--playwright", str(studio_preview.PLAYWRIGHT_MODULE),
            "--timeout", "20000",
        ],
        capture_output=True,
        text=True,
        timeout=35,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}"
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True, payload
    assert payload.get("sandbox_enabled") is True
    assert (out_dir / "desktop.png").is_file()
    assert (out_dir / "mobile.png").is_file()

    launch_lines = [line for line in proc.stderr.splitlines() if "<launching>" in line]
    assert launch_lines, f"expected pw:browser <launching> log in stderr, got: {proc.stderr[:500]}"
    for line in launch_lines:
        assert "--no-sandbox" not in line, f"Chromium still launched with --no-sandbox: {line}"


# ---------------------------------------------------------------------------
# P2-01: self_check probes real socket health (stale socket, missing browser, live)
# ---------------------------------------------------------------------------

def test_p2_01_self_check_distinguishes_stale_socket_missing_browser_and_live_service(tmp_path: Path, settings):
    browsers = studio_preview.resolve_browsers_path(settings)
    if browsers is None:
        pytest.skip("playwright browsers not available")

    # Case 1: Stale/unlistening socket file -> MUST report ok=False
    stale_sock = tmp_path / "stale.sock"
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind(str(stale_sock))
    s.close()
    assert stale_sock.is_socket()
    res_stale = studio_preview.self_check(replace(settings, studio_preview_socket=str(stale_sock)))
    assert res_stale["ok"] is False
    assert res_stale["socket_reachable"] is False
    assert res_stale["sandbox_enabled"] is False
    assert res_stale["issues"]

    # Case 2: Live socket with missing browsers_path -> MUST report ok=False, engine_ready=False
    bad_sock = tmp_path / "bad_browsers.sock"
    bad_srv = _PreviewServer(
        str(bad_sock),
        browsers_path=str(tmp_path / "no-such-browsers"),
        allowed_snapshot_root=tmp_path / "in",
        allowed_output_root=tmp_path / "out",
        max_memory_mb=512,
    )
    t_bad = threading.Thread(target=bad_srv.serve_forever, daemon=True)
    t_bad.start()
    try:
        res_bad = studio_preview.self_check(replace(settings, studio_preview_socket=str(bad_sock)))
        assert res_bad["ok"] is False
        assert res_bad["socket_reachable"] is True
        assert res_bad["engine_ready"] is False
        assert res_bad["issues"]
    finally:
        bad_srv.shutdown()
        bad_srv.server_close()
        t_bad.join(timeout=3.0)

    # Case 3: Live healthy socket -> ok=True, socket_reachable=True, engine_ready=True, sandbox_enabled=True
    good_sock = tmp_path / "good.sock"
    good_srv = _PreviewServer(
        str(good_sock),
        browsers_path=str(browsers),
        allowed_snapshot_root=tmp_path / "in",
        allowed_output_root=tmp_path / "out",
        max_memory_mb=512,
    )
    t_good = threading.Thread(target=good_srv.serve_forever, daemon=True)
    t_good.start()
    try:
        res_good = studio_preview.self_check(replace(settings, studio_preview_socket=str(good_sock)))
        assert res_good["ok"] is True, res_good
        assert res_good["socket_reachable"] is True
        assert res_good["engine_ready"] is True
        assert res_good["sandbox_enabled"] is True
    finally:
        good_srv.shutdown()
        good_srv.server_close()
        t_good.join(timeout=3.0)


# ---------------------------------------------------------------------------
# P1-04: Minimal-permission handoff dir isolates preview daemon from API data/
# ---------------------------------------------------------------------------

def test_p1_04_preview_handoff_isolates_daemon_from_api_private_data(client, settings, tmp_path: Path):
    browsers = studio_preview.resolve_browsers_path(settings)
    if browsers is None:
        pytest.skip("playwright browsers not available")

    p1 = _make_persona(client, "交接隔离")
    created = studio_creations.create_creation(settings, p1, title="独立交接预览")
    cid = created["id"]
    ws_dir = studio_creations.creation_workspace_dir(p1, cid)
    (ws_dir / "index.html").write_text(
        "<!doctype html><html><head><title>Handoff OK</title></head><body><h1>Handoff</h1></body></html>",
        encoding="utf-8",
    )

    exchange_root = tmp_path / "exchange"
    (exchange_root / "in").mkdir(parents=True)
    (exchange_root / "out").mkdir(parents=True)
    sock_path = tmp_path / "handoff.sock"

    # Preview daemon is ONLY allowed to access exchange/in and exchange/out (NOT API's private data/)
    srv = _PreviewServer(
        str(sock_path),
        browsers_path=str(browsers),
        allowed_snapshot_root=exchange_root / "in",
        allowed_output_root=exchange_root / "out",
        max_memory_mb=512,
    )
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        s_handoff = replace(
            settings,
            studio_preview_socket=str(sock_path),
            studio_preview_exchange_dir=str(exchange_root),
        )
        res = studio_preview.preview_creation(s_handoff, cid, persona_id=p1)
        assert res["check_status"] == "passed", res
        assert res["screenshots"]["desktop"] is not None
        assert res["screenshots"]["mobile"] is not None

        # Screenshots were moved back into API private preview dir and temp handoff dirs were cleaned up
        run_id = res["preview_run_id"]
        assert not (exchange_root / "in" / run_id).exists()
        assert not (exchange_root / "out" / run_id).exists()

        # Direct access to API's private snapshot dir is rejected by daemon
        snap_dir = studio_creations.snapshots_root(settings)
        denied = studio_preview._call_preview_socket(
            str(sock_path),
            snapshot_dir=str(snap_dir),
            output_dir=str(exchange_root / "out" / "x"),
            entry_path="index.html",
            timeout_seconds=5,
        )
        assert denied["ok"] is False
        assert denied["error"] == "path_outside_allowed_roots"
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=3.0)


# ---------------------------------------------------------------------------
# P1-05: Response-level CSP sandbox + direct top-level Chromium isolation
# ---------------------------------------------------------------------------

def test_p1_05_sandbox_headers_and_optional_separate_origin(client, settings):
    p1 = _make_persona(client, "沙盒头验证")
    created = studio_creations.create_creation(settings, p1, title="独立沙盒页")
    cid = created["id"]
    ws_dir = studio_creations.creation_workspace_dir(p1, cid)
    (ws_dir / "index.html").write_text(
        "<!doctype html><html><head><title>Sandbox</title></head><body>Hi</body></html>",
        encoding="utf-8",
    )
    snap = studio_creations.create_snapshot(settings, cid, persona_id=p1)
    ticket_info = studio_publish.issue_view_ticket(
        settings, cid, mode="version", version_id=snap["id"], persona_id=p1
    )

    resp = client.get(ticket_info["url"])
    assert resp.status_code == 200
    csp = resp.headers.get("content-security-policy", "")
    assert "sandbox allow-scripts;" in csp
    assert "allow-same-origin" not in csp
    assert "connect-src 'none'" in csp
    assert "form-action 'none'" in csp
    assert resp.headers.get("cross-origin-opener-policy") == "same-origin"

    # Separate origin configuration produces absolute URL on dedicated sandbox origin
    s_sep = replace(settings, studio_sandbox_origin="https://sandbox.aevora.local")
    t_sep = studio_publish.issue_view_ticket(
        s_sep, cid, mode="version", version_id=snap["id"], persona_id=p1
    )
    assert t_sep["url"].startswith("https://sandbox.aevora.local/studio-sandbox/")


def test_p1_05_real_chromium_direct_open_enforces_opaque_origin_and_blocks_storage_and_api(client, settings, tmp_path: Path):
    """Open the creation URL DIRECTLY (top-level tab, NOT inside an iframe) in real Chromium
    against a live FastAPI server and verify response-level CSP sandbox isolates origin, storage, and API.
    """
    browsers = studio_preview.resolve_browsers_path(settings)
    node_bin = shutil.which("node")
    if browsers is None or not node_bin:
        pytest.skip("playwright browsers or node not available")

    import uvicorn

    app = client.app
    p1 = _make_persona(client, "直开沙盒隔离")
    created = studio_creations.create_creation(settings, p1, title="直开隔离测试")
    cid = created["id"]
    ws_dir = studio_creations.creation_workspace_dir(p1, cid)
    (ws_dir / "ok.png").write_bytes(_png_bytes(40, 40))
    (ws_dir / "app.js").write_text("window.__APP_LOADED = 'yes';", encoding="utf-8")
    (ws_dir / "index.html").write_text(
        """<!doctype html>
<html><head><title>Direct Open</title><script src="app.js"></script></head>
<body>
  <img id="pic" src="ok.png" />
  <div id="out"></div>
</body></html>""",
        encoding="utf-8",
    )
    snap = studio_creations.create_snapshot(settings, cid, persona_id=p1)
    ticket_info = studio_publish.issue_view_ticket(
        settings, cid, mode="version", version_id=snap["id"], persona_id=p1
    )

    # Start real uvicorn on ephemeral local port
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    config = uvicorn.Config(app, host="127.0.0.1", port=port, lifespan="off", log_level="error")
    server = uvicorn.Server(config)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    try:
        # Wait for server ready
        for _ in range(50):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.05)

        url = f"http://127.0.0.1:{port}{ticket_info['url']}"
        api_url = f"http://127.0.0.1:{port}/api/studio/gallery"
        probe_js = f"""
import {{ chromium }} from {json.dumps(str(REPO_ROOT / 'frontend/node_modules/playwright/index.mjs'))};
const browser = await chromium.launch({{ headless: true, chromiumSandbox: true, args: ['--disable-dev-shm-usage', '--disable-gpu'] }});
try {{
  const page = await browser.newPage();
  await page.goto({json.dumps(url)}, {{ waitUntil: 'load', timeout: 15000 }});
  const result = await page.evaluate(async (apiUrl) => {{
    let storageBlocked = false;
    try {{ window.localStorage.setItem('x', '1'); }} catch (e) {{ storageBlocked = true; }}
    let fetchBlocked = false;
    try {{ await fetch(apiUrl); }} catch (e) {{ fetchBlocked = true; }}
    const img = document.getElementById('pic');
    return {{
      origin: window.origin,
      appLoaded: window.__APP_LOADED || null,
      imgLoaded: Boolean(img && img.complete && img.naturalWidth > 0),
      storageBlocked,
      fetchBlocked,
    }};
  }}, {json.dumps(api_url)});
  process.stdout.write(JSON.stringify(result));
}} finally {{
  await browser.close();
}}
"""
        env = studio_preview._build_isolated_preview_env(tmp_path / "p_env", browsers, max_memory_mb=512)
        proc = subprocess.run(
            [node_bin, "--input-type=module"],
            input=probe_js,
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
            check=False,
        )
        assert proc.returncode == 0, f"stderr={proc.stderr}"
        obs = json.loads(proc.stdout)
        assert obs["origin"] == "null", f"Direct open MUST have opaque origin, got {obs}"
        assert obs["storageBlocked"] is True, obs
        assert obs["fetchBlocked"] is True, obs
        assert obs["appLoaded"] == "yes", obs
        assert obs["imgLoaded"] is True, obs
    finally:
        server.should_exit = True
        t.join(timeout=5.0)

