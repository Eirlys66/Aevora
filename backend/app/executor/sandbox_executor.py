"""Adapter for the audited ``sandbox/run.py`` launcher.

The adapter accepts only an approved argv and never invokes a shell. The Worker
keeps results pending verification and records the runner's isolation attestations.
"""

from __future__ import annotations

import glob
import json
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from ..config import Settings, get_settings
from ..services import jobs as jobs_svc
from ..security import PathSecurityError, resolve_within
from .base import ExecutionEvent, ExecutionRequest, Executor, ExecutorUnavailable


@dataclass
class _Run:
    proc: subprocess.Popen[str]
    token: str
    identity: dict[str, Any] | None
    stderr_done: threading.Event
    identity_ready: threading.Event
    lock: threading.Lock


class SandboxExecutor(Executor):
    name = "sandbox"
    REQUIRED_RESOURCES = "memory,pids"

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self.runner = self.settings.root / "sandbox" / "run.py"
        self._runs: dict[str, _Run] = {}
        self._lock = threading.Lock()

    def inspect(self) -> dict[str, Any]:
        ready = self.runner.is_file() and os.access(self.runner, os.R_OK)
        return {"name": self.name, "ready": ready, "executes_code": True,
                "enabled": self.settings.sandbox_executor_enabled,
                "runner": str(self.runner),
                "reason": "沙盒开关关闭" if not self.settings.sandbox_executor_enabled else
                          ("沙盒启动器可读" if ready else "沙盒启动器不存在或不可读")}

    def start(self, request: ExecutionRequest) -> str:
        if not self.settings.sandbox_executor_enabled:
            raise ExecutorUnavailable("SandboxExecutor 功能开关未启用")
        if "run_project_command" not in request.capabilities or not request.argv:
            raise ExecutorUnavailable("执行请求缺少已确认的 run_project_command / command_argv")
        if not request.argv or any(not isinstance(a, str) or not a or "\x00" in a for a in request.argv):
            raise ExecutorUnavailable("command_argv 格式非法")
        try:
            work = resolve_within(self.settings.projects_dir, request.project_root)
        except PathSecurityError as exc:
            raise ExecutorUnavailable("项目工作目录越出 Aevora projects 根目录") from exc
        if not work.is_dir() or not self.runner.is_file():
            raise ExecutorUnavailable("项目目录或沙盒启动器不可用")

        token = secrets.token_hex(24)
        jobs_svc.persist_recovery_point(
            self.settings, request.job_id, request.worker_id,
            {**request.recovery_point, "stage": "launching", "token": token,
             "project_root": str(work), "worker_id": request.worker_id, "rerun": False}, lease_token=request.lease_token,
        )
        cmd = [
            sys.executable, str(self.runner), "--work", str(work), "--mode", "both",
            "--policy", "strict", "--caps", "admin", "--require-resources",
            self.REQUIRED_RESOURCES, "--timeout", str(self.settings.sandbox_timeout_seconds),
            "--memory", self.settings.sandbox_memory, "--pids", str(self.settings.sandbox_pids),
            "--token", token, "--disk-gate-gib", str(self.settings.sandbox_disk_gate_gib),
            "--disk-limit-mib", str(self.settings.sandbox_disk_limit_mib),
            "--disk-sample-interval", str(self.settings.sandbox_disk_sample_interval),
            "--json", "--", *request.argv,
        ]
        # systemd-run --user needs the caller's user-bus/runtime socket. Pass
        # only the small set of session variables it uses; never inherit the
        # host environment wholesale (which may contain credentials/proxies).
        session_env = {
            key: value for key, value in os.environ.items()
            if key in {
                "HOME", "USER", "LOGNAME", "SHELL", "PATH", "LANG", "LC_ALL",
                "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR", "XDG_DATA_DIRS",
                "XDG_SESSION_CLASS", "XDG_SESSION_ID", "XDG_SESSION_TYPE",
            }
        }
        runtime = Path(f"/run/user/{os.getuid()}")
        if (runtime / "bus").is_socket():
            session_env.setdefault("XDG_RUNTIME_DIR", str(runtime))
            session_env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={runtime}/bus")
        session_env.setdefault("PATH", "/usr/bin:/bin")
        session_env.setdefault("LANG", "C.UTF-8")
        session_env["TZ"] = "UTC"
        proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=work, env=session_env,
            start_new_session=True, close_fds=True, text=True, errors="replace",
        )
        try:
            return self._track_process(request, proc, token, work)
        except Exception as exc:
            with self._lock:
                run = self._runs.get(request.job_id)
            identity = {}
            if run is not None:
                with run.lock:
                    identity = dict(run.identity or {})
                self.cancel(request.job_id)
            error = ExecutorUnavailable("沙盒启动结果不确定，已请求停止；副作用待核实")
            error.recovery_point = {**request.recovery_point, "token": token,
                                    "project_root": str(work), "rerun": False,
                                    **({"identity": identity} if identity else {})}
            raise error from exc

    def _track_process(self, request: ExecutionRequest, proc, token: str, work: Path) -> str:
        run = _Run(proc, token, None, threading.Event(), threading.Event(), threading.Lock())
        with self._lock:
            self._runs[request.job_id] = run
        threading.Thread(target=self._read_stderr, args=(run,),
                         name=f"sandbox-stderr-{request.job_id}", daemon=True).start()
        deadline = time.monotonic() + 15
        while not run.identity_ready.wait(timeout=0.1) and time.monotonic() < deadline:
            if proc.poll() is not None:
                break
        if proc.poll() is not None:
            run.stderr_done.wait(timeout=2)
        with run.lock:
            identity = dict(run.identity or {})
        if not identity:
            if proc.poll() is None:
                self.cancel(request.job_id)
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
            run.stderr_done.wait(timeout=1)
            stdout_diagnostic = proc.stdout.read()[-4096:] if proc.stdout else ""
            try:
                parsed_diagnostic = json.loads(stdout_diagnostic)
                diagnostic = {
                    "error": str(parsed_diagnostic.get("error") or "")[:512],
                    "exit_code": parsed_diagnostic.get("exit_code"),
                    "isolation": (parsed_diagnostic.get("isolation") or {}).get("status"),
                    "resources_satisfied": (parsed_diagnostic.get("resources") or {}).get("satisfied"),
                }
            except (ValueError, TypeError, AttributeError):
                diagnostic = {"runner_exit_code": proc.returncode}
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()
            raise RuntimeError(
                "沙盒拒绝启动或未回报进程身份；载荷未获准执行。"
                + json.dumps(diagnostic, ensure_ascii=False)
            )
        recovery = {**request.recovery_point, "stage": "running", "token": token,
                    "identity": identity,
                    "project_root": str(work),
                    "worker_id": request.worker_id, "rerun": False}
        try:
            jobs_svc.record_process_started(
                self.settings, request.job_id, request.worker_id,
                lease_token=request.lease_token,
                payload={"identity": identity, "executor": self.name}, recovery_point=recovery,
            )
        except Exception:
            self.cancel(request.job_id)
            raise
        return request.job_id

    @staticmethod
    def _read_stderr(run: _Run) -> None:
        try:
            assert run.proc.stderr is not None
            for line in run.proc.stderr:
                if line.startswith("AEVORA_SBX_PID "):
                    try:
                        ident = json.loads(line[len("AEVORA_SBX_PID "):])
                        if ident.get("token") == run.token:
                            with run.lock:
                                run.identity = ident
                                run.identity_ready.set()
                    except (ValueError, TypeError):
                        pass
        finally:
            run.identity_ready.set()
            run.stderr_done.set()

    def stream_events(self, handle: str) -> Iterator[ExecutionEvent]:
        run = self._get(handle)
        assert run.proc.stdout is not None
        raw = run.proc.stdout.read()
        rc = run.proc.wait()
        run.stderr_done.wait(timeout=3)
        try:
            result = json.loads(raw)
        except (ValueError, TypeError) as exc:
            raise ExecutorUnavailable(f"沙盒未返回有效 JSON (rc={rc})") from exc
        isolation = result.get("isolation") or {}
        resources = result.get("resources") or {}
        output = result.get("stdout") or ""
        error_output = result.get("stderr") or ""
        yield ExecutionEvent("output", {"stream": "stdout", "text": output[-4096:],
                                         "truncated": bool(result.get("stdout_truncated")) or len(output) > 4096})
        if error_output:
            yield ExecutionEvent("output", {"stream": "stderr", "text": error_output[-4096:],
                                             "truncated": bool(result.get("stderr_truncated")) or len(error_output) > 4096})
        yield ExecutionEvent("result", {
            "exit_code": result.get("exit_code"), "timed_out": result.get("timed_out"),
            "cancelled": result.get("cancelled"), "error": result.get("error"),
            "kill_signal": result.get("kill_signal"), "identity": result.get("identity"),
            "isolation": isolation, "resources": resources, "disk": result.get("disk"),
            "disk_exceeded": result.get("disk_exceeded"), "pidns_cleared": result.get("pidns_cleared"),
            "returncode": rc,
            "accepted": isolation.get("status") == "full" and resources.get("satisfied") is True,
        })

    def steer(self, handle: str, message: str) -> None:
        raise ExecutorUnavailable("运行中的命令不支持追加指示；请取消后提交新提案")

    def cancel(self, handle: str) -> None:
        run = self._get(handle)
        if run.proc.poll() is None:
            try:
                os.killpg(run.proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

    def recover(self, job_id: str, recovery_point: dict[str, Any]) -> dict[str, Any]:
        # Read-only recovery: inspect token and bounded filesystem differences,
        # but never signal a persisted PID and never replay the command.
        token = recovery_point.get("token")
        matches: list[dict[str, Any]] = []
        if isinstance(token, str) and token:
            for proc_dir in glob.glob("/proc/[0-9]*"):
                try:
                    pid = int(proc_dir.rsplit("/", 1)[1])
                    cmdline = Path(proc_dir, "cmdline").read_bytes()
                    if token.encode() not in cmdline:
                        continue
                    stat_text = Path(proc_dir, "stat").read_text()
                    rest = stat_text[stat_text.rfind(")") + 2:].split()
                    matches.append({"pid": pid, "start_ticks": int(rest[19])})
                    if len(matches) >= 100:
                        break
                except (OSError, ValueError, IndexError):
                    continue

        before_rows = recovery_point.get("manifest") or []
        before: dict[str, str] = {}
        for line in before_rows:
            try:
                rel, fingerprint = json.loads(line)
                if isinstance(rel, str) and isinstance(fingerprint, str):
                    before[rel] = fingerprint
            except (TypeError, ValueError):
                continue
        changed: list[str] = []
        root_raw = recovery_point.get("project_root")
        if isinstance(root_raw, str):
            root = Path(root_raw)
            try:
                current: dict[str, str] = {}
                count = 0
                for current_dir, dirs, files in os.walk(root, followlinks=False):
                    dirs[:] = [name for name in dirs if not (Path(current_dir) / name).is_symlink()]
                    for name in files:
                        path = Path(current_dir) / name
                        try:
                            st = path.lstat()
                        except OSError:
                            continue
                        if path.is_symlink() or not path.is_file():
                            continue
                        rel = path.relative_to(root).as_posix()
                        current[rel] = f"{st.st_dev}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}"
                        count += 1
                        if count > 5000:
                            raise RuntimeError("项目文件超过 5000 个，恢复差异不完整")
                changed = sorted(name for name, fp in current.items() if before.get(name) != fp)
                removed = sorted(name for name in before if name not in current)
            except (OSError, RuntimeError) as exc:
                changed = [f"扫描不完整：{exc}"]
                removed = []
        else:
            removed = []

        return {
            "job_id": job_id, "action": "manual_verification_required", "rerun": False,
            "identity": recovery_point.get("identity"), "token_process_matches": matches,
            "changed_paths": changed[:500], "removed_paths": removed[:500],
            "reason": "只读现场报告；不会向记录的 PID 发信号，需人工核对后结案",
        }

    def _get(self, handle: str) -> _Run:
        with self._lock:
            run = self._runs.get(handle)
        if run is None:
            raise ExecutorUnavailable(f"当前 Worker 中不存在沙盒句柄：{handle}")
        return run
