"""人格工作室隔离快照检查与受限独立浏览器预览服务（A3 加固版）。

安全边界：
- P0 隔离执行边界：
  1. 正式环境优先经独立低权限 Unix Socket 服务（``AEVORA_STUDIO_PREVIEW_SOCKET``）执行预览；
  2. 本地受限子进程回退采用极简白名单环境变量（不继承 ``AEVORA_API_TOKEN``、宿主 ``HOME`` 或任何模型凭据）、
     独立临时 ``HOME``/``TMPDIR``、``start_new_session=True`` 独立进程组、``RLIMIT_CPU`` / ``RLIMIT_NOFILE`` /
     ``RLIMIT_FSIZE`` 资源限制与 ``NODE_OPTIONS=--max-old-space-size``，超时或退出必发 ``killpg(SIGTERM/SIGKILL)``
     回收整棵进程树；Chromium 默认启用原生沙盒（移除 ``--no-sandbox``）。
- P1-02 浏览器路径与 ``ProtectHome=yes`` 兼容：
  - 优先读取显式配置 ``AEVORA_STUDIO_PREVIEW_BROWSERS_PATH`` 或 ``/srv/aevora-preview/ms-playwright``，
    绝不要求关闭 ``ProtectHome=yes``；提供 ``self_check(settings)`` 自检接口。
- P2-01 独立预览运行目录：
  - 每次预览落盘至 ``studio_previews/<cid>/<vid>/<run_id>/`` 并将 ``preview_run_id`` 写入 ``check_report_json``，
    失败运行绝不复用旧截图。
- P2-02 桌面与手机统一校验：
  - 桌面与手机双端的 ``broken_images``、``page_errors``、``failed_requests`` 均统一纳入失败判定。
"""
from __future__ import annotations

from html.parser import HTMLParser
import grp
import json
import os
from pathlib import Path
import resource
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
from typing import Any

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import InvalidRequest, NotFound
from ..ids import new_id
from . import studio_creations

_PREVIEW_SEMAPHORE = threading.Semaphore(1)
REPO_ROOT = Path(__file__).resolve().parents[3]
RUNNER_SCRIPT = REPO_ROOT / "scripts" / "studio_preview_runner.mjs"
PLAYWRIGHT_MODULE = REPO_ROOT / "frontend" / "node_modules" / "playwright"
SHARED_BROWSERS_DIR = Path("/srv/aevora-preview/ms-playwright")
DEV_BROWSERS_DIR = Path("/home/ubuntu/.cache/ms-playwright")


class _LocalRefParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.refs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        if tag in ("img", "script", "source", "audio", "video", "iframe"):
            val = attr_map.get("src")
            if val:
                self.refs.append(val)
        elif tag == "link":
            val = attr_map.get("href")
            if val:
                self.refs.append(val)


def previews_root(settings: Settings) -> Path:
    return settings.db_path.parent / "studio_previews"


def preview_run_dir(settings: Settings, creation_id: str, version_id: str, run_id: str) -> Path:
    studio_creations._valid_id(creation_id, "creation_id")
    studio_creations._valid_id(version_id, "version_id")
    studio_creations._valid_id(run_id, "run_id")
    return previews_root(settings) / creation_id / version_id / run_id


def preview_image_path(
    settings: Settings,
    creation_id: str,
    version_id: str,
    viewport: str,
    *,
    run_id: str | None = None,
) -> Path:
    studio_creations._valid_id(creation_id, "creation_id")
    studio_creations._valid_id(version_id, "version_id")
    if viewport not in ("desktop", "mobile"):
        raise InvalidRequest("viewport 必须是 desktop 或 mobile")
    if run_id:
        studio_creations._valid_id(run_id, "run_id")
        return previews_root(settings) / creation_id / version_id / run_id / f"{viewport}.png"
    # Resolve strictly from the version's latest check_report_json preview_run_id (never return stale files!)
    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            "SELECT check_report_json FROM studio_versions WHERE id=? AND creation_id=?",
            (version_id, creation_id),
        ).fetchone()
    finally:
        conn.close()
    if row and row["check_report_json"]:
        try:
            report = json.loads(row["check_report_json"])
            rid = str(report.get("preview_run_id") or "").strip()
            if rid:
                studio_creations._valid_id(rid, "run_id")
                return previews_root(settings) / creation_id / version_id / rid / f"{viewport}.png"
        except Exception:
            pass
    return previews_root(settings) / creation_id / version_id / "__no_run__" / f"{viewport}.png"


