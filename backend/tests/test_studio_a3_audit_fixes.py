"""Regression tests for A3 audit findings (P0, P1-01, P1-02, P1-03, P2-01, P2-02)."""
from __future__ import annotations

import base64
import importlib.util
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

from app.services import daily_executor, daily_tool_images, studio_creations, studio_preview
from studio_preview_service.server import _PreviewServer


REPO_ROOT = Path(__file__).resolve().parents[2]
FS_EXEC_SCRIPT = REPO_ROOT / "scripts" / "aevora-fs-exec.py"
PREVIEW_RUNNER_SCRIPT = REPO_ROOT / "scripts" / "studio_preview_runner.mjs"


@pytest.fixture(autouse=True)
def _isolated_exec_root(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(daily_executor, "ENV_ROOT", tmp_path / "aevora-env")


def _make_persona(client, label: str) -> str:
    resp = client.post("/api/daily/personas", json={"label": label})
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _png_bytes(width: int = 120, height: int = 80, color=(40, 120, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def _random_png_bytes(width: int, height: int) -> bytes:
    raw = os.urandom(width * height * 3)
    img = Image.frombytes("RGB", (width, height), raw)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _load_fs_exec_module():
    spec = importlib.util.spec_from_file_location("aevora_fs_exec_audit", FS_EXEC_SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _invoke_fs_exec_subprocess(python_bin: str, workspace: Path, payload: dict) -> tuple[int, bytes, bytes]:
    cred_dir = workspace.parent / "creds"
    cred_dir.mkdir(parents=True, exist_ok=True)
    (cred_dir / "fs").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "CREDENTIALS_DIRECTORY": str(cred_dir),
        "AEVORA_WORKSPACE": str(workspace),
    }

    proc = subprocess.run(
        [python_bin, "-I", str(FS_EXEC_SCRIPT)],
        capture_output=True,
        timeout=30,
        env=env,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


# ---------------------------------------------------------------------------
# P0: Preview execution isolation
# ---------------------------------------------------------------------------

def test_p0_runner_has_no_sandbox_disabled_and_env_is_sanitized(tmp_path: Path, monkeypatch):
    runner_src = PREVIEW_RUNNER_SCRIPT.read_text(encoding="utf-8")
    assert "--no-sandbox" not in runner_src

    monkeypatch.setenv("AEVORA_API_TOKEN", "super-secret-token")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-key")
    monkeypatch.setenv("AEVORA_CUSTOM_SECRET", "top-secret")

    tmp_root = tmp_path / "preview-tmp"
    browsers = tmp_path / "ms-playwright"
    browsers.mkdir()
    env = studio_preview._build_isolated_preview_env(tmp_root, browsers, max_memory_mb=512)

    assert "AEVORA_API_TOKEN" not in env
    assert "OPENAI_API_KEY" not in env
    assert "AEVORA_CUSTOM_SECRET" not in env
    assert env["HOME"] == str(tmp_root / "home")
    assert env["TMPDIR"] == str(tmp_root / "tmp")
    assert env["PLAYWRIGHT_BROWSERS_PATH"] == str(browsers)
    assert "--max-old-space-size=512" in env["NODE_OPTIONS"]


def test_p0_timeout_kills_entire_process_group(tmp_path: Path, settings, monkeypatch):
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not installed")

    pid_file = tmp_path / "grandchild.pid"
    fake_runner = tmp_path / "hang_runner.mjs"
    fake_runner.write_text(
        f"""
import {{ spawn }} from 'node:child_process';
import fs from 'node:fs';
const child = spawn('sleep', ['60'], {{ stdio: 'ignore' }});
fs.writeFileSync({json.dumps(str(pid_file))}, String(child.pid));
setInterval(() => {{}}, 1000);
""",
        encoding="utf-8",
    )

    snap_dir = tmp_path / "snap"
    snap_dir.mkdir()
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    monkeypatch.setattr(studio_preview, "RUNNER_SCRIPT", fake_runner)
    res = studio_preview._run_isolated_subprocess(
        settings,
        snapshot_dir=str(snap_dir),
        output_dir=str(out_dir),
        entry_path="index.html",
        timeout_seconds=2,
    )
    assert res["ok"] is False
    assert res["error"] == "preview_timeout"
    assert pid_file.is_file()
    grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())

    deadline = time.monotonic() + 2.0
    alive = True
    while time.monotonic() < deadline:
        try:
            os.kill(grandchild_pid, 0)
            time.sleep(0.05)
        except ProcessLookupError:
            alive = False
            break
    assert alive is False, f"grandchild pid {grandchild_pid} survived timeout!"


def test_p0_preview_socket_daemon_health_and_path_confinement(tmp_path: Path, settings):
    browsers = studio_preview.resolve_browsers_path(settings)
    if browsers is None:
        pytest.skip("playwright browsers not available in test environment")

    snap_root = tmp_path / "snapshots"
    out_root = tmp_path / "previews"
    snap_dir = snap_root / "c1" / "v1"
    out_dir = out_root / "c1" / "v1" / "run1"
    snap_dir.mkdir(parents=True)
    out_dir.mkdir(parents=True)
    (snap_dir / "index.html").write_text(
        "<!doctype html><html><head><title>Socket Preview</title></head><body><h1>Hi</h1></body></html>",
        encoding="utf-8",
    )

    sock_path = tmp_path / "preview.sock"
    server = _PreviewServer(
        str(sock_path),
        browsers_path=str(browsers),
        allowed_snapshot_root=snap_root,
        allowed_output_root=out_root,
        max_memory_mb=512,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # 1. Health check over raw Unix socket
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(5)
            conn.connect(str(sock_path))
            conn.sendall(b'{"op":"health"}\n')
            health = json.loads(conn.recv(65536).decode("utf-8"))
        assert health["ok"] is True
        assert health["sandbox_enabled"] is True

        # 2. Path escape rejected for snapshot_dir
        bad_snap = studio_preview._call_preview_socket(
            str(sock_path),
            snapshot_dir="/etc",
            entry_path="passwd",
            output_dir=str(out_dir),
            timeout_seconds=5,
        )
        assert bad_snap["ok"] is False
        assert bad_snap["error"] == "path_outside_allowed_roots"

        # 3. Path escape rejected for output_dir
        bad_out = studio_preview._call_preview_socket(
            str(sock_path),
            snapshot_dir=str(snap_dir),
            entry_path="index.html",
            output_dir="/tmp",
            timeout_seconds=5,
        )
        assert bad_out["ok"] is False
        assert bad_out["error"] == "path_outside_allowed_roots"

        # 4. Valid preview through socket
        ok_res = studio_preview._call_preview_socket(
            str(sock_path),
            snapshot_dir=str(snap_dir),
            entry_path="index.html",
            output_dir=str(out_dir),
            timeout_seconds=25,
        )
        assert ok_res["ok"] is True, ok_res
        assert (out_dir / "desktop.png").is_file()
        assert (out_dir / "mobile.png").is_file()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3.0)


# ---------------------------------------------------------------------------
# P1-01: Actual executor /usr/bin/python3 -I without Pillow
# ---------------------------------------------------------------------------

def test_p1_01_actual_system_python_isolated_view_image_returns_visual_payload(tmp_path: Path):
    sys_py = "/usr/bin/python3"
    if not Path(sys_py).exists():
        pytest.skip("/usr/bin/python3 not present")

    ws = tmp_path / "ws"
    ws.mkdir()
    img_path = ws / "sample.png"
    img_path.write_bytes(_png_bytes(160, 100, (80, 160, 220)))

    rc, stdout, stderr = _invoke_fs_exec_subprocess(
        sys_py,
        ws,
        {"op": "view_image", "args": {"path": "sample.png"}},
    )
    assert rc == 0, f"stderr={stderr.decode('utf-8', 'replace')}"
    assert len(stdout) <= 950_000
    res = json.loads(stdout.decode("utf-8"))
    assert res["ok"] is True, res
    assert "_inline_images" in res and len(res["_inline_images"]) == 1

    # Verify backend TurnImages converts the payload (jpeg_b64 or raw_b64) into valid JPEG bytes
    turn_imgs = daily_tool_images.TurnImages()
    summary = turn_imgs.receive_inline_images(res["_inline_images"], profile={"capabilities": ["vision"]})
    assert len(summary["attached_images"]) == 1, summary
    img_id = summary["attached_images"][0]["image_id"]
    assert turn_imgs.available[img_id][:2] == b"\xff\xd8"


def test_p1_01_system_python_oversized_image_stays_under_broker_limit(tmp_path: Path):
    sys_py = "/usr/bin/python3"
    if not Path(sys_py).exists():
        pytest.skip("/usr/bin/python3 not present")

    ws = tmp_path / "ws"
    ws.mkdir()
    # ~768 KB incompressible random PNG (exceeds 680 KB raw passthrough cap when PIL is absent)
    (ws / "huge.png").write_bytes(_random_png_bytes(520, 520))

    rc, stdout, stderr = _invoke_fs_exec_subprocess(
        sys_py,
        ws,
        {"op": "view_image", "args": {"path": "huge.png"}},
    )
    assert rc == 0, f"stderr={stderr.decode('utf-8', 'replace')}"
    assert len(stdout) <= 950_000
    res = json.loads(stdout.decode("utf-8"))
    assert res["ok"] is True, res

    has_pil = subprocess.run(
        [sys_py, "-I", "-c", "import PIL"],
        capture_output=True,
        check=False,
    ).returncode == 0
    if not has_pil:
        assert "_inline_images" not in res
        assert "python3-pil" in res.get("note", "")
    else:
        assert "_inline_images" in res


# ---------------------------------------------------------------------------
# P1-02: ProtectHome-compatible browser path & health endpoint
# ---------------------------------------------------------------------------

def test_p1_02_browsers_path_config_and_preview_health_endpoint(client, settings, tmp_path: Path):
    custom_dir = tmp_path / "srv-browsers"
    custom_dir.mkdir()
    s_ok = replace(settings, studio_preview_browsers_path=str(custom_dir))
    assert studio_preview.resolve_browsers_path(s_ok) == custom_dir

    # Configured path does not exist -> must NOT silently fall back to /home
    s_missing = replace(settings, studio_preview_browsers_path=str(tmp_path / "does-not-exist"))
    assert studio_preview.resolve_browsers_path(s_missing) is None

    resp = client.get("/api/studio/preview/health")
    assert resp.status_code == 200, resp.text
    health = resp.json()
    assert health["sandbox_enabled"] is True
    assert health["mode"] in ("socket", "isolated_subprocess")
    assert isinstance(health["issues"], list)


# ---------------------------------------------------------------------------
# P1-03: Complete JSON byte budget under broker 1 MiB limit
# ---------------------------------------------------------------------------

def test_p1_03_high_entropy_image_complete_json_stays_under_broker_limit(tmp_path: Path, monkeypatch):
    mod = _load_fs_exec_module()
    ws = tmp_path / "ws"
    ws.mkdir()
    # 1600x1600 random RGB noise: worst-case JPEG compression (~1.2 MB+ raw JPEG at q=85)
    (ws / "noise.png").write_bytes(_random_png_bytes(1600, 1600))

    monkeypatch.setattr(mod, "WORKSPACE", str(ws))
    res = mod.op_view_image({"path": "noise.png"})
    assert res["ok"] is True, res
    encoded = json.dumps(res, ensure_ascii=False).encode("utf-8")
    assert len(encoded) <= 950_000, f"complete JSON {len(encoded)} bytes exceeds budget!"
    assert len(encoded) < 1_048_576
    assert "_inline_images" in res and len(res["_inline_images"]) == 1
    jpeg_bytes = base64.b64decode(res["_inline_images"][0]["jpeg_b64"])
    assert jpeg_bytes[:2] == b"\xff\xd8"


# ---------------------------------------------------------------------------
# P2-01: Failed preview must NOT reuse previous screenshots
# ---------------------------------------------------------------------------

def test_p2_01_failed_preview_does_not_reuse_previous_screenshots(client, settings, monkeypatch):
    p1 = _make_persona(client, "截图隔离测试")
    created = studio_creations.create_creation(settings, p1, title="清风驿站")
    cid = created["id"]
    ws_dir = studio_creations.creation_workspace_dir(p1, cid)
    (ws_dir / "index.html").write_text(
        "<!doctype html><html><head><title>清风驿站</title></head><body><h1>清风驿站</h1></body></html>",
        encoding="utf-8",
    )

    # First preview succeeds
    run1 = studio_preview.preview_creation(settings, cid, include_image_paths=True)
    assert run1["check_status"] == "passed", run1
    vid = run1["version_id"]
    assert run1["screenshots"]["desktop"] is not None
    assert run1["screenshots"]["mobile"] is not None
    assert len(run1["_preview_image_paths"]) == 2
    run1_id = run1["preview_run_id"]

    # Confirm run1 screenshot is served
    r1 = client.get(f"/api/studio/creations/{cid}/versions/{vid}/preview/desktop", params={"persona_id": p1})
    assert r1.status_code == 200

    # Second preview on the SAME version_id fails
    monkeypatch.setattr(
        studio_preview,
        "_run_isolated_subprocess",
        lambda *args, **kwargs: {"ok": False, "error": "simulated_browser_crash"},
    )
    run2 = studio_preview.preview_creation(settings, cid, version_id=vid, include_image_paths=True)
    assert run2["check_status"] == "failed", run2
    assert run2["preview_run_id"] != run1_id
    assert run2["screenshots"]["desktop"] is None
    assert run2["screenshots"]["mobile"] is None
    assert run2["_preview_image_paths"] == []

    # Latest screenshot endpoint must NOT serve stale run1 screenshots
    r2_desk = client.get(f"/api/studio/creations/{cid}/versions/{vid}/preview/desktop", params={"persona_id": p1})
    r2_mob = client.get(f"/api/studio/creations/{cid}/versions/{vid}/preview/mobile", params={"persona_id": p1})
    assert r2_desk.status_code == 404
    assert r2_mob.status_code == 404


# ---------------------------------------------------------------------------
# P2-02: Mobile-only broken images must fail preview
# ---------------------------------------------------------------------------

def test_p2_02_mobile_only_broken_image_fails_preview(client, settings):
    p1 = _make_persona(client, "手机断图测试")
    created = studio_creations.create_creation(settings, p1, title="移动端坏图")
    cid = created["id"]
    ws_dir = studio_creations.creation_workspace_dir(p1, cid)
    (ws_dir / "ok.png").write_bytes(_png_bytes(64, 64, (20, 180, 90)))
    # File exists (passes static ref scan) but is corrupt non-image bytes -> Chromium fails to decode
    (ws_dir / "corrupt_mobile.png").write_bytes(b"not a valid png image payload")
    (ws_dir / "index.html").write_text(
        """<!doctype html>
<html>
<head>
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Mobile Broken Image</title>
</head>
<body>
  <div id="mount"></div>
  <script>
    const img = document.createElement('img');
    img.src = window.innerWidth <= 500 ? 'corrupt_mobile.png' : 'ok.png';
    document.getElementById('mount').appendChild(img);
  </script>
</body>
</html>
""",
        encoding="utf-8",
    )

    resp = client.post(f"/api/studio/creations/{cid}/preview", json={"persona_id": p1})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["diagnostics"]["desktop"]["broken_images"] == []
    assert len(data["diagnostics"]["mobile"]["broken_images"]) == 1
    assert data["check_status"] == "failed", data
    assert any("损坏图片" in err and "手机 1" in err for err in data["errors"]), data["errors"]

