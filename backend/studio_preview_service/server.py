"""Standalone low-privilege Studio Preview Unix-socket daemon (P0 / P1-02).

Designed to run under a dedicated systemd service (e.g. ``aevora-preview.service``)
with ``ProtectHome=yes``, ``ProtectSystem=strict``, ``PrivateNetwork=yes``,
``MemoryMax=512M``, ``CPUQuota=100%``, ``TasksMax=64``, and zero Aevora API secrets.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import socketserver
import threading

from types import SimpleNamespace
from app.services import studio_preview


class _PreviewServer(socketserver.ThreadingUnixStreamServer):
    allow_reuse_address = True

    def __init__(self, sock_path: str, browsers_path: str, allowed_snapshot_root: Path, allowed_output_root: Path, max_memory_mb: int):
        self.browsers_path = browsers_path
        self.allowed_snapshot_root = allowed_snapshot_root.resolve()
        self.allowed_output_root = allowed_output_root.resolve()
        self.max_memory_mb = max_memory_mb
        self.lock = threading.Semaphore(1)
        super().__init__(sock_path, _PreviewHandler)


def _inside(root: Path, candidate: Path) -> bool:
    try:
        candidate.resolve().relative_to(root)
        return True
    except ValueError:
        return False


class _PreviewHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        raw = self.rfile.readline(256 * 1024)
        if not raw:
            return
        try:
            req = json.loads(raw.decode("utf-8"))
        except Exception:
            self._reply({"ok": False, "error": "invalid_json"})
            return
        op = req.get("op")
        srv: _PreviewServer = self.server  # type: ignore[assignment]
        if op == "health":
            probe_settings = SimpleNamespace(
                studio_preview_browsers_path=srv.browsers_path,
                studio_preview_socket="",
                studio_preview_max_memory_mb=srv.max_memory_mb,
            )
            info = studio_preview.self_check(probe_settings)  # type: ignore[arg-type]
            self._reply({
                "ok": bool(info.get("ok")),
                "config_ok": bool(info.get("config_ok")),
                "browsers_path": info.get("browsers_path"),
                "chromium_executable": info.get("chromium_executable"),
                "has_chromium": bool(info.get("has_chromium")),
                "node_bin": info.get("node_bin"),
                "sandbox_enabled": bool(info.get("sandbox_enabled")),
                "engine_ready": bool(info.get("engine_ready")),
                "runtime_verified": bool(info.get("runtime_verified")),
                "issues": list(info.get("issues") or []),
            })
            return
        if op != "preview":
            self._reply({"ok": False, "error": "unsupported_op"})
            return
        snap = Path(str(req.get("snapshot_dir") or ""))
        out = Path(str(req.get("output_dir") or ""))
        entry = str(req.get("entry_path") or "index.html")
        timeout_s = max(5, min(int(req.get("timeout_ms", 20000)) // 1000, 25))
        if not _inside(srv.allowed_snapshot_root, snap) or not _inside(srv.allowed_output_root, out):
            self._reply({"ok": False, "error": "path_outside_allowed_roots"})
            return
        dummy_settings = SimpleNamespace(
            studio_preview_browsers_path=srv.browsers_path,
            studio_preview_max_memory_mb=srv.max_memory_mb,
        )
        with srv.lock:
            result = studio_preview._run_isolated_subprocess(
                dummy_settings,
                snapshot_dir=str(snap.resolve()),
                output_dir=str(out.resolve()),
                entry_path=entry,
                timeout_seconds=timeout_s,
            )
        self._reply(result)

    def _reply(self, payload: dict) -> None:
        self.wfile.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        self.wfile.flush()


def main() -> None:
    parser = argparse.ArgumentParser(description="Aevora isolated studio preview daemon")
    parser.add_argument("--socket", required=True)
    parser.add_argument("--browsers-path", required=True)
    parser.add_argument("--snapshot-root", required=True)
    parser.add_argument("--output-root", required=True)
    parser.add_argument("--max-memory-mb", type=int, default=512)
    args = parser.parse_args()

    sock = Path(args.socket)
    sock.parent.mkdir(parents=True, exist_ok=True)
    sock.unlink(missing_ok=True)
    srv = _PreviewServer(
        str(sock),
        args.browsers_path,
        Path(args.snapshot_root),
        Path(args.output_root),
        args.max_memory_mb,
    )
    os.chmod(sock, 0o660)
    try:
        srv.serve_forever()
    finally:
        srv.server_close()
        sock.unlink(missing_ok=True)


if __name__ == "__main__":
    main()

