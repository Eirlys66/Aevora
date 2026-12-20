"""人格工作室 Codex CLI 子进程执行器、JSONL 事件解析、rollout 核验与进程组回收。

从 ``studio_codex.py`` 拆分出的独立执行层模块；不直接访问数据库或会话锁。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import selectors
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable

from ..config import Settings
from ..errors import ServiceUnavailable


def _check_codex_availability(settings: Settings) -> dict[str, Any]:
    mod = sys.modules.get(f"{__package__}.studio_codex")
    if mod is not None and hasattr(mod, "check_codex_availability"):
        return mod.check_codex_availability(settings)
    from .studio_codex_catalog import check_codex_availability
    return check_codex_availability(settings)


class ThreadLostError(RuntimeError):
    """Raised by the runner when the underlying Codex thread can no longer be resumed."""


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


def _read_rollout_actual_model_effort(
    codex_home: str | None,
    thread_id: str | None,
) -> tuple[str | None, str | None]:
    """Read actual model & reasoning effort from Codex CLI rollout turn_context (read-only).

    codex-cli exec --json does not include model/effort on stdout JSONL top-level events,
    but persists the resolved turn_context inside $CODEX_HOME/sessions/**/rollout-*-<thread_id>.jsonl.
    Returns the last turn_context values so resumed threads reflect the latest turn.
    """
    home_raw = (codex_home or "").strip()
    tid = (thread_id or "").strip()
    if not home_raw or not tid or "/" in tid or "\\" in tid or ".." in tid:
        return None, None
    sessions_dir = Path(home_raw) / "sessions"
    if not sessions_dir.is_dir():
        return None, None
    try:
        candidates = sorted(
            sessions_dir.rglob(f"*{tid}.jsonl"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return None, None
    for path in candidates[:3]:
        actual_model: str | None = None
        actual_effort: str | None = None
        try:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if "turn_context" not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(obj, dict) or obj.get("type") != "turn_context":
                        continue
                    payload = obj.get("payload")
                    if not isinstance(payload, dict):
                        continue
                    m = payload.get("model")
                    if isinstance(m, str) and m.strip():
                        actual_model = m.strip()
                    e = (
                        payload.get("effort")
                        or payload.get("reasoning_effort")
                        or payload.get("model_reasoning_effort")
                    )
                    if isinstance(e, str) and e.strip():
                        actual_effort = e.strip()
        except OSError:
            continue
        if actual_model or actual_effort:
            return actual_model, actual_effort
    return None, None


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

    avail = _check_codex_availability(settings)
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

        actual_model = discovered_actual_model[0] if discovered_actual_model else None
        actual_effort = discovered_actual_effort[0] if discovered_actual_effort else None
        if not actual_model or not actual_effort:
            r_model, r_effort = _read_rollout_actual_model_effort(codex_home, final_tid)
            if not actual_model and r_model:
                actual_model = r_model
            if not actual_effort and r_effort:
                actual_effort = r_effort

        return {
            "reply": reply_text,
            "thread_id": final_tid,
            "interrupted": False,
            "actual_model": actual_model,
            "actual_reasoning_effort": actual_effort,
        }
    finally:
        if proc.poll() is None:
            _kill_codex_process_group(proc.pid)
        else:
            _kill_codex_process_group(proc.pid)
