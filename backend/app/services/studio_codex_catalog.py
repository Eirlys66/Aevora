"""人格工作室 Codex 可用性探测、模型目录缓存与模型/思考等级校验。

从 ``studio_codex.py`` 拆分出的独立职责模块；对外仍经 ``studio_codex`` 导出，
共享同一份内存缓存锁与字典实例，并兼容对 ``studio_codex`` 属性的测试 monkeypatch。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import selectors
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable

from ..config import Settings
from ..errors import InvalidRequest
from .studio_codex_runner import _kill_codex_process_group


def _studio_codex_attr(name: str, default: Any) -> Any:
    mod = sys.modules.get(f"{__package__}.studio_codex")
    if mod is not None and hasattr(mod, name):
        return getattr(mod, name)
    return default


def check_codex_availability(settings: Settings) -> dict[str, Any]:
    """Check whether Studio Codex execution boundary is configured and executable (ProtectHome-safe)."""
    issues: list[str] = []
    if not getattr(settings, "studio_codex_enabled", True):
        return {
            "enabled": False,
            "ready": False,
            "codex_bin": None,
            "codex_home": None,
            "issues": ["工作室 Codex 委托开关已关闭"],
        }

    configured_bin = (getattr(settings, "studio_codex_bin", "") or "").strip()
    if configured_bin:
        codex_bin = configured_bin if (Path(configured_bin).is_file() and os.access(configured_bin, os.X_OK)) else None
        if not codex_bin:
            issues.append(f"配置的 AEVORA_STUDIO_CODEX_BIN 不存在或不可执行：{configured_bin}")
    else:
        codex_bin = shutil.which("codex")
        if not codex_bin:
            issues.append("未找到可执行的 Codex CLI（请配置 AEVORA_STUDIO_CODEX_BIN 或确保 PATH 中存在 codex）")

    def _paths_overlap(a: Path, b: Path) -> bool:
        return a == b or a in b.parents or b in a.parents

    configured_home = (getattr(settings, "studio_codex_home", "") or "").strip()
    codex_home: str | None = None
    if not configured_home:
        issues.append(
            "未配置独立的工作室 Codex 运行目录 AEVORA_STUDIO_CODEX_HOME（禁止回落到当前进程 HOME；"
            "请配置专用隔离目录，未就绪时仅停用委托，保留自制能力）"
        )
    else:
        home_p = Path(configured_home).resolve()
        if not home_p.is_dir() or not os.access(home_p, os.R_OK | os.W_OK | os.X_OK):
            issues.append(f"配置的 AEVORA_STUDIO_CODEX_HOME 目录不存在或不可读写：{configured_home}")
        else:
            try:
                mode_bits = home_p.stat().st_mode
                world_writable = bool(mode_bits & 0o002)
            except OSError:
                world_writable = False

            forbidden_exact = {Path("/"), Path("/tmp").resolve(), Path("/var/tmp").resolve(), Path("/home").resolve()}
            forbidden_trees: list[tuple[str, Path]] = []

            # 1. Host / current process HOME
            env_home = (os.environ.get("HOME") or "").strip()
            if env_home:
                try:
                    forbidden_trees.append(("当前进程/宿主 HOME", Path(env_home).resolve()))
                except OSError:
                    pass
            try:
                forbidden_trees.append(("用户主目录", Path.home().resolve()))
            except Exception:
                pass

            # 2. Persona executor workspace tree (ENV_ROOT)
            try:
                from . import daily_executor as _de
                forbidden_trees.append(("人格工作区目录", Path(_de.ENV_ROOT).resolve()))
            except Exception:
                pass

            # 3. API private data / root / projects / artifacts / media dirs
            for label, attr in (
                ("API 私有数据目录", "db_path"),
                ("应用根目录", "root"),
                ("项目目录", "projects_dir"),
                ("产物目录", "artifacts_dir"),
                ("媒体目录", "daily_media_dir"),
            ):
                val = getattr(settings, attr, None)
                if val:
                    try:
                        p_val = Path(val).parent.resolve() if attr == "db_path" else Path(val).resolve()
                        forbidden_trees.append((label, p_val))
                    except OSError:
                        pass

            # 4. Repair-zone codex socket AND separated state directories (e.g. /opt/Aevora-codex-state)
            repair_sock = (getattr(settings, "codex_socket", "") or "").strip()
            if repair_sock:
                try:
                    forbidden_trees.append(("修理区 Codex socket 目录", Path(repair_sock).resolve().parent))
                except OSError:
                    pass
            repair_state_candidates: list[Path] = [Path("/opt/Aevora-codex-state")]
            env_repair_state = (os.environ.get("AEVORA_CODEX_STATE_DIR") or "").strip()
            if env_repair_state:
                repair_state_candidates.append(Path(env_repair_state))
            if getattr(settings, "root", None):
                root_p = Path(settings.root).resolve()
                repair_state_candidates.append(root_p.parent / f"{root_p.name}-codex-state")
                repair_state_candidates.append(root_p.parent / "codex-state")
            for cand in repair_state_candidates:
                try:
                    forbidden_trees.append(("修理区 Codex 状态目录", cand.resolve()))
                except OSError:
                    pass

            overlap_reason: str | None = None
            if world_writable:
                overlap_reason = f"AEVORA_STUDIO_CODEX_HOME 不得为全局可写目录（权限过宽）：{configured_home}"
            elif home_p in forbidden_exact:
                overlap_reason = f"AEVORA_STUDIO_CODEX_HOME 不得直接指向系统公共目录：{home_p}"
            else:
                for label, tree in forbidden_trees:
                    if _paths_overlap(home_p, tree):
                        overlap_reason = f"AEVORA_STUDIO_CODEX_HOME 不得与{label}（{tree}）重叠（相同或互为父子目录）"
                        break

            if overlap_reason:
                issues.append(overlap_reason)
            else:
                codex_home = str(home_p)

    return {
        "enabled": True,
        "ready": not issues,
        "isolated_home": codex_home is not None,
        "codex_bin": codex_bin,
        "codex_home": codex_home,
        "sandbox_per_turn": True,
        "readonly_discuss_copy": True,
        "issues": issues,
    }



_CATALOG_CACHE_LOCK = threading.Lock()
_CATALOG_CACHE: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
_LAST_LIVE_PROBE_WALL: dict[tuple[str, str], float] = {}
_CATALOG_TTL_SECONDS = 60.0
_CATALOG_FILE_MAX_AGE_SECONDS = 3600.0
_EFFORT_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_FORBIDDEN_MODEL_PLACEHOLDERS = frozenset({
    "default", "auto", "automatic", "none", "null", "inherit", "system",
})
_FORBIDDEN_EFFORT_PLACEHOLDERS = frozenset({
    "default", "auto", "automatic", "none", "null", "inherit", "system",
})

# Optional test hook: callable(settings, refresh=bool) -> {"available": bool, "models": [...], "error": str}
STUDIO_CATALOG_PROVIDER: Callable[..., dict[str, Any]] | None = None


def _is_forbidden_model_id(ident: str) -> bool:
    return ident.strip().lower() in _FORBIDDEN_MODEL_PLACEHOLDERS


def _is_forbidden_effort(val: str) -> bool:
    return val.strip().lower() in _FORBIDDEN_EFFORT_PLACEHOLDERS


def _normalize_catalog_models(raw_models: Any) -> list[dict[str, Any]]:
    """Normalize Codex model catalog entries (from models_cache.json or app-server model/list).
    Explicitly excludes semantic placeholders (default/auto/none/inherit/system) for BOTH model
    IDs and reasoning efforts, and never synthesizes fallback values.
    """
    if not isinstance(raw_models, list):
        return []
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for item in raw_models:
        if not isinstance(item, dict):
            continue
        if item.get("hidden") or item.get("visibility") == "hide":
            continue
        ident = item.get("model") or item.get("slug") or item.get("id")
        if not isinstance(ident, str) or not (0 < len(ident.strip()) <= 120):
            continue
        ident = ident.strip()
        if _is_forbidden_model_id(ident) or ident in seen:
            continue
        modalities = item.get("inputModalities") or item.get("input_modalities")
        if isinstance(modalities, list) and "text" not in modalities:
            continue
        efforts: list[str] = []
        raw_efforts = (
            item.get("reasoning_efforts")
            or item.get("supportedReasoningEfforts")
            or item.get("supported_reasoning_levels")
            or []
        )
        if isinstance(raw_efforts, list):
            for opt in raw_efforts:
                val = None
                if isinstance(opt, str):
                    val = opt.strip()
                elif isinstance(opt, dict):
                    val = str(opt.get("reasoningEffort") or opt.get("effort") or "").strip()
                if (
                    val
                    and _EFFORT_RE.fullmatch(val)
                    and not _is_forbidden_effort(val)
                    and val not in efforts
                ):
                    efforts.append(val)
        if not efforts:
            continue
        name = str(item.get("displayName") or item.get("display_name") or item.get("name") or ident).strip()[:160]
        seen.add(ident)
        out.append({"id": ident, "name": name, "reasoning_efforts": efforts})
    return out[:500]


_STUDIO_CATALOG_CACHE_FILE = "studio_models_cache.json"


def _write_studio_catalog_disk_cache(codex_home: str, result: dict[str, Any], wall_now: float) -> None:
    """Atomically persist studio's latest live-probed catalog inside studio_codex_home (mode 0600).
    Never modifies Codex CLI's own models_cache.json. Ensures process restarts do not regress
    to an older models_cache.json.
    """
    if not codex_home:
        return
    home_dir = Path(codex_home)
    if not home_dir.is_dir():
        return
    payload = {
        "recorded_at": float(wall_now),
        "available": bool(result.get("available")),
        "models": list(result.get("models") or []),
        "error": str(result.get("error") or ""),
    }
    tmp_path = home_dir / f".{_STUDIO_CATALOG_CACHE_FILE}.tmp.{os.getpid()}.{threading.get_ident()}"
    dst_path = home_dir / _STUDIO_CATALOG_CACHE_FILE
    try:
        fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        finally:
            os.close(fd)
        os.replace(tmp_path, dst_path)
    except OSError:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def _read_studio_catalog_disk_cache(
    codex_home: str,
    *,
    max_age_seconds: float = _CATALOG_FILE_MAX_AGE_SECONDS,
) -> tuple[dict[str, Any] | None, float]:
    """Read studio's persisted live-probe cache. Returns ``(fresh_result_or_None, recorded_at)``."""
    if not codex_home:
        return None, 0.0
    dst_path = Path(codex_home) / _STUDIO_CATALOG_CACHE_FILE
    if not dst_path.is_file():
        return None, 0.0
    try:
        data = json.loads(dst_path.read_text(encoding="utf-8"))
    except Exception:
        return None, 0.0
    if not isinstance(data, dict):
        return None, 0.0
    try:
        recorded_at = float(data.get("recorded_at") or 0.0)
    except (TypeError, ValueError):
        recorded_at = 0.0
    if recorded_at <= 0.0:
        return None, 0.0
    if max_age_seconds > 0 and (time.time() - recorded_at) > max_age_seconds:
        return None, recorded_at
    models = _normalize_catalog_models(data.get("models"))
    avail = bool(data.get("available")) and bool(models)
    err = "" if avail else str(data.get("error") or "工作室 Codex 模型目录不可用")
    return {"available": avail, "models": models, "error": err}, recorded_at