def resolve_browsers_path(settings: Settings) -> Path | None:
    """Resolve Playwright browser cache path without ever requiring disabling ProtectHome=yes."""
    configured = (getattr(settings, "studio_preview_browsers_path", "") or "").strip()
    if configured:
        p = Path(configured)
        return p if p.is_dir() else None
    if SHARED_BROWSERS_DIR.is_dir():
        return SHARED_BROWSERS_DIR
    env_p = (os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or "").strip()
    if env_p and Path(env_p).is_dir():
        return Path(env_p)
    if DEV_BROWSERS_DIR.is_dir() and os.access(DEV_BROWSERS_DIR, os.R_OK | os.X_OK):
        return DEV_BROWSERS_DIR
    return None


def _build_isolated_preview_env(tmp_root: Path, browsers_path: Path | None, max_memory_mb: int) -> dict[str, str]:
    """Build strict allowlist environment for preview subprocess (zero API tokens or host HOME)."""
    iso_home = tmp_root / "home"
    iso_tmp = tmp_root / "tmp"
    iso_cfg = tmp_root / "xdg_config"
    iso_cache = tmp_root / "xdg_cache"
    for d in (iso_home, iso_tmp, iso_cfg, iso_cache):
        d.mkdir(parents=True, exist_ok=True)
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": str(iso_home),
        "TMPDIR": str(iso_tmp),
        "XDG_CONFIG_HOME": str(iso_cfg),
        "XDG_CACHE_HOME": str(iso_cache),
        "LANG": "C.UTF-8",
        "NODE_OPTIONS": f"--max-old-space-size={max(128, min(int(max_memory_mb), 1024))}",
    }
    if browsers_path is not None:
        env["PLAYWRIGHT_BROWSERS_PATH"] = str(browsers_path)
    return env


