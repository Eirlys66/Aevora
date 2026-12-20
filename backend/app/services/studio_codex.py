"""人格工作室独立长期 Codex 对话窗口与后台委托服务（A5）。

核心契约：
- 每个作品拥有独立命名空间与稳定 ``studio_sessions``；首次发言才创建 Codex 线程，
  后续默认恢复同一线程；不同作品、不同人格与修理区完全隔离。
- 讨论模式（``discuss``）严格只读，不拿写锁、不改作品目录；修改模式（``edit``）
  在隔离副本中执行，回写前比对 ``base_sha256``，冲突时绝不覆盖人格新改动。
- 发言先持久化再派发，按 ``(creation_id, request_id)`` 幂等去重；流式事件按序持久化
  支持 ``after_seq`` 断线重放；中断只结束当次执行。
- 底层线程确认不可恢复（``ThreadLostError``）时保留全部原历史，在同窗口创建下一代线程，
  记录接续原因与上下文摘要并写入 ``thread_handoff`` 显式事件。
- 不复用修理区的 ``test`` 提交、宿主维护或发布能力；项目交流绝不进入日常记忆蒸馏。
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
import re
import signal
import time
from pathlib import Path
import selectors
import shutil
import subprocess
import tempfile
import threading
from typing import Any, Callable

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, InvalidRequest, NotFound, ServiceUnavailable
from ..ids import new_id
from . import studio_controls, studio_creations

VALID_MODES = frozenset({"discuss", "edit"})
MAX_EVENT_ITEMS = 200

_ACTIVE_LOCK = threading.Lock()
_ACTIVE_RUNS: dict[str, dict[str, Any]] = {}


def active_turn_ids() -> set[str]:
    with _ACTIVE_LOCK:
        return {str(v['turn_id']) for v in _ACTIVE_RUNS.values() if v.get('turn_id')}



class ThreadLostError(RuntimeError):
    """Raised by the runner when the underlying Codex thread can no longer be resumed."""


def _today_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def session_namespace(settings: Settings, persona_id: str, creation_id: str, generation: int) -> str:
    db_hash = hashlib.sha256(str(settings.db_path).encode("utf-8")).hexdigest()[:16]
    return f"studio:{db_hash}:{persona_id}:{creation_id}:g{generation}"


def _build_handoff_summary(settings: Settings, conn, creation_id: str, persona_id: str) -> str:
    ws_dir = studio_creations.creation_workspace_dir(persona_id, creation_id)
    parts: list[str] = []
    proj_md = ws_dir / "PROJECT.md"
    if proj_md.is_file():
        parts.append("PROJECT.md:\n" + proj_md.read_text(encoding="utf-8", errors="replace")[:1500])
    try:
        _, count, _, files = studio_creations.compute_directory_digest(ws_dir)
        file_list = ", ".join(rel for rel, _, _ in files[:25])
        parts.append(f"当前文件（{count} 个）：{file_list or '空'}")
    except Exception:
        pass
    accepted = conn.execute(
        "SELECT version_no, review_note FROM studio_versions WHERE creation_id=? AND review_status='accepted' "
        "ORDER BY version_no DESC LIMIT 1",
        (creation_id,),
    ).fetchone()
    if accepted:
        parts.append(f"最近验收版本：v{accepted['version_no']}（{accepted['review_note'] or '无备注'}）")
    recent_turns = conn.execute(
        "SELECT seq, mode, prompt_text FROM studio_turns WHERE creation_id=? ORDER BY seq DESC LIMIT 3",
        (creation_id,),
    ).fetchall()
    if recent_turns:
        brief = "；".join(f"#{r['seq']}[{r['mode']}]: {r['prompt_text'][:80]}" for r in reversed(recent_turns))
        parts.append(f"近期需求：{brief}")
    return "\n".join(parts)[:3500]


def _append_turn_event(conn, turn_id: str, event_type: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
    row = conn.execute("SELECT events_json FROM studio_turns WHERE id=?", (turn_id,)).fetchone()
    events = json.loads(row["events_json"]) if row and row["events_json"] else []
    seq = (events[-1]["seq"] + 1) if events else 1
    ev = {"seq": seq, "type": event_type, "at": utcnow_iso(), "data": data or {}}
    events.append(ev)
    if len(events) > MAX_EVENT_ITEMS:
        events = events[-MAX_EVENT_ITEMS:]
    conn.execute(
        "UPDATE studio_turns SET events_json=?, updated_at=? WHERE id=?",
        (json.dumps(events, ensure_ascii=False), ev["at"], turn_id),
    )
    return ev


def _emit_studio_event(
    conn,
    *,
    creation_id: str,
    persona_id: str,
    turn_id: str,
    event_type: str,
    dedupe_key: str,
    version_id: str | None = None,
    payload: dict[str, Any] | None = None,
) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO studio_events "
        "(id, creation_id, persona_id, turn_id, version_id, event_type, dedupe_key, payload_json, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            new_id("cevt"),
            creation_id,
            persona_id,
            turn_id,
            version_id,
            event_type,
            dedupe_key,
            json.dumps(payload or {}, ensure_ascii=False),
            utcnow_iso(),
        ),
    )


def _daily_delegation_count(conn, persona_id: str) -> int:
    return studio_controls.daily_delegation_used(conn, persona_id, utc_day=_today_utc())


def _turn_config_verification(
    spec_model: str | None,
    spec_effort: str | None,
    actual_model: str | None,
    actual_effort: str | None,
) -> dict[str, Any]:
    if not spec_model and not spec_effort:
        return {"config_verification": "unrecorded", "config_mismatch_detail": None}
    if not actual_model and not actual_effort:
        return {"config_verification": "user_specified", "config_mismatch_detail": None}
    mismatches: list[str] = []
    if actual_model and spec_model and actual_model != spec_model:
        mismatches.append(f"模型不一致（指定 {spec_model}，实际 {actual_model}）")
    if actual_effort and spec_effort and actual_effort != spec_effort:
        mismatches.append(f"思考等级不一致（指定 {spec_effort}，实际 {actual_effort}）")
    if mismatches:
        return {"config_verification": "mismatch", "config_mismatch_detail": "；".join(mismatches)}
    if actual_model == spec_model and actual_effort == spec_effort:
        return {"config_verification": "verified", "config_mismatch_detail": None}
    return {"config_verification": "user_specified", "config_mismatch_detail": None}


def _serialize_turn(row: Any, *, after_seq: int = 0) -> dict[str, Any]:
    events = json.loads(row["events_json"]) if row["events_json"] else []
    if after_seq > 0:
        events = [e for e in events if int(e.get("seq", 0)) > after_seq]
    return {
        "id": row["id"],
        "session_id": row["session_id"],
        "creation_id": row["creation_id"],
        "persona_id": row["persona_id"],
        "seq": int(row["seq"]),
        "request_id": row["request_id"],
        "actor": row["actor"],
        "mode": row["mode"],
        "prompt_text": row["prompt_text"],
        "reply_text": row["reply_text"],
        "status": row["status"],
        "codex_thread_id": row["codex_thread_id"],
        "codex_model": row["codex_model"] if "codex_model" in row.keys() else None,
        "codex_reasoning_effort": row["codex_reasoning_effort"] if "codex_reasoning_effort" in row.keys() else None,
        "actual_codex_model": row["actual_codex_model"] if "actual_codex_model" in row.keys() else None,
        "actual_codex_reasoning_effort": row["actual_codex_reasoning_effort"] if "actual_codex_reasoning_effort" in row.keys() else None,
        **_turn_config_verification(
            row["codex_model"] if "codex_model" in row.keys() else None,
            row["codex_reasoning_effort"] if "codex_reasoning_effort" in row.keys() else None,
            row["actual_codex_model"] if "actual_codex_model" in row.keys() else None,
            row["actual_codex_reasoning_effort"] if "actual_codex_reasoning_effort" in row.keys() else None,
        ),
        "base_sha256": row["base_sha256"],
        "result_version_id": row["result_version_id"],
        "error_code": row["error_code"],
        "error_message": row["error_message"],
        "events": events,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "finished_at": row["finished_at"],
    }


_THREAD_LOST_ERROR_CODES = frozenset({
    "thread_not_found",
    "session_not_found",
    "unknown_thread",
    "conversation_not_found",
    "invalid_thread_id",
    "thread_expired",
})
_TRANSIENT_ERROR_CODES = frozenset({
    "network_error",
    "network_timeout",
    "timeout",
    "timed_out",
    "rate_limit",
    "rate_limit_exceeded",
    "quota_exceeded",
    "service_unavailable",
    "overloaded",
    "internal_error",
    "upstream_error",
    "connection_error",
    "bad_gateway",
    "gateway_timeout",
    "429",
    "500",
    "502",
    "503",
    "504",
})
_TRANSIENT_TEXT_HINTS = (
    "network timeout",
    "temporary network",
    "temporarily unavailable",
    "connection reset",
    "connection refused",
    "econnreset",
    "econnrefused",
    "etimedout",
    "rate limit",
    "too many requests",
    "service unavailable",
    "502 bad gateway",
    "503 service",
    "504 gateway",
)
_THREAD_LOST_PATTERNS = (
    "thread not found",
    "session not found",
    "unknown thread",
    "no such thread",
    "conversation not found",
    "thread_not_found",
    "session_not_found",
    "invalid thread id",
)
_SECRET_RE = re.compile(r"(Bearer\s+[A-Za-z0-9._\-]+|sk-[A-Za-z0-9_\-]{8,})", re.IGNORECASE)
MAX_STDERR_LOG_CHARS = 8192


def _redact_log(text: str) -> str:
    return _SECRET_RE.sub("[REDACTED]", text or "")


def _is_thread_lost_error(text: str) -> bool:
    low = (text or "").lower()
    if any(h in low for h in _TRANSIENT_TEXT_HINTS):
        return False
    return any(pat in low for pat in _THREAD_LOST_PATTERNS)


def _classify_thread_lost(
    structured_errors: list[dict[str, str]],
    fallback_text: str,
) -> bool:
    """Structured error code takes strict precedence over free-form text.

    - Explicit transient / rate-limit / unknown error codes NEVER trigger thread replacement.
    - Only explicit thread-lost error codes (or unambiguous unstructured thread-not-found text
      without transient hints) return True.
    """
    codes = [str(item.get("code") or "").strip().lower() for item in structured_errors if str(item.get("code") or "").strip()]
    if codes:
        if any(c in _TRANSIENT_ERROR_CODES for c in codes):
            return False
        if any(c in _THREAD_LOST_ERROR_CODES for c in codes):
            return True
        # Unknown structured error code: stay conservative and preserve the existing thread!
        return False
    # Structured errors without codes: inspect their messages with transient guard
    if structured_errors:
        joined = "\n".join(str(item.get("message") or "") for item in structured_errors)
        return _is_thread_lost_error(joined)
    return _is_thread_lost_error(fallback_text)


def _kill_codex_process_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except PermissionError:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            return
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        try:
            os.killpg(pid, 0)
            time.sleep(0.05)
        except ProcessLookupError:
            return
        except PermissionError:
            break
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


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
    if STUDIO_CATALOG_PROVIDER is not None:
        return None
    avail = check_codex_availability(settings)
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
    if STUDIO_CATALOG_PROVIDER is not None:
        raw = STUDIO_CATALOG_PROVIDER(settings, refresh=refresh)
        models = _normalize_catalog_models(raw.get("models") if isinstance(raw, dict) else [])
        avail_flag = bool(raw.get("available")) and bool(models) if isinstance(raw, dict) else False
        err = str(raw.get("error") or "") if isinstance(raw, dict) else "模型目录不可用"
        return {"available": avail_flag, "models": models, "error": "" if avail_flag else (err or "模型目录不可用")}

    avail = check_codex_availability(settings)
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


def _extract_jsonl_event(line: str) -> tuple[str | None, str | None, dict[str, Any] | None]:
    """Parse one Codex CLI JSONL line -> (discovered_thread_id, assistant_text_chunk, summary_event)."""
    stripped = line.strip()
    if not stripped or not stripped.startswith("{"):
        return None, None, None
    try:
        ev = json.loads(stripped)
    except Exception:
        return None, None, None
    if not isinstance(ev, dict):
        return None, None, None

    ev_type = str(ev.get("type") or "")
    tid: str | None = None
    for key in ("thread_id", "session_id"):
        val = ev.get(key)
        if isinstance(val, str) and val.strip():
            tid = val.strip()
            break
    if not tid and isinstance(ev.get("thread"), dict):
        val = ev["thread"].get("id")
        if isinstance(val, str) and val.strip():
            tid = val.strip()

    text_chunk: str | None = None
    if ev_type in ("item.completed", "item.updated"):
        item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
        itype = str(item.get("type") or "")
        if itype in ("agent_message", "assistant_message", "message"):
            if isinstance(item.get("text"), str) and item["text"]:
                text_chunk = item["text"]
            elif isinstance(item.get("content"), list):
                parts = [str(p.get("text") or "") for p in item["content"] if isinstance(p, dict) and p.get("text")]
                if parts:
                    text_chunk = "".join(parts)
    elif ev_type in ("agent_message", "assistant_message", "response.output_text.done"):
        if isinstance(ev.get("text"), str) and ev["text"]:
            text_chunk = ev["text"]
    elif ev_type in ("error", "turn.failed"):
        err_obj = ev.get("error") if isinstance(ev.get("error"), dict) else {}
        code = str(ev.get("code") or err_obj.get("code") or "").strip()
        msg = str(ev.get("message") or err_obj.get("message") or ev.get("reason") or "").strip()
        combined = f"{code}: {msg}".strip(": ") if code else msg
        return tid, None, {"type": ev_type, "code": code, "message": _redact_log(combined)[:400]}

    summary = {"type": ev_type} if ev_type else None
    return tid, text_chunk, summary


def _default_codex_runner(
    *,
    settings: Settings,
    creation_id: str,
    persona_id: str,
    mode: str,
    prompt_text: str,
    work_dir: Path,
    thread_id: str | None,
    namespace: str,
    handoff_summary: str,
    cancel_event: threading.Event,
    emit: Callable[[str, dict[str, Any]], None],
    codex_model: str = "",
    codex_reasoning_effort: str = "",
) -> dict[str, Any]:
    """Isolated Studio Codex CLI runner with real thread create/resume, continuous pipe draining,
    full reply preservation, total timeout, and full process-group cleanup.
    """
    if cancel_event.is_set():
        return {"interrupted": True, "reply": "", "thread_id": thread_id}

    avail = check_codex_availability(settings)
    if not avail["ready"] or not avail["codex_bin"]:
        raise ServiceUnavailable(
            "工作室 Codex 执行环境未就绪：" + "；".join(avail["issues"])
        )
    codex_bin = avail["codex_bin"]

    effective_prompt = prompt_text
    if handoff_summary:
        effective_prompt = f"[线程接续上下文]\n{handoff_summary}\n\n[当前需求]\n{prompt_text}"
    sandbox_mode = "read-only" if mode == "discuss" else "workspace-write"

    pinned_model = (codex_model or "").strip()
    pinned_effort = (codex_reasoning_effort or "").strip()
    if not pinned_model or not pinned_effort:
        raise RuntimeError("缺少用户指定的 Codex 执行模型或思考等级，已拒绝启动执行器")
    effort_cfg = f'model_reasoning_effort="{pinned_effort}"'

    # P0-03 + R1 + Model/Effort enforcement: explicitly pass --sandbox, -m, and -c model_reasoning_effort on BOTH exec & resume!
    if thread_id:
        cmd = [
            codex_bin, "exec", "--sandbox", sandbox_mode,
            "-m", pinned_model, "-c", effort_cfg,
            "resume", thread_id, "--json", "--skip-git-repo-check", effective_prompt,
        ]
    else:
        cmd = [
            codex_bin, "exec", "--sandbox", sandbox_mode,
            "-m", pinned_model, "-c", effort_cfg,
            "--json", "--skip-git-repo-check", effective_prompt,
        ]

    # P1-09: Minimal allowlist env — never inherit API tokens or repair-zone sockets
    codex_home = avail["codex_home"] or str(work_dir)
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": codex_home,
        "CODEX_HOME": codex_home,
        "TMPDIR": tempfile.gettempdir(),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "AEVORA_STUDIO_NAMESPACE": namespace,
    }
    if os.path.dirname(codex_bin) and os.path.dirname(codex_bin) not in env["PATH"].split(":"):
        env["PATH"] = f"{os.path.dirname(codex_bin)}:{env['PATH']}"

    emit("command", {
        "sandbox": sandbox_mode,
        "work_dir": str(work_dir.name),
        "protocol": "resume" if thread_id else "exec",
        "resumed_thread_id": thread_id,
        "codex_model": pinned_model,
        "codex_reasoning_effort": pinned_effort,
    })

    proc = subprocess.Popen(
        cmd,
        cwd=str(work_dir),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        start_new_session=True,
    )

    # P1-08: Continuously drain BOTH stdout and stderr in dedicated reader threads
    discovered_tid: list[str] = []
    discovered_actual_model: list[str] = []
    discovered_actual_effort: list[str] = []
    json_messages: list[str] = []
    jsonl_errors: list[str] = []
    structured_errors: list[dict[str, str]] = []
    plain_lines: list[str] = []
    stderr_tail: list[str] = []
    stderr_len = [0]
    json_events_seen = [0]

    def _drain_stdout() -> None:
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                try:
                    _raw_obj = json.loads(line)
                    if isinstance(_raw_obj, dict):
                        _rm = _raw_obj.get("model") or (_raw_obj.get("config") or {}).get("model") if isinstance(_raw_obj.get("config"), dict) else _raw_obj.get("model")
                        if isinstance(_rm, str) and _rm.strip() and not discovered_actual_model:
                            discovered_actual_model.append(_rm.strip())
                        _re = (
                            _raw_obj.get("reasoning_effort")
                            or _raw_obj.get("model_reasoning_effort")
                            or ((_raw_obj.get("config") or {}).get("model_reasoning_effort") if isinstance(_raw_obj.get("config"), dict) else None)
                        )
                        if isinstance(_re, str) and _re.strip() and not discovered_actual_effort:
                            discovered_actual_effort.append(_re.strip())
                except Exception:
                    pass
                tid, msg_chunk, summary = _extract_jsonl_event(line)
                if tid and not discovered_tid:
                    discovered_tid.append(tid)
                if summary is not None:
                    json_events_seen[0] += 1
                    if summary.get("type") in ("error", "turn.failed"):
                        emit("codex_error", summary)
                        ecode = str(summary.get("code") or "").strip()
                        emsg = str(summary.get("message") or "").strip()
                        structured_errors.append({"code": ecode, "message": emsg})
                        if emsg:
                            jsonl_errors.append(emsg)
                if msg_chunk is not None:
                    json_messages.append(msg_chunk)
                elif summary is None and line.strip():
                    plain_lines.append(line)
        except Exception:
            pass

    def _drain_stderr() -> None:
        assert proc.stderr is not None
        try:
            for line in proc.stderr:
                clean = _redact_log(line)
                stderr_tail.append(clean)
                stderr_len[0] += len(clean)
                while stderr_len[0] > MAX_STDERR_LOG_CHARS and len(stderr_tail) > 1:
                    removed = stderr_tail.pop(0)
                    stderr_len[0] -= len(removed)
        except Exception:
            pass

    t_out = threading.Thread(target=_drain_stdout, name="studio-codex-stdout", daemon=True)
    t_err = threading.Thread(target=_drain_stderr, name="studio-codex-stderr", daemon=True)
    t_out.start()
    t_err.start()

    timeout_sec = max(10, int(getattr(settings, "studio_codex_timeout_seconds", 300)))
    deadline = time.monotonic() + timeout_sec
    timed_out = False

    try:
        while proc.poll() is None:
            if cancel_event.is_set():
                _kill_codex_process_group(proc.pid)
                t_out.join(timeout=3)
                t_err.join(timeout=3)
                return {"interrupted": True, "reply": "", "thread_id": thread_id}
            if time.monotonic() >= deadline:
                timed_out = True
                _kill_codex_process_group(proc.pid)
                break
            cancel_event.wait(0.1)

        t_out.join(timeout=5)
        t_err.join(timeout=5)

        stderr_text = "".join(stderr_tail).strip()
        if timed_out:
            raise RuntimeError(f"工作室 Codex 执行超时（>{timeout_sec}s），已终止进程组并保留现场")

        if proc.returncode != 0:
            err_parts = [p for p in (stderr_text, "\n".join(jsonl_errors).strip(), "".join(plain_lines)[-800:].strip()) if p]
            err_detail = "\n".join(err_parts).strip() or f"codex_exit_{proc.returncode}"
            if thread_id and _classify_thread_lost(structured_errors, err_detail):
                raise ThreadLostError(err_detail[:400])
            raise RuntimeError(_redact_log(err_detail)[:600])

        # Full assistant reply preserved without 16000-char hard truncation
        if json_messages:
            reply_text = "\n\n".join(m.strip() for m in json_messages if m.strip())
        else:
            reply_text = "".join(plain_lines).strip()

        final_tid = discovered_tid[0] if discovered_tid else thread_id
        if not final_tid:
            raise RuntimeError("Codex CLI 未返回真实底层线程编号（thread_id），已拒绝生成占位线程 ID")

        return {
            "reply": reply_text,
            "thread_id": final_tid,
            "interrupted": False,
            "actual_model": discovered_actual_model[0] if discovered_actual_model else None,
            "actual_reasoning_effort": discovered_actual_effort[0] if discovered_actual_effort else None,
        }
    finally:
        if proc.poll() is None:
            _kill_codex_process_group(proc.pid)
        else:
            _kill_codex_process_group(proc.pid)


CODEX_RUNNER: Callable[..., dict[str, Any]] = _default_codex_runner


def get_codex_status(
    settings: Settings,
    creation_id: str,
    *,
    persona_id: str | None = None,
) -> dict[str, Any]:
    conn = connect(settings.db_path)
    try:
        creation = studio_creations._require_creation(conn, creation_id, persona_id=persona_id)
        owner = creation["persona_id"]
        sess = conn.execute("SELECT * FROM studio_sessions WHERE creation_id=?", (creation_id,)).fetchone()
        threads = conn.execute(
            "SELECT * FROM studio_session_threads WHERE creation_id=? ORDER BY generation ASC",
            (creation_id,),
        ).fetchall()
        latest_turn = conn.execute(
            "SELECT * FROM studio_turns WHERE creation_id=? ORDER BY seq DESC LIMIT 1",
            (creation_id,),
        ).fetchone()
        ctrl = studio_controls.build_persona_studio_status(conn, settings, owner, include_host_check=True)
        rework = studio_controls.compute_creation_rework_streak(conn, creation_id)
        return {
            "creation_id": creation_id,
            "persona_id": owner,
            "codex_enabled": bool(ctrl["codex_host_enabled"]),
            "codex_ready": bool(ctrl["codex_host_ready"]),
            "codex_issues": list(ctrl["codex_host_issues"]),
            "delegation_status": creation["delegation_status"],
            "session_id": sess["id"] if sess else None,
            "session_status": sess["status"] if sess else "ready",
            "active_thread_id": sess["active_thread_id"] if sess else None,
            "thread_generation": int(sess["thread_generation"]) if sess else 0,
            "has_handoff": len(threads) > 1,
            "threads": [dict(t) for t in threads],
            "latest_turn": _serialize_turn(latest_turn) if latest_turn else None,
            "daily_used": ctrl["daily_used"],
            "daily_limit": ctrl["daily_limit"],
            "daily_remaining": ctrl["daily_remaining"],
            "quota_summary": ctrl["quota_summary"],
            "reset_at": ctrl["reset_at"],
            "enabled": ctrl["enabled"],
            "disabled_reason": ctrl["disabled_reason"],
            "disabled_at": ctrl["disabled_at"],
            "can_delegate": ctrl["can_delegate"],
            "block_reason": ctrl["block_reason"],
            "block_message": ctrl["block_message"],
            "locked": ctrl["locked"],
            "locked_until": ctrl["locked_until"],
            "consecutive_failures": ctrl["consecutive_failures"],
            "failure_rounds_today": ctrl["failure_rounds_today"],
            "running_task_count": ctrl["running_task_count"],
            "running_tasks": ctrl["running_tasks"],
            "pending_delivery_count": ctrl["pending_delivery_count"],
            "rework_streak": rework["rework_streak"],
            "rework_warning": rework["rework_warning"],
            "persona_controls": ctrl,
        }
    finally:
        conn.close()


def read_codex_chat(
    settings: Settings,
    creation_id: str,
    *,
    persona_id: str | None = None,
    limit: int = 30,
    offset: int = 0,
    query: str = "",
    after_seq: int = 0,
    page_mode: str = "latest",
    before_seq: int | None = None,
    after_turn_seq: int | None = None,
) -> dict[str, Any]:
    limit = max(1, min(int(limit), 100))
    offset = max(0, int(offset))
    conn = connect(settings.db_path)
    try:
        studio_creations._require_creation(conn, creation_id, persona_id=persona_id)
        sess = conn.execute("SELECT * FROM studio_sessions WHERE creation_id=?", (creation_id,)).fetchone()
        threads = [
            dict(t)
            for t in conn.execute(
                "SELECT * FROM studio_session_threads WHERE creation_id=? ORDER BY generation ASC",
                (creation_id,),
            ).fetchall()
        ]
        creation_row = studio_creations._require_creation(conn, creation_id, persona_id=persona_id)
        clauses = ["creation_id = ?"]
        params: list[Any] = [creation_id]
        if query.strip():
            like = f"%{query.strip()}%"
            clauses.append("(prompt_text LIKE ? OR reply_text LIKE ?)")
            params.extend([like, like])
        base_where = "WHERE " + " AND ".join(clauses)
        total = int(conn.execute(f"SELECT COUNT(*) FROM studio_turns {base_where}", params).fetchone()[0])

        eff_mode = "asc" if page_mode == "asc" else "latest"
        if after_turn_seq is not None:
            inc_clauses = [*clauses, "seq > ?"]
            inc_where = "WHERE " + " AND ".join(inc_clauses)
            rows = conn.execute(
                f"SELECT * FROM studio_turns {inc_where} ORDER BY seq ASC LIMIT ?",
                [*params, int(after_turn_seq), limit],
            ).fetchall()
        elif before_seq is not None:
            older_clauses = [*clauses, "seq < ?"]
            older_where = "WHERE " + " AND ".join(older_clauses)
            desc_rows = conn.execute(
                f"SELECT * FROM studio_turns {older_where} ORDER BY seq DESC LIMIT ?",
                [*params, int(before_seq), limit],
            ).fetchall()
            rows = list(reversed(desc_rows))
        elif eff_mode == "asc" or offset > 0:
            rows = conn.execute(
                f"SELECT * FROM studio_turns {base_where} ORDER BY seq ASC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
        else:
            desc_rows = conn.execute(
                f"SELECT * FROM studio_turns {base_where} ORDER BY seq DESC LIMIT ?",
                [*params, limit],
            ).fetchall()
            rows = list(reversed(desc_rows))

        oldest_seq = int(rows[0]["seq"]) if rows else None
        newest_seq = int(rows[-1]["seq"]) if rows else None
        has_older = False
        if oldest_seq is not None:
            older_cnt = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM studio_turns {base_where} AND seq < ?",
                    [*params, oldest_seq],
                ).fetchone()[0]
            )
            has_older = older_cnt > 0

        return {
            "creation_id": creation_id,
            "session_id": sess["id"] if sess else None,
            "active_thread_id": sess["active_thread_id"] if sess else None,
            "thread_generation": int(sess["thread_generation"]) if sess else 0,
            "delegation_status": creation_row["delegation_status"],
            "has_handoff": len(threads) > 1,
            "threads": threads,
            "turns": [_serialize_turn(r, after_seq=after_seq) for r in rows],
            "total": total,
            "limit": limit,
            "offset": offset,
            "page_mode": eff_mode,
            "has_older": has_older,
            "oldest_seq": oldest_seq,
            "newest_seq": newest_seq,
        }
    finally:
        conn.close()


def _execute_turn_sync(
    settings: Settings,
    creation_id: str,
    persona_id: str,
    session_id: str,
    turn_id: str,
    mode: str,
    prompt_text: str,
    acceptance_criteria: list[str],
    notify_when_finished: bool,
    cancel_event: threading.Event,
    runner: Callable[..., dict[str, Any]],
    *,
    codex_model: str = "",
    codex_reasoning_effort: str = "",
) -> dict[str, Any]:
    lock_owner = f"codex:{turn_id}"
    ws_dir = studio_creations.creation_workspace_dir(persona_id, creation_id)
    base_sha: str | None = None
    temp_dir_obj: tempfile.TemporaryDirectory | None = None
    work_dir = ws_dir

    def _emit(ev_type: str, data: dict[str, Any]) -> None:
        c = connect(settings.db_path)
        try:
            with tx(c):
                _append_turn_event(c, turn_id, ev_type, data)
        finally:
            c.close()

    try:
        if mode == "edit":
            studio_creations.acquire_write_lock(settings, creation_id, lock_owner, persona_id=persona_id, ttl_seconds=1800)
            base_sha, _, _, files = studio_creations.compute_directory_digest(ws_dir)
            temp_dir_obj = tempfile.TemporaryDirectory(prefix=f"studio-stage-{creation_id[:12]}-")
            work_dir = Path(temp_dir_obj.name)
            for rel, src_path, _ in files:
                dst = work_dir / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_path, dst)
        else:
            # R1: Discuss mode runs in an isolated READ-ONLY copy, never directly in live ws_dir
            base_sha, _, _, files = studio_creations.compute_directory_digest(ws_dir)
            temp_dir_obj = tempfile.TemporaryDirectory(prefix=f"studio-ro-{creation_id[:12]}-")
            work_dir = Path(temp_dir_obj.name)
            for rel, src_path, _ in files:
                dst = work_dir / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_path, dst)
            for cur_root, dirnames, filenames in os.walk(work_dir, topdown=False):
                for fn in filenames:
                    try:
                        os.chmod(Path(cur_root) / fn, 0o444)
                    except OSError:
                        pass
                try:
                    os.chmod(cur_root, 0o555)
                except OSError:
                    pass

        cancelled_before_start = False
        conn = connect(settings.db_path)
        try:
            with tx(conn):
                now_s = utcnow_iso()
                enabled_now, _dis_reason = studio_controls.is_persona_studio_enabled(settings, persona_id, conn=conn)
                if not enabled_now or cancel_event.is_set():
                    cur_c = conn.execute(
                        "UPDATE studio_turns SET status='interrupted', error_code='cancelled_before_start', "
                        "error_message='人格自主创作已暂停，排队任务在启动前取消', updated_at=?, finished_at=? "
                        "WHERE id=? AND status='queued'",
                        (now_s, now_s, turn_id),
                    )
                    if cur_c.rowcount == 1:
                        conn.execute("UPDATE studio_sessions SET status='ready', updated_at=? WHERE id=?", (now_s, session_id))
                        conn.execute(
                            "UPDATE studio_creations SET delegation_status='idle', "
                            "write_lock_owner = CASE WHEN write_lock_owner=? THEN NULL ELSE write_lock_owner END, "
                            "write_lock_expires_at = CASE WHEN write_lock_owner=? THEN NULL ELSE write_lock_expires_at END, "
                            "updated_at=? WHERE id=? AND delegation_status!='needs_verification'",
                            (lock_owner, lock_owner, now_s, creation_id),
                        )
                        _append_turn_event(conn, turn_id, "cancelled_before_start", {})
                    cancelled_before_start = True
                else:
                    sess = conn.execute("SELECT * FROM studio_sessions WHERE id=?", (session_id,)).fetchone()
                    cur_tid = sess["active_thread_id"]
                    cur_gen = int(sess["thread_generation"])
                    if cur_gen == 0:
                        cur_gen = 1
                    cur_u = conn.execute(
                        "UPDATE studio_turns SET status='running', base_sha256=?, codex_thread_id=?, updated_at=? "
                        "WHERE id=? AND status='queued'",
                        (base_sha, cur_tid, now_s, turn_id),
                    )
                    if cur_u.rowcount != 1:
                        cancelled_before_start = True
                    else:
                        conn.execute("UPDATE studio_sessions SET status='running', updated_at=? WHERE id=?", (now_s, session_id))
                        conn.execute("UPDATE studio_creations SET delegation_status='running', updated_at=? WHERE id=? AND delegation_status!='needs_verification'", (now_s, creation_id))
                        _append_turn_event(conn, turn_id, "started", {"mode": mode, "generation": cur_gen})
        finally:
            conn.close()
        if cancelled_before_start:
            if mode == "edit":
                try:
                    studio_creations.release_write_lock(settings, creation_id, lock_owner, persona_id=persona_id)
                except Exception:
                    pass
            return get_codex_status(settings, creation_id, persona_id=persona_id)

        full_prompt = prompt_text
        if acceptance_criteria:
            full_prompt += "\n\n验收条件：\n" + "\n".join(f"- {c}" for c in acceptance_criteria)

        ns = session_namespace(settings, persona_id, creation_id, cur_gen)
        handoff_summary = ""
        try:
            outcome = runner(
                settings=settings,
                creation_id=creation_id,
                persona_id=persona_id,
                mode=mode,
                prompt_text=full_prompt,
                work_dir=work_dir,
                thread_id=cur_tid,
                namespace=ns,
                handoff_summary="",
                cancel_event=cancel_event,
                emit=_emit,
                codex_model=codex_model,
                codex_reasoning_effort=codex_reasoning_effort,
            )
        except ThreadLostError as lost_exc:
            reason = str(lost_exc) or "underlying_thread_lost"
            conn = connect(settings.db_path)
            try:
                with tx(conn):
                    now = utcnow_iso()
                    if cur_tid:
                        conn.execute(
                            "UPDATE studio_session_threads SET status='lost', handoff_reason=?, closed_at=? "
                            "WHERE session_id=? AND status='active'",
                            (reason[:300], now, session_id),
                        )
                    handoff_summary = _build_handoff_summary(settings, conn, creation_id, persona_id)
                    cur_gen += 1
                    _append_turn_event(
                        conn,
                        turn_id,
                        "thread_handoff",
                        {"reason": reason[:300], "new_generation": cur_gen, "preserved_history": True},
                    )
            finally:
                conn.close()
            ns = session_namespace(settings, persona_id, creation_id, cur_gen)
            outcome = runner(
                settings=settings,
                creation_id=creation_id,
                persona_id=persona_id,
                mode=mode,
                prompt_text=full_prompt,
                work_dir=work_dir,
                thread_id=None,
                namespace=ns,
                handoff_summary=handoff_summary,
                cancel_event=cancel_event,
                emit=_emit,
                codex_model=codex_model,
                codex_reasoning_effort=codex_reasoning_effort,
            )

        reply = str(outcome.get("reply") or "")
        actual_model = str(outcome.get("actual_model") or "").strip() or None
        actual_effort = str(outcome.get("actual_reasoning_effort") or "").strip() or None
        raw_tid = outcome.get("thread_id") or cur_tid
        if not raw_tid and not (bool(outcome.get("interrupted")) or cancel_event.is_set()):
            raise RuntimeError("执行器未返回真实底层线程编号（thread_id）")
        final_tid = str(raw_tid or "")
        interrupted = bool(outcome.get("interrupted")) or cancel_event.is_set()

        # R5: Only persist thread mapping & session active_thread_id when a real non-empty thread_id exists
        if final_tid:
            conn = connect(settings.db_path)
            try:
                with tx(conn):
                    now = utcnow_iso()
                    existing_thr = conn.execute(
                        "SELECT id, codex_thread_id FROM studio_session_threads WHERE session_id=? AND generation=?",
                        (session_id, cur_gen),
                    ).fetchone()
                    if existing_thr is None:
                        conn.execute(
                            "INSERT INTO studio_session_threads "
                            "(id, session_id, creation_id, generation, codex_thread_id, status, handoff_reason, handoff_summary, created_at) "
                            "VALUES (?, ?, ?, ?, ?, 'active', '', ?, ?)",
                            (new_id("cthr"), session_id, creation_id, cur_gen, final_tid, handoff_summary, now),
                        )
                    elif not existing_thr["codex_thread_id"]:
                        conn.execute(
                            "UPDATE studio_session_threads SET codex_thread_id=?, status='active' WHERE id=?",
                            (final_tid, existing_thr["id"]),
                        )
                    conn.execute(
                        "UPDATE studio_sessions SET active_thread_id=?, thread_generation=?, updated_at=? WHERE id=?",
                        (final_tid, cur_gen, now, session_id),
                    )
            finally:
                conn.close()

        if interrupted:
            if mode == "edit":
                studio_creations.release_write_lock(settings, creation_id, lock_owner, persona_id=persona_id)
            conn = connect(settings.db_path)
            try:
                with tx(conn):
                    now = utcnow_iso()
                    cur_i = conn.execute(
                        "UPDATE studio_turns SET status='interrupted', reply_text=?, codex_thread_id=?, updated_at=?, finished_at=? "
                        "WHERE id=? AND status IN ('queued', 'running')",
                        (reply, final_tid or None, now, now, turn_id),
                    )
                    if cur_i.rowcount == 1:
                        conn.execute("UPDATE studio_sessions SET status='ready', updated_at=? WHERE id=?", (now, session_id))
                        conn.execute("UPDATE studio_creations SET delegation_status='idle', updated_at=? WHERE id=? AND delegation_status!='needs_verification'", (now, creation_id))
                        _append_turn_event(conn, turn_id, "interrupted", {})
                        _emit_studio_event(
                            conn, creation_id=creation_id, persona_id=persona_id, turn_id=turn_id,
                            event_type="codex.interrupted", dedupe_key=f"codex:{turn_id}:interrupted",
                            payload={"notify_when_finished": notify_when_finished, "mode": mode},
                        )
            finally:
                conn.close()
            return get_codex_status(settings, creation_id, persona_id=persona_id)

        result_version_id: str | None = None
        final_status = "completed"
        error_code: str | None = None
        error_message = ""
        if mode == "edit":
            assert base_sha is not None
            merged = studio_creations.merge_staged_changes(
                settings,
                creation_id,
                persona_id=persona_id,
                staged_dir=work_dir,
                base_sha256=base_sha,
                owner_token=lock_owner,
            )
            if merged["status"] == "conflict":
                final_status = "conflict"
                error_code = "workspace_conflict"
                error_message = "作品目录在委托期间被人工修改，已保留双方结果并暂停覆盖"
                _emit("conflict", {"conflict_snapshot_rel_path": merged["conflict_snapshot_rel_path"]})
            else:
                result_version_id = merged["version"]["id"]
                _emit("version_created", {"version_id": result_version_id, "version_no": merged["version"]["version_no"]})

        conn = connect(settings.db_path)
        try:
            with tx(conn):
                now = utcnow_iso()
                cur_c = conn.execute(
                    "UPDATE studio_turns SET status=?, reply_text=?, codex_thread_id=?, result_version_id=?, "
                    "actual_codex_model=?, actual_codex_reasoning_effort=?, "
                    "error_code=?, error_message=?, updated_at=?, finished_at=? "
                    "WHERE id=? AND status IN ('queued', 'running')",
                    (final_status, reply, final_tid, result_version_id, actual_model, actual_effort, error_code, error_message, now, now, turn_id),
                )
                if cur_c.rowcount == 1:
                    studio_controls.record_turn_terminal_outcome_locked(
                        conn, settings, persona_id, outcome_status=final_status,
                    )
                    st_term = studio_controls.build_persona_studio_status(
                        conn, settings, persona_id, include_host_check=False, include_catalog_check=False,
                    )
                    if st_term["daily_remaining"] == 0:
                        try:
                            from . import notifications
                            if hasattr(notifications, "record_studio_quota_exhausted"):
                                notifications.record_studio_quota_exhausted(conn, persona_id, st_term, creation_id=creation_id)
                        except Exception:
                            pass
                    conn.execute("UPDATE studio_sessions SET status='ready', updated_at=? WHERE id=?", (now, session_id))
                    if mode == "discuss":
                        next_status = "needs_verification" if studio_creations.has_unrecovered_journal(settings, creation_id) else "idle"
                        conn.execute("UPDATE studio_creations SET delegation_status=?, updated_at=? WHERE id=? AND delegation_status!='needs_verification'", (next_status, now, creation_id))
                    _append_turn_event(conn, turn_id, final_status, {"result_version_id": result_version_id})
                    _emit_studio_event(
                        conn,
                        creation_id=creation_id,
                        persona_id=persona_id,
                        turn_id=turn_id,
                        version_id=result_version_id,
                        event_type=f"codex.{final_status}",
                        dedupe_key=f"codex:{turn_id}:{final_status}",
                        payload={"notify_when_finished": notify_when_finished, "mode": mode, "result_version_id": result_version_id},
                    )
        finally:
            conn.close()
        return get_codex_status(settings, creation_id, persona_id=persona_id)

    except Exception as exc:
        conn = connect(settings.db_path)
        try:
            with tx(conn):
                now = utcnow_iso()
                cur_f = conn.execute(
                    "UPDATE studio_turns SET status='failed', error_code='codex_failed', error_message=?, "
                    "updated_at=?, finished_at=? WHERE id=? AND status IN ('queued', 'running')",
                    (str(exc)[:400], now, now, turn_id),
                )
                if cur_f.rowcount == 1:
                    guard = studio_controls.record_turn_terminal_outcome_locked(
                        conn, settings, persona_id, outcome_status="failed",
                    )
                    conn.execute("UPDATE studio_sessions SET status='ready', updated_at=? WHERE id=?", (now, session_id))
                    conn.execute(
                        "UPDATE studio_creations SET delegation_status='failed', "
                        "write_lock_owner = CASE WHEN write_lock_owner=? THEN NULL ELSE write_lock_owner END, "
                        "write_lock_expires_at = CASE WHEN write_lock_owner=? THEN NULL ELSE write_lock_expires_at END, "
                        "updated_at=? WHERE id=? AND delegation_status!='needs_verification'",
                        (lock_owner, lock_owner, now, creation_id),
                    )
                    _append_turn_event(conn, turn_id, "failed", {"error": str(exc)[:300], "guard_event": guard.get("guard_event")})
                    _emit_studio_event(
                        conn,
                        creation_id=creation_id,
                        persona_id=persona_id,
                        turn_id=turn_id,
                        event_type="codex.failed",
                        dedupe_key=f"codex:{turn_id}:failed",
                        payload={
                            "notify_when_finished": notify_when_finished,
                            "error": str(exc)[:300],
                            "guard_event": guard.get("guard_event"),
                            "locked_until": guard.get("locked_until"),
                        },
                    )
                    if guard.get("guard_event") in ("first_round_locked", "auto_disabled"):
                        try:
                            from . import notifications
                            if hasattr(notifications, "record_studio_guard_event"):
                                st_now = studio_controls.build_persona_studio_status(
                                    conn, settings, persona_id, include_host_check=False, include_catalog_check=False,
                                )
                                notifications.record_studio_guard_event(
                                    conn, persona_id, guard, st_now, creation_id=creation_id,
                                )
                        except Exception:
                            pass
        finally:
            conn.close()
        return get_codex_status(settings, creation_id, persona_id=persona_id)
    finally:
        if temp_dir_obj is not None:
            try:
                tpath = Path(temp_dir_obj.name)
                if tpath.exists():
                    for cur_root, dirnames, filenames in os.walk(tpath):
                        try:
                            os.chmod(cur_root, 0o700)
                        except OSError:
                            pass
                        for fn in filenames:
                            try:
                                os.chmod(Path(cur_root) / fn, 0o600)
                            except OSError:
                                pass
            except Exception:
                pass
            temp_dir_obj.cleanup()
        with _ACTIVE_LOCK:
            entry = _ACTIVE_RUNS.get(creation_id)
            if entry and entry.get("turn_id") == turn_id:
                _ACTIVE_RUNS.pop(creation_id, None)


def ask_codex(
    settings: Settings,
    creation_id: str,
    *,
    persona_id: str,
    message: str,
    mode: str = "discuss",
    request_id: str | None = None,
    acceptance_criteria: list[str] | None = None,
    notify_when_finished: bool = False,
    background: bool = True,
    runner: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Persist a Codex delegation turn first (idempotent on request_id), then dispatch."""
    if not settings.studio_codex_enabled:
        raise ServiceUnavailable("工作室 Codex 委托功能当前已停用；你仍可自行制作、预览和展示作品。")
    if mode not in VALID_MODES:
        raise InvalidRequest("mode 必须是 discuss（只读讨论）或 edit（隔离修改）")
    clean_msg = (message or "").strip()
    if not clean_msg or len(clean_msg) > 8000:
        raise InvalidRequest("消息内容不能为空且不超过 8000 字")
    req_id = (request_id or "").strip() or new_id("creq")
    criteria = [str(c).strip()[:300] for c in (acceptance_criteria or []) if str(c).strip()][:10]

    effective_runner = runner or CODEX_RUNNER
    if effective_runner is _default_codex_runner:
        avail = check_codex_availability(settings)
        if not avail["ready"]:
            raise ServiceUnavailable(
                "工作室 Codex 执行环境尚未就绪，已阻止错误受理（你仍可自行编辑、预览和展示作品）："
                + "；".join(avail["issues"])
            )

    # P1-1: Probe studio Codex catalog OUTSIDE any SQLite write lock so slow/stalled catalog
    # discovery can NEVER block user pause, emergency interrupt, or other DB writers!
    catalog_snap = get_studio_codex_catalog(settings)

    conn = connect(settings.db_path)
    try:
        with tx(conn):
            creation = studio_creations._require_creation(conn, creation_id, persona_id=persona_id)
            if creation["lifecycle_status"] == "archived":
                raise Conflict("已归档的作品不能发起新的委托，请先恢复为活跃状态")
            if mode == "edit":
                studio_creations._require_no_unrecovered_journal(settings, creation_id)
                if creation["delegation_status"] == "needs_verification":
                    raise Conflict(
                        f"作品 {creation_id} 当前处于待核实保护状态（needs_verification），已禁止发起编辑委托；"
                        "可先只读讨论或在人工核实解除后再编辑",
                        detail={"code_hint": "creation_recovery_blocked", "creation_id": creation_id},
                    )
            sess = conn.execute("SELECT * FROM studio_sessions WHERE creation_id=?", (creation_id,)).fetchone()
            if sess is None:
                raise NotFound("作品会话未初始化")

            existing = conn.execute(
                "SELECT * FROM studio_turns WHERE creation_id=? AND request_id=?",
                (creation_id, req_id),
            ).fetchone()
            if existing is not None:
                ctrl_replay = studio_controls.build_persona_studio_status(conn, settings, persona_id, include_host_check=False, catalog_snapshot=catalog_snap)
                return {
                    "deduplicated": True,
                    "turn": _serialize_turn(existing),
                    "persona_controls": ctrl_replay,
                    "quota_summary": ctrl_replay["quota_summary"],
                }

            # Unified persona master switch, lock, concurrency & daily quota admission inside exclusive tx!
            ctrl_now = studio_controls.build_persona_studio_status(conn, settings, persona_id, include_host_check=False, catalog_snapshot=catalog_snap)
            if not ctrl_now["enabled"]:
                raise Conflict(
                    ctrl_now["block_message"],
                    detail={"code_hint": ctrl_now["block_reason"], "persona_controls": ctrl_now},
                )
            if not ctrl_now["codex_config_valid"]:
                raise Conflict(
                    "当前没有可用的用户指定执行配置，请等待用户设置，无需重试。",
                    detail={
                        "code_hint": "codex_config_required",
                        "codex_config_issue": ctrl_now["codex_config_issue"],
                        "codex_config_message": ctrl_now["codex_config_message"],
                        "persona_controls": ctrl_now,
                    },
                )
            pinned_model = str(ctrl_now["codex_model"])
            pinned_effort = str(ctrl_now["codex_reasoning_effort"])
            if ctrl_now["locked"]:
                raise Conflict(
                    ctrl_now["block_message"],
                    detail={
                        "code_hint": "delegation_locked",
                        "locked_until": ctrl_now["locked_until"],
                        "persona_controls": ctrl_now,
                    },
                )

            # P1-10: Check BOTH queued and running across creations & turns inside the exclusive write tx!
            busy_creation = conn.execute(
                "SELECT id, persona_id FROM studio_creations WHERE delegation_status='running' LIMIT 1"
            ).fetchone()
            if busy_creation is not None:
                raise Conflict(
                    "当前已有进行中的工作室委托任务（并发上限为 1），请等待完成或先中断",
                    detail={"code_hint": "studio_codex_busy", "busy_creation_id": busy_creation["id"], "persona_controls": ctrl_now},
                )
            busy_turn = conn.execute(
                "SELECT creation_id FROM studio_turns WHERE status IN ('queued', 'running') LIMIT 1"
            ).fetchone()
            if busy_turn is not None:
                raise Conflict(
                    "当前已有进行中的工作室委托任务（并发上限为 1），请等待完成或先中断",
                    detail={"code_hint": "studio_codex_busy", "busy_creation_id": busy_turn["creation_id"], "persona_controls": ctrl_now},
                )

            if ctrl_now["daily_used"] >= ctrl_now["daily_limit"]:
                raise Conflict(
                    ctrl_now["block_message"],
                    detail={
                        "code_hint": "studio_codex_quota_exceeded",
                        "used": ctrl_now["daily_used"],
                        "limit": ctrl_now["daily_limit"],
                        "reset_at": ctrl_now["reset_at"],
                        "persona_controls": ctrl_now,
                    },
                )

            turn_id = new_id("cturn")
            now = utcnow_iso()
            next_seq = int(
                conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM studio_turns WHERE session_id=?", (sess["id"],)).fetchone()[0]
            )
            conn.execute(
                "INSERT INTO studio_turns "
                "(id, session_id, creation_id, persona_id, seq, request_id, actor, mode, prompt_text, reply_text, "
                "codex_model, codex_reasoning_effort, status, events_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'persona', ?, ?, '', ?, ?, 'queued', '[]', ?, ?)",
                (turn_id, sess["id"], creation_id, persona_id, next_seq, req_id, mode, clean_msg, pinned_model, pinned_effort, now, now),
            )
            conn.execute(
                "UPDATE studio_creations SET delegation_status='running', updated_at=? WHERE id=? AND delegation_status!='needs_verification'",
                (now, creation_id),
            )
            _append_turn_event(conn, turn_id, "queued", {"mode": mode, "request_id": req_id})
        persisted = conn.execute("SELECT * FROM studio_turns WHERE id=?", (turn_id,)).fetchone()
        turn_dict = _serialize_turn(persisted)
        session_id = sess["id"]
        ctrl_after_accept = studio_controls.build_persona_studio_status(
            conn, settings, persona_id, include_host_check=False, catalog_snapshot=catalog_snap,
        )
        rework_info = studio_controls.compute_creation_rework_streak(conn, creation_id)
    finally:
        conn.close()

    cancel_event = threading.Event()

    def _run():
        _execute_turn_sync(
            settings,
            creation_id,
            persona_id,
            session_id,
            turn_id,
            mode,
            clean_msg,
            criteria,
            notify_when_finished,
            cancel_event,
            effective_runner,
            codex_model=pinned_model,
            codex_reasoning_effort=pinned_effort,
        )

    if background:
        th = threading.Thread(target=_run, name=f"studio-codex-{turn_id[:10]}", daemon=True)
        with _ACTIVE_LOCK:
            _ACTIVE_RUNS[creation_id] = {"turn_id": turn_id, "cancel_event": cancel_event, "thread": th}
        try:
            th.start()
        except Exception as exc:
            with _ACTIVE_LOCK:
                _ACTIVE_RUNS.pop(creation_id, None)
            c_fail = connect(settings.db_path)
            try:
                now_f = utcnow_iso()
                with tx(c_fail):
                    cur_tf = c_fail.execute(
                        "UPDATE studio_turns SET status='failed', error_code='thread_start_failed', error_message=?, updated_at=?, finished_at=? "
                        "WHERE id=? AND status IN ('queued', 'running')",
                        (f"后台线程启动失败：{exc}", now_f, now_f, turn_id),
                    )
                    if cur_tf.rowcount == 1:
                        guard = studio_controls.record_turn_terminal_outcome_locked(
                            c_fail, settings, persona_id, outcome_status="failed",
                        )
                        c_fail.execute(
                            "UPDATE studio_creations SET delegation_status='idle', updated_at=? WHERE id=? AND delegation_status!='needs_verification'",
                            (now_f, creation_id),
                        )
                        if guard.get("guard_event") in ("first_round_locked", "auto_disabled"):
                            try:
                                from . import notifications
                                if hasattr(notifications, "record_studio_guard_event"):
                                    st_f = studio_controls.build_persona_studio_status(
                                        c_fail, settings, persona_id, include_host_check=False, include_catalog_check=False,
                                    )
                                    notifications.record_studio_guard_event(
                                        c_fail, persona_id, guard, st_f, creation_id=creation_id,
                                    )
                            except Exception:
                                pass
            finally:
                c_fail.close()
            raise ServiceUnavailable(f"无法启动工作室委托后台线程：{exc}") from exc
        out_bg: dict[str, Any] = {
            "deduplicated": False,
            "turn": turn_dict,
            "persona_controls": ctrl_after_accept,
            "quota_summary": ctrl_after_accept["quota_summary"],
            "acceptance_notice": f"已受理，名额已预留。{ctrl_after_accept['quota_summary']}",
        }
        if rework_info["rework_warning"]:
            out_bg["rework_warning"] = rework_info["rework_warning"]
        return out_bg

    with _ACTIVE_LOCK:
        _ACTIVE_RUNS[creation_id] = {"turn_id": turn_id, "cancel_event": cancel_event, "thread": None}
    _run()
    conn = connect(settings.db_path)
    try:
        final_row = conn.execute("SELECT * FROM studio_turns WHERE id=?", (turn_id,)).fetchone()
        ctrl_final = studio_controls.build_persona_studio_status(conn, settings, persona_id, include_host_check=False, catalog_snapshot=catalog_snap)
        out_sync: dict[str, Any] = {
            "deduplicated": False,
            "turn": _serialize_turn(final_row),
            "persona_controls": ctrl_final,
            "quota_summary": ctrl_final["quota_summary"],
        }
        if rework_info["rework_warning"]:
            out_sync["rework_warning"] = rework_info["rework_warning"]
        return out_sync
    finally:
        conn.close()