def _probe_catalog_from_cache_file(codex_home: str, *, max_age_seconds: float = _CATALOG_FILE_MAX_AGE_SECONDS) -> list[dict[str, Any]]:
    if not codex_home:
        return []
    cache_path = Path(codex_home) / "models_cache.json"
    if not cache_path.is_file():
        return []
    try:
        st = cache_path.stat()
        if max_age_seconds > 0 and (time.time() - st.st_mtime) > max_age_seconds:
            return []
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except Exception:
        return []
    if isinstance(data, dict):
        return _normalize_catalog_models(data.get("models") or data.get("data"))
    return _normalize_catalog_models(data)


def _probe_catalog_via_app_server(
    codex_bin: str,
    codex_home: str,
    *,
    total_timeout_s: float = 4.0,
) -> tuple[list[dict[str, Any]], str]:
    """Query studio's own Codex CLI app-server (initialize + model/list) using minimal studio env
    and non-blocking selector I/O with an interruptible hard wall-clock deadline.
    Never blocks past ``total_timeout_s`` even on silent/half-line/stalled subprocesses.
    """
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": codex_home,
        "CODEX_HOME": codex_home,
        "TMPDIR": tempfile.gettempdir(),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }
    if os.path.dirname(codex_bin) and os.path.dirname(codex_bin) not in env["PATH"].split(":"):
        env["PATH"] = f"{os.path.dirname(codex_bin)}:{env['PATH']}"
    proc: subprocess.Popen[bytes] | None = None
    sel = selectors.DefaultSelector()
    deadline = time.monotonic() + max(0.5, float(total_timeout_s))
    try:
        proc = subprocess.Popen(
            [codex_bin, "app-server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            start_new_session=True,
        )
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        os.set_blocking(proc.stdout.fileno(), False)
        os.set_blocking(proc.stderr.fileno(), False)
        sel.register(proc.stdout, selectors.EVENT_READ, data="stdout")
        sel.register(proc.stderr, selectors.EVENT_READ, data="stderr")

        stdout_buf = bytearray()
        stderr_buf = bytearray()
        stdout_eof = False
        req_id = 0

        def _send(msg: dict[str, Any]) -> None:
            raw = (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")
            proc.stdin.write(raw)
            proc.stdin.flush()

        def _read_line_until_deadline() -> str | None:
            nonlocal stdout_eof
            while True:
                nl = stdout_buf.find(b"\n")
                if nl != -1:
                    line_bytes = bytes(stdout_buf[:nl])
                    del stdout_buf[: nl + 1]
                    return line_bytes.decode("utf-8", errors="replace")
                if stdout_eof:
                    return None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("codex app-server catalog probe timed out")
                events = sel.select(timeout=min(remaining, 0.25))
                for key, _ in events:
                    try:
                        chunk = os.read(key.fileobj.fileno(), 4096)
                    except BlockingIOError:
                        continue
                    if key.data == "stdout":
                        if not chunk:
                            stdout_eof = True
                            sel.unregister(key.fileobj)
                        else:
                            stdout_buf.extend(chunk)
                    else:
                        if not chunk:
                            sel.unregister(key.fileobj)
                        elif len(stderr_buf) < 4096:
                            stderr_buf.extend(chunk[: 4096 - len(stderr_buf)])

        def _call(method: str, params: dict[str, Any]) -> dict[str, Any]:
            nonlocal req_id
            req_id += 1
            cur_id = req_id
            _send({"jsonrpc": "2.0", "id": cur_id, "method": method, "params": params})
            while True:
                line = _read_line_until_deadline()
                if line is None:
                    raise RuntimeError(f"codex app-server exited before responding to {method}")
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if isinstance(obj, dict) and obj.get("id") == cur_id:
                    if "error" in obj:
                        raise RuntimeError(str(obj["error"]))
                    return obj.get("result") if isinstance(obj.get("result"), dict) else {}

        _call(
            "initialize",
            {"clientInfo": {"name": "aevora_studio", "version": "1.0.0"}, "capabilities": {"experimentalApi": True}},
        )
        _send({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        all_raw: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(5):
            res = _call("model/list", {"limit": 100, "cursor": cursor, "includeHidden": False})
            batch = res.get("data")
            if isinstance(batch, list):
                all_raw.extend(batch)
            cursor = res.get("nextCursor")
            if not cursor:
                break
        models = _normalize_catalog_models(all_raw)
        if not models:
            return [], "工作室 Codex 未返回可用模型列表"
        return models, ""
    except Exception as exc:
        return [], f"无法读取工作室 Codex 模型目录：{type(exc).__name__}"
    finally:
        try:
            sel.close()
        except Exception:
            pass
        if proc is not None:
            try:
                _kill_codex_process_group(proc.pid)
            except Exception:
                pass
            try:
                proc.wait(timeout=1.0)
            except Exception:
                pass


def get_cached_studio_codex_catalog(settings: Settings) -> dict[str, Any] | None:
    """Return an already-available catalog snapshot with ZERO subprocess spawning.

    Used by fast status endpoints (e.g. GET /personas/{id}/controls) so that a slow or
    stalled Codex CLI can NEVER delay rendering the Pause / Interrupt controls.
    """
    if _studio_codex_attr('STUDIO_CATALOG_PROVIDER', STUDIO_CATALOG_PROVIDER) is not None:
        return None
    avail = _studio_codex_attr('check_codex_availability', check_codex_availability)(settings)
    codex_home = str(avail.get("codex_home") or "").strip()
    codex_bin = str(avail.get("codex_bin") or "").strip()
    cache_key = (codex_bin, codex_home)
    now_m = time.monotonic()

    file_mtime = 0.0
    if codex_home:
        cp = Path(codex_home) / "models_cache.json"
        if cp.is_file():
            try:
                file_mtime = cp.stat().st_mtime
            except OSError:
                file_mtime = 0.0

    with _CATALOG_CACHE_LOCK:
        hit = _CATALOG_CACHE.get(cache_key)
        last_live = _LAST_LIVE_PROBE_WALL.get(cache_key, 0.0)
        if hit is not None and hit[0] > now_m:
            entry_wall = float(hit[1].get("_recorded_at") or 0.0)
            if file_mtime <= entry_wall:
                return {k: v for k, v in hit[1].items() if not k.startswith("_")}

    disk_res, disk_recorded_at = _read_studio_catalog_disk_cache(codex_home)
    effective_live_wall = max(last_live, disk_recorded_at)
    if disk_res is not None and file_mtime <= disk_recorded_at:
        return disk_res
    if effective_live_wall > 0.0 and file_mtime <= effective_live_wall:
        return None
    cached_file_models = _probe_catalog_from_cache_file(codex_home)
    if cached_file_models:
        return {"available": True, "models": cached_file_models, "error": ""}
    return None


def get_studio_codex_catalog(settings: Settings, *, refresh: bool = False) -> dict[str, Any]:
    """Return actual models & supported reasoning efforts for the Studio Codex environment.

    Unified cache priority:
    1. When ``refresh=True``, ALWAYS bypasses in-memory cache and ``models_cache.json`` to query
       the live studio Codex app-server (and stores the fresh result in ``_CATALOG_CACHE`` so
       subsequent save / admission checks immediately see the refreshed models instead of a
       stale ``models_cache.json``!).
    2. When ``refresh=False``, checks ``_CATALOG_CACHE`` FIRST (unless ``models_cache.json``
       was modified AFTER the in-memory live probe), then falls back to fresh ``models_cache.json``,
       then probes live app-server.
    3. Never returns hardcoded/fallback defaults when the catalog is unavailable.
    """
    _prov = _studio_codex_attr('STUDIO_CATALOG_PROVIDER', STUDIO_CATALOG_PROVIDER)
    if _prov is not None:
        raw = _prov(settings, refresh=refresh)
        models = _normalize_catalog_models(raw.get("models") if isinstance(raw, dict) else [])
        avail_flag = bool(raw.get("available")) and bool(models) if isinstance(raw, dict) else False
        err = str(raw.get("error") or "") if isinstance(raw, dict) else "模型目录不可用"
        return {"available": avail_flag, "models": models, "error": "" if avail_flag else (err or "模型目录不可用")}

    avail = _studio_codex_attr('check_codex_availability', check_codex_availability)(settings)
    codex_home = str(avail.get("codex_home") or "").strip()
    codex_bin = str(avail.get("codex_bin") or "").strip()
    cache_key = (codex_bin, codex_home)
    now_m = time.monotonic()

    if not refresh:
        file_mtime = 0.0
        if codex_home:
            cp = Path(codex_home) / "models_cache.json"
            if cp.is_file():
                try:
                    file_mtime = cp.stat().st_mtime
                except OSError:
                    file_mtime = 0.0

        # Priority 1: Fresh in-memory live-probe result (takes precedence over older models_cache.json!)
        with _CATALOG_CACHE_LOCK:
            hit = _CATALOG_CACHE.get(cache_key)
            last_live = _LAST_LIVE_PROBE_WALL.get(cache_key, 0.0)
            if hit is not None and hit[0] > now_m:
                entry_wall = float(hit[1].get("_recorded_at") or 0.0)
                if file_mtime <= entry_wall:
                    return {k: v for k, v in hit[1].items() if not k.startswith("_")}

        # Priority 1b: Persisted studio_models_cache.json from prior live probe (survives process restart!)
        disk_res, disk_recorded_at = _read_studio_catalog_disk_cache(codex_home)
        effective_live_wall = max(last_live, disk_recorded_at)
        if disk_res is not None and file_mtime <= disk_recorded_at:
            with _CATALOG_CACHE_LOCK:
                _LAST_LIVE_PROBE_WALL[cache_key] = effective_live_wall
                _CATALOG_CACHE[cache_key] = (
                    now_m + _CATALOG_TTL_SECONDS,
                    {**disk_res, "_recorded_at": disk_recorded_at},
                )
            return dict(disk_res)

        # Priority 2: Fresh models_cache.json ONLY if newer than any prior live probe (in-memory or persisted)
        if effective_live_wall == 0.0 or file_mtime > effective_live_wall:
            cached_file_models = _probe_catalog_from_cache_file(codex_home)
            if cached_file_models:
                return {"available": True, "models": cached_file_models, "error": ""}

    if not avail.get("ready") or not codex_bin or not codex_home:
        brief = avail["issues"][0] if avail.get("issues") else "工作室 Codex 执行环境尚未就绪"
        fail_res = {"available": False, "models": [], "error": brief}
        if refresh:
            wall_now = time.time()
            with _CATALOG_CACHE_LOCK:
                _LAST_LIVE_PROBE_WALL[cache_key] = wall_now
                _CATALOG_CACHE[cache_key] = (
                    now_m + _CATALOG_TTL_SECONDS,
                    {**fail_res, "_recorded_at": wall_now},
                )
        return fail_res

    models, err = _probe_catalog_via_app_server(codex_bin, codex_home)
    result = {"available": bool(models), "models": models, "error": "" if models else err}
    wall_now = time.time()
    with _CATALOG_CACHE_LOCK:
        _LAST_LIVE_PROBE_WALL[cache_key] = wall_now
        _CATALOG_CACHE[cache_key] = (
            now_m + _CATALOG_TTL_SECONDS,
            {**result, "_recorded_at": wall_now},
        )
    _write_studio_catalog_disk_cache(codex_home, result, wall_now)
    return dict(result)


def validate_codex_model_choice(
    settings: Settings,
    codex_model: str | None,
    codex_reasoning_effort: str | None,
    *,
    catalog: dict[str, Any] | None = None,
) -> tuple[bool, str | None, str | None]:
    """Validate a (codex_model, codex_reasoning_effort) pair against the live studio catalog.
    Rejects semantic placeholders (default/auto/none/inherit/system) unconditionally.
    Pass ``catalog`` to perform pure in-memory validation without any subprocess/disk I/O.
    """
    m = (codex_model or "").strip() if isinstance(codex_model, str) else ""
    e = (codex_reasoning_effort or "").strip() if isinstance(codex_reasoning_effort, str) else ""
    if not m or not e:
        return False, "missing", "尚未设置该人格的 Codex 执行模型与思考等级，请在工作室选择并保存。"
    if _is_forbidden_model_id(m):
        return False, "model_placeholder_forbidden", f"禁止将「{m}」作为执行模型，必须明确选择具体模型。"
    if _is_forbidden_effort(e) or not _EFFORT_RE.fullmatch(e):
        return False, "effort_placeholder_forbidden", f"禁止将「{e}」作为思考等级，必须明确选择具体等级。"
    cat = catalog if catalog is not None else get_studio_codex_catalog(settings)
    if not cat.get("available"):
        return False, "catalog_unavailable", f"当前工作室 Codex 模型目录不可用，请检查执行环境设置（{cat.get('error') or '目录未就绪'}）。"
    entry = next((item for item in cat["models"] if item["id"] == m), None)
    if entry is None:
        return False, "model_unavailable", f"已保存的 Codex 执行模型「{m}」已不可用或已下架，请重新选择并保存。"
    if e not in entry["reasoning_efforts"]:
        return False, "effort_unsupported", f"模型「{m}」不支持已保存的思考等级「{e}」，请重新选择并保存。"
    return True, None, None