def _kill_process_group(pid: int) -> None:
    """Terminate and kill the entire subprocess group (Node + all Chromium children)."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pid, sig)
        except ProcessLookupError:
            return
        except PermissionError:
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                return
        if sig == signal.SIGTERM:
            try:
                os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                return


def _make_rlimit_preexec(cpu_seconds: int, fsize_bytes: int = 50 * 1024 * 1024, nofile: int = 512):
    def _apply() -> None:
        try:
            soft, hard = resource.getrlimit(resource.RLIMIT_CPU)
            target = min(cpu_seconds, hard) if hard != resource.RLIM_INFINITY else cpu_seconds
            resource.setrlimit(resource.RLIMIT_CPU, (target, hard))
        except (OSError, ValueError):
            pass
        try:
            soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
            target = min(fsize_bytes, hard) if hard != resource.RLIM_INFINITY else fsize_bytes
            resource.setrlimit(resource.RLIMIT_FSIZE, (target, hard))
        except (OSError, ValueError):
            pass
        try:
            soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
            target = min(nofile, hard) if hard != resource.RLIM_INFINITY else nofile
            resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
        except (OSError, ValueError):
            pass
    return _apply


def _call_preview_socket(
    socket_path: str,
    *,
    snapshot_dir: str,
    output_dir: str,
    entry_path: str,
    timeout_seconds: int,
) -> dict[str, Any]:
    req = {
        "op": "preview",
        "snapshot_dir": snapshot_dir,
        "output_dir": output_dir,
        "entry_path": entry_path,
        "timeout_ms": max(5, int(timeout_seconds)) * 1000,
    }
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(max(10, int(timeout_seconds) + 12))
        conn.connect(socket_path)
        conn.sendall((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
        with conn.makefile("rb") as stream:
            line = stream.readline(2 * 1024 * 1024 + 1)
            if not line or len(line) > 2 * 1024 * 1024:
                return {"ok": False, "error": "preview_service_invalid_response"}
            return json.loads(line.decode("utf-8"))


def _run_isolated_subprocess(
    settings: Settings,
    *,
    snapshot_dir: str,
    output_dir: str,
    entry_path: str,
    timeout_seconds: int,
) -> dict[str, Any]:
    browsers_path = resolve_browsers_path(settings)
    if browsers_path is None:
        return {
            "ok": False,
            "error": (
                "preview_browsers_not_found: 未找到可读的 Playwright 浏览器缓存；"
                "请在独立路径（如 /srv/aevora-preview/ms-playwright）安装浏览器并配置 "
                "AEVORA_STUDIO_PREVIEW_BROWSERS_PATH（勿关闭 ProtectHome=yes）"
            ),
        }
    max_mem = int(getattr(settings, "studio_preview_max_memory_mb", 512) or 512)
    node_bin = shutil.which("node") or "/usr/bin/node"
    cmd = [
        node_bin,
        str(RUNNER_SCRIPT),
        "--snapshot", snapshot_dir,
        "--output", output_dir,
        "--entry", entry_path,
        "--playwright", str(PLAYWRIGHT_MODULE),
        "--timeout", str(max(5, int(timeout_seconds)) * 1000),
    ]
    with tempfile.TemporaryDirectory(prefix="aevora-preview-iso-") as iso_tmp:
        env = _build_isolated_preview_env(Path(iso_tmp), browsers_path, max_mem)
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            cwd=iso_tmp,
            start_new_session=True,
            preexec_fn=_make_rlimit_preexec(cpu_seconds=max(15, int(timeout_seconds) + 10)),
        )
        try:
            stdout, stderr = proc.communicate(timeout=max(10, int(timeout_seconds) + 10))
            raw_out = (stdout or "").strip()
            if not raw_out:
                return {"ok": False, "error": (stderr or f"preview_exit_{proc.returncode}").strip()[:400]}
            return json.loads(raw_out)
        except subprocess.TimeoutExpired:
            _kill_process_group(proc.pid)
            try:
                proc.communicate(timeout=3)
            except Exception:
                pass
            return {"ok": False, "error": "preview_timeout"}
        except Exception as exc:
            _kill_process_group(proc.pid)
            try:
                proc.communicate(timeout=2)
            except Exception:
                pass
            return {"ok": False, "error": str(exc)[:300]}
        finally:
            if proc.poll() is None:
                _kill_process_group(proc.pid)
            else:
                # Reap any lingering descendant in the dedicated session process group
                _kill_process_group(proc.pid)


_ENGINE_PROBE_CACHE: dict[tuple[str, str], dict[str, Any]] = {}


def _find_chromium_executable(browsers_path: Path | None) -> Path | None:
    """Locate an actual executable Chromium binary inside ``browsers_path`` (empty dirs return None)."""
    if browsers_path is None or not browsers_path.is_dir():
        return None
    patterns = (
        "chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell",
        "chromium_headless_shell-*/chrome-linux/headless_shell",
        "chromium-*/chrome-linux64/chrome",
        "chromium-*/chrome-linux/chrome",
    )
    for pat in patterns:
        for candidate in sorted(browsers_path.glob(pat), reverse=True):
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return candidate
    return None


def probe_preview_engine(settings: Settings, *, force: bool = False) -> dict[str, Any]:
    """Run (and cache) a minimal static-page self-test with native Chromium sandbox enabled."""
    browsers_path = resolve_browsers_path(settings)
    exe = _find_chromium_executable(browsers_path)
    if browsers_path is None or exe is None:
        return {
            "runtime_verified": False,
            "sandbox_enabled": False,
            "error": "未找到可执行的 Chromium 二进制文件",
        }
    cache_key = (str(browsers_path.resolve()), str(exe.resolve()))
    if not force and cache_key in _ENGINE_PROBE_CACHE:
        return dict(_ENGINE_PROBE_CACHE[cache_key])

    with tempfile.TemporaryDirectory(prefix="aevora-preview-probe-") as td:
        snap = Path(td) / "snap"
        out = Path(td) / "out"
        snap.mkdir()
        out.mkdir()
        (snap / "index.html").write_text(
            "<!doctype html><html><head><title>probe</title></head><body>ok</body></html>",
            encoding="utf-8",
        )
        res = _run_isolated_subprocess(
            settings,
            snapshot_dir=str(snap),
            output_dir=str(out),
            entry_path="index.html",
            timeout_seconds=15,
        )
        verified = bool(res.get("ok") and res.get("sandbox_enabled") and (out / "desktop.png").is_file())
        info = {
            "runtime_verified": verified,
            "sandbox_enabled": bool(res.get("sandbox_enabled")) if verified else False,
            "error": None if verified else str(res.get("error") or "probe_failed"),
        }
    if info["runtime_verified"]:
        _ENGINE_PROBE_CACHE[cache_key] = info
    return dict(info)


def _runner_enables_native_sandbox() -> bool:
    if not RUNNER_SCRIPT.is_file():
        return False
    try:
        src = RUNNER_SCRIPT.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return ("chromiumSandbox: true" in src) and ("--no-sandbox" not in src)


def _probe_preview_socket_health(socket_path: str, timeout_seconds: float = 3.0) -> dict[str, Any]:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(timeout_seconds)
            conn.connect(socket_path)
            conn.sendall(b'{"op":"health"}\n')
            chunks: list[bytes] = []
            while True:
                buf = conn.recv(65536)
                if not buf:
                    break
                chunks.append(buf)
                if b"\n" in buf:
                    break
        raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
        if not raw:
            return {"reachable": True, "ok": False, "error": "empty_health_response"}
        data = json.loads(raw)
        if not isinstance(data, dict):
            return {"reachable": True, "ok": False, "error": "invalid_health_response"}
        data["reachable"] = True
        return data
    except Exception as exc:
        return {"reachable": False, "ok": False, "error": str(exc)}


def _apply_group_perm(path: Path, mode: int, gid: int | None) -> None:
    try:
        if gid is not None:
            os.chown(path, -1, gid)
    except PermissionError:
        pass
    except OSError:
        pass
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _resolve_preview_gid(settings: Settings) -> int | None:
    group_name = (getattr(settings, "studio_preview_group", "") or "").strip()
    if not group_name:
        return None
    try:
        return grp.getgrnam(group_name).gr_gid
    except KeyError:
        return None


def _call_preview_via_handoff(
    settings: Settings,
    sock_path: str,
    *,
    snapshot_dir: str,
    final_output_dir: Path,
    entry_path: str,
    run_id: str,
    timeout_seconds: int,
) -> dict[str, Any]:
    """Exchange snapshot & screenshots with a separate-UID preview service via minimal-permission handoff dir.

    Never widens permissions on API's private data/, DB, or persona workspaces.
    """
    exchange_root_raw = (getattr(settings, "studio_preview_exchange_dir", "") or "").strip()
    if not exchange_root_raw:
        return _call_preview_socket(
            sock_path,
            snapshot_dir=snapshot_dir,
            output_dir=str(final_output_dir),
            entry_path=entry_path,
            timeout_seconds=timeout_seconds,
        )

    exchange_root = Path(exchange_root_raw).resolve()
    gid = _resolve_preview_gid(settings)
    in_base = exchange_root / "in"
    out_base = exchange_root / "out"
    in_dir = in_base / run_id
    out_dir = out_base / run_id
    try:
        for d, mode in ((in_base, 0o750), (out_base, 0o750)):
            d.mkdir(parents=True, exist_ok=True)
            _apply_group_perm(d, mode, gid)

        # Copy snapshot into read-only handoff dir (0750 dirs, 0640 files)
        shutil.copytree(snapshot_dir, in_dir, symlinks=False)
        _apply_group_perm(in_dir, 0o750, gid)
        for cur_root, dirnames, filenames in os.walk(in_dir):
            cur_p = Path(cur_root)
            _apply_group_perm(cur_p, 0o750, gid)
            for fn in filenames:
                _apply_group_perm(cur_p / fn, 0o640, gid)

        # Create writable per-run output dir (0770 + setgid so screenshots stay readable by API)
        out_dir.mkdir(parents=True, exist_ok=True)
        _apply_group_perm(out_dir, 0o2770 if gid is not None else 0o770, gid)

        report = _call_preview_socket(
            sock_path,
            snapshot_dir=str(in_dir),
            output_dir=str(out_dir),
            entry_path=entry_path,
            timeout_seconds=timeout_seconds,
        )
        if report.get("ok"):
            for name in ("desktop.png", "mobile.png"):
                src_img = out_dir / name
                if src_img.is_file():
                    shutil.copy2(src_img, final_output_dir / name)
        return report
    finally:
        shutil.rmtree(in_dir, ignore_errors=True)
        shutil.rmtree(out_dir, ignore_errors=True)


def self_check(settings: Settings) -> dict[str, Any]:
    """Runtime self-check for preview service, real socket connectivity, browser cache, and native sandbox."""
    sock_path = (getattr(settings, "studio_preview_socket", "") or "").strip()
    issues: list[str] = []

    if sock_path:
        socket_exists = Path(sock_path).is_socket()
        probe = _probe_preview_socket_health(sock_path) if socket_exists else {"reachable": False, "ok": False, "error": "socket_missing"}
        socket_reachable = bool(probe.get("reachable"))
        engine_ready = bool(probe.get("engine_ready"))
        has_chromium = bool(probe.get("has_chromium"))
        sandbox_enabled = bool(probe.get("sandbox_enabled")) if socket_reachable else False
        if not socket_exists:
            issues.append(f"独立预览服务 socket 不存在：{sock_path}")
        elif not socket_reachable:
            issues.append(f"独立预览服务无法连接（可能是残留 socket）：{probe.get('error') or sock_path}")
        else:
            for item in probe.get("issues") or []:
                issues.append(str(item))
            if not probe.get("ok") and not probe.get("issues"):
                issues.append(f"独立预览服务自检未通过：{probe.get('error') or 'unknown'}")
            if not sandbox_enabled:
                issues.append("独立预览服务未启用 Chromium 原生沙盒")
        runtime_verified = bool(probe.get("runtime_verified")) if socket_reachable else False
        config_ok = bool(probe.get("config_ok")) if socket_reachable else False
        chromium_executable = probe.get("chromium_executable") if socket_reachable else None
        if socket_reachable and not runtime_verified:
            engine_ready = False
            if not any("启动自测" in it or "预览引擎" in it for it in issues):
                issues.append("独立预览服务尚未通过 Chromium 真实启动自测")
        return {
            "ok": not issues,
            "mode": "service_socket",
            "socket_path": sock_path,
            "socket_ready": socket_reachable,
            "socket_reachable": socket_reachable,
            "config_ok": config_ok,
            "engine_ready": bool(engine_ready and runtime_verified),
            "runtime_verified": runtime_verified,
            "node_bin": probe.get("node_bin"),
            "browsers_path": probe.get("browsers_path"),
            "chromium_executable": chromium_executable,
            "has_chromium": has_chromium,
            "sandbox_enabled": sandbox_enabled,
            "issues": issues,
        }

    browsers_path = resolve_browsers_path(settings)
    node_bin = shutil.which("node")
    chromium_exe = _find_chromium_executable(browsers_path)
    has_chromium = chromium_exe is not None
    sandbox_configured = _runner_enables_native_sandbox()
    if not node_bin:
        issues.append("未找到 node 可执行文件")
    if not RUNNER_SCRIPT.is_file():
        issues.append(f"缺少预览脚本：{RUNNER_SCRIPT}")
    if not PLAYWRIGHT_MODULE.is_dir():
        issues.append(f"缺少 playwright 模块：{PLAYWRIGHT_MODULE}")
    if not browsers_path or not has_chromium:
        issues.append(
            "未找到可执行的 Playwright Chromium 二进制文件；请部署到 /srv/aevora-preview/ms-playwright "
            "并设置 AEVORA_STUDIO_PREVIEW_BROWSERS_PATH（保持 ProtectHome=yes）"
        )
    if not sandbox_configured:
        issues.append("预览脚本未启用 Chromium 原生沙盒（chromiumSandbox: true）")
    config_ok = bool(node_bin and RUNNER_SCRIPT.is_file() and PLAYWRIGHT_MODULE.is_dir() and has_chromium and sandbox_configured)
    runtime_verified = False
    if config_ok:
        probe_res = probe_preview_engine(settings, force=False)
        runtime_verified = bool(probe_res.get("runtime_verified"))
        if not runtime_verified:
            issues.append(f"预览引擎启动自测失败：{probe_res.get('error') or 'unknown'}")
    engine_ready = bool(config_ok and runtime_verified)
    return {
        "ok": not issues,
        "mode": "isolated_subprocess",
        "socket_path": None,
        "socket_ready": False,
        "socket_reachable": False,
        "config_ok": config_ok,
        "engine_ready": engine_ready,
        "runtime_verified": runtime_verified,
        "node_bin": node_bin,
        "browsers_path": str(browsers_path) if browsers_path else None,
        "chromium_executable": str(chromium_exe) if chromium_exe else None,
        "has_chromium": has_chromium,
        "sandbox_enabled": bool(sandbox_configured and has_chromium and runtime_verified),
        "issues": issues,
    }


def _scan_broken_local_refs(snap_dir: Path, entry_path: str) -> list[str]:
    entry_file = snap_dir / entry_path
    if not entry_file.is_file() or entry_file.suffix.lower() not in (".html", ".htm"):
        return []
    try:
        html_text = entry_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    parser = _LocalRefParser()
    try:
        parser.feed(html_text)
    except Exception:
        return []
    broken: list[str] = []
    entry_parent = entry_file.parent
    resolved_root = snap_dir.resolve()
    for raw in parser.refs:
        ref = raw.strip()
        if not ref or ref.startswith(("http://", "https://", "data:", "blob:", "mailto:", "#", "//")):
            continue
        ref_no_q = ref.split("?", 1)[0].split("#", 1)[0]
        if not ref_no_q:
            continue
        target = (snap_dir / ref_no_q.lstrip("/")) if ref_no_q.startswith("/") else (entry_parent / ref_no_q)
        try:
            resolved = target.resolve()
            resolved.relative_to(resolved_root)
        except ValueError:
            broken.append(f"{ref} (越界路径)")
            continue
        if not resolved.is_file():
            broken.append(ref)
    return broken[:30]


def check_snapshot(
    settings: Settings,
    creation_id: str,
    version_id: str,
    *,
    persona_id: str | None = None,
) -> dict[str, Any]:
    conn = connect(settings.db_path)
    try:
        studio_creations._require_creation(conn, creation_id, persona_id=persona_id)
        ver = conn.execute(
            "SELECT * FROM studio_versions WHERE id=? AND creation_id=?",
            (version_id, creation_id),
        ).fetchone()
        if ver is None:
            raise NotFound(f"版本不存在：{version_id}")
        ver_dict = dict(ver)
    finally:
        conn.close()

    snap_dir = studio_creations.snapshots_root(settings) / ver_dict["snapshot_rel_path"]
    errors: list[str] = []
    warnings: list[str] = []
    broken_local_refs: list[str] = []

    if not snap_dir.is_dir():
        errors.append("快照目录不存在或已损坏")
    else:
        try:
            actual_sha, actual_count, actual_bytes, _ = studio_creations.compute_directory_digest(snap_dir)
            if actual_sha != ver_dict["content_sha256"]:
                errors.append("快照内容摘要与登记值不一致，疑似损坏")
            if actual_bytes > studio_creations.MAX_SNAPSHOT_BYTES:
                errors.append("快照总大小超出上限")
            if actual_count > studio_creations.MAX_SNAPSHOT_FILES:
                errors.append("快照文件数量超出上限")
        except InvalidRequest as exc:
            errors.append(str(exc))

        entry_rel = ver_dict["entry_path"]
        entry_file = snap_dir / entry_rel
        if not entry_file.is_file():
            errors.append(f"入口文件不存在：{entry_rel}")
        else:
            broken_local_refs = _scan_broken_local_refs(snap_dir, entry_rel)
            if broken_local_refs:
                errors.append(f"存在缺失的本地资源引用：{', '.join(broken_local_refs[:5])}")

    return {
        "ok": not errors,
        "version_id": version_id,
        "content_sha256": ver_dict["content_sha256"],
        "entry_path": ver_dict["entry_path"],
        "file_count": int(ver_dict["file_count"]),
        "total_bytes": int(ver_dict["total_bytes"]),
        "snapshot_dir": str(snap_dir),
        "errors": errors,
        "warnings": warnings,
        "broken_local_refs": broken_local_refs,
    }


def _save_check_result(settings: Settings, version_id: str, status: str, report: dict[str, Any]) -> None:
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "UPDATE studio_versions SET check_status=?, check_report_json=? WHERE id=?",
                (status, json.dumps(report, ensure_ascii=False), version_id),
            )
    finally:
        conn.close()


def preview_creation(
    settings: Settings,
    creation_id: str,
    *,
    persona_id: str | None = None,
    version_id: str | None = None,
    timeout_seconds: int = 20,
    include_image_paths: bool = False,
) -> dict[str, Any]:
    if not version_id:
        ver = studio_creations.create_snapshot(settings, creation_id, persona_id=persona_id, source_kind="self")
        version_id = ver["id"]

    static = check_snapshot(settings, creation_id, version_id, persona_id=persona_id)
    # P2-01: Dedicated per-run output directory so failed runs NEVER reuse stale screenshots!
    run_id = new_id("prun")
    out_dir = preview_run_dir(settings, creation_id, version_id, run_id)
    out_dir.mkdir(parents=True, exist_ok=True)

    browser_report: dict[str, Any] = {}
    runtime_errors: list[str] = []
    warnings: list[str] = list(static["warnings"])

    if static["ok"]:
        with _PREVIEW_SEMAPHORE:
            sock_path = (getattr(settings, "studio_preview_socket", "") or "").strip()
            if sock_path:
                try:
                    browser_report = _call_preview_via_handoff(
                        settings,
                        sock_path,
                        snapshot_dir=static["snapshot_dir"],
                        final_output_dir=out_dir,
                        entry_path=static["entry_path"],
                        run_id=run_id,
                        timeout_seconds=timeout_seconds,
                    )
                except Exception as exc:
                    browser_report = {"ok": False, "error": f"preview_service_error: {exc}"}
            else:
                browser_report = _run_isolated_subprocess(
                    settings,
                    snapshot_dir=static["snapshot_dir"],
                    output_dir=str(out_dir),
                    entry_path=static["entry_path"],
                    timeout_seconds=timeout_seconds,
                )

        if not browser_report.get("ok"):
            runtime_errors.append(f"浏览器预览失败：{browser_report.get('error') or 'unknown'}")
        else:
            if browser_report.get("page_errors"):
                runtime_errors.append(f"页面脚本异常（{len(browser_report['page_errors'])} 处）")
            if browser_report.get("failed_requests"):
                runtime_errors.append(f"本地资源加载失败（{len(browser_report['failed_requests'])} 处）")
            # P2-02: Validate broken_images on BOTH desktop AND mobile!
            desktop_broken = (browser_report.get("desktop") or {}).get("broken_images") or []
            mobile_broken = (browser_report.get("mobile") or {}).get("broken_images") or []
            all_broken = list(dict.fromkeys([*desktop_broken, *mobile_broken]))
            if all_broken:
                runtime_errors.append(
                    f"页面存在损坏图片（桌面 {len(desktop_broken)} / 手机 {len(mobile_broken)}）：{', '.join(all_broken[:5])}"
                )
            if browser_report.get("blocked_requests"):
                warnings.append(f"已拦截 {len(browser_report['blocked_requests'])} 次外部或越权网络请求")
            if (browser_report.get("mobile") or {}).get("horizontal_overflow"):
                warnings.append("手机端（390px）存在横向溢出，建议检查响应式布局")

    all_errors = list(static["errors"]) + runtime_errors
    check_status = "passed" if not all_errors else "failed"

    desktop_file = out_dir / "desktop.png"
    mobile_file = out_dir / "mobile.png"
    browser_ok = bool(browser_report.get("ok"))
    has_desktop = browser_ok and desktop_file.is_file()
    has_mobile = browser_ok and mobile_file.is_file()

    report_to_store = {
        "checked_at": utcnow_iso(),
        "preview_run_id": run_id,
        "check_status": check_status,
        "content_sha256": static["content_sha256"],
        "entry_path": static["entry_path"],
        "file_count": static["file_count"],
        "total_bytes": static["total_bytes"],
        "errors": all_errors,
        "warnings": warnings,
        "broken_local_refs": static["broken_local_refs"],
        "desktop": browser_report.get("desktop") if browser_ok else None,
        "mobile": browser_report.get("mobile") if browser_ok else None,
        "console_errors": browser_report.get("console_errors") or [],
        "page_errors": browser_report.get("page_errors") or [],
        "failed_requests": browser_report.get("failed_requests") or [],
        "blocked_requests": browser_report.get("blocked_requests") or [],
        "load_ms": browser_report.get("load_ms"),
    }
    _save_check_result(settings, version_id, check_status, report_to_store)
    if check_status == "failed":
        try:
            from . import studio_events
            owner_pid = persona_id or studio_creations.get_creation(settings, creation_id)["persona_id"]
            studio_events.record_preview_failed_event(
                settings, creation_id=creation_id, persona_id=owner_pid, version_id=version_id, errors=all_errors
            )
        except Exception:
            pass

    result: dict[str, Any] = {
        "creation_id": creation_id,
        "version_id": version_id,
        "preview_run_id": run_id,
        "content_sha256": static["content_sha256"],
        "check_status": check_status,
        "errors": all_errors,
        "warnings": warnings,
        "diagnostics": report_to_store,
        "screenshots": {
            "desktop": f"/api/studio/creations/{creation_id}/versions/{version_id}/preview/desktop?run_id={run_id}" if has_desktop else None,
            "mobile": f"/api/studio/creations/{creation_id}/versions/{version_id}/preview/mobile?run_id={run_id}" if has_mobile else None,
        },
    }
    if include_image_paths:
        paths = []
        if has_desktop:
            paths.append({"label": f"desktop_preview_{version_id}", "path": str(desktop_file)})
        if has_mobile:
            paths.append({"label": f"mobile_preview_{version_id}", "path": str(mobile_file)})
        result["_preview_image_paths"] = paths
    return result