def interrupt_codex(
    settings: Settings,
    creation_id: str,
    *,
    persona_id: str | None = None,
    actor: str = "persona",
    turn_id: str | None = None,
) -> dict[str, Any]:
    """Interrupt only the currently active execution for this creation (optionally bound to turn_id)."""
    conn = connect(settings.db_path)
    try:
        creation = studio_creations._require_creation(conn, creation_id, persona_id=persona_id)
        owner = creation["persona_id"]
    finally:
        conn.close()

    req_tid = str(turn_id or "").strip() or None
    with _ACTIVE_LOCK:
        entry = _ACTIVE_RUNS.get(creation_id)
        if entry:
            if req_tid and entry["turn_id"] != req_tid:
                return {
                    "interrupted": False,
                    "reason": "turn_mismatch",
                    "turn_id": entry["turn_id"],
                    "requested_turn_id": req_tid,
                    "actor": actor,
                }
            entry["cancel_event"].set()
            return {"interrupted": True, "turn_id": entry["turn_id"], "actor": actor}

    conn = connect(settings.db_path)
    try:
        running = conn.execute(
            "SELECT id, session_id FROM studio_turns WHERE creation_id=? AND status IN ('queued','running') "
            "ORDER BY seq DESC LIMIT 1",
            (creation_id,),
        ).fetchone()
        if running is None:
            return {"interrupted": False, "reason": "not_running", "turn_id": None, "requested_turn_id": req_tid, "actor": actor}
        if req_tid and str(running["id"]) != req_tid:
            return {
                "interrupted": False,
                "reason": "turn_mismatch",
                "turn_id": str(running["id"]),
                "requested_turn_id": req_tid,
                "actor": actor,
            }
        now = utcnow_iso()
        with tx(conn):
            conn.execute(
                "UPDATE studio_turns SET status='interrupted', updated_at=?, finished_at=? WHERE id=?",
                (now, now, running["id"]),
            )
            conn.execute("UPDATE studio_sessions SET status='ready', updated_at=? WHERE id=?", (now, running["session_id"]))
            conn.execute(
                "UPDATE studio_creations SET delegation_status='idle', write_lock_owner=NULL, "
                "write_lock_expires_at=NULL, updated_at=? WHERE id=?",
                (now, creation_id),
            )
            _append_turn_event(conn, running["id"], "interrupted", {"actor": actor})
            _emit_studio_event(
                conn, creation_id=creation_id, persona_id=owner, turn_id=running["id"],
                event_type="codex.interrupted", dedupe_key=f"codex:{running['id']}:interrupted",
                payload={"actor": actor},
            )
        return {"interrupted": True, "turn_id": running["id"], "actor": actor}
    finally:
        conn.close()

