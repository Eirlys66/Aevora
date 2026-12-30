"""Worker 心跳：把「配置已开启」和「进程确实在跑」分成两件事。

只用 data 目录下的一个文件，不动 schema。理由：
* 一张心跳表要迁移、还要跟判定/综合的写入抢同一把库锁，为一句状态展示不值；
* 页面要回答的问题只有「最近一次心跳是什么时候」，一个文件就够；
* 文件读不到（没启动过、被清理）就是「没看到进程」，不是错误——不能把它
  当成 500，也不能把它当成「正在运行」。

写用「临时文件 + os.replace」，读到的要么是完整的上一份，要么是完整的新一份。
心跳过期（默认 90 秒，等于 6 个心跳周期）即视为进程已不在，不再宣称它在跑。
"""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from app.clock import utcnow_iso
from app.config import Settings

log = logging.getLogger("aevora.worker.heartbeat")

FILENAME = "worker-heartbeat.json"
DEFAULT_INTERVAL_SECONDS = 15.0
DEFAULT_STALE_AFTER_SECONDS = 90


def path(settings: Settings) -> Path:
    """心跳文件位置：与库同目录，跟着实例走。"""
    return settings.db_path.parent / FILENAME


def beat(settings: Settings, *, loops: Mapping[str, bool], running: bool = True) -> None:
    """写一次心跳。失败只记日志：心跳不能把 worker 拖死。"""
    target = path(settings)
    payload = {
        "version": 1,
        "at": utcnow_iso(),
        "pid": os.getpid(),
        "running": bool(running),
        "loops": {str(key): bool(value) for key, value in loops.items()},
    }
    temp = target.with_name(f".{FILENAME}.{os.getpid()}.tmp")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, target)
    except OSError as exc:
        log.warning("worker 心跳写入失败（不影响循环继续跑）：%s", exc)
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass


def _age_seconds(at: Any, stamp: str) -> float | None:
    try:
        left = datetime.fromisoformat(str(at).replace("Z", "+00:00"))
        right = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if left.tzinfo is None:
        left = left.replace(tzinfo=timezone.utc)
    if right.tzinfo is None:
        right = right.replace(tzinfo=timezone.utc)
    return round((right - left).total_seconds(), 1)


def read(
    settings: Settings,
    *,
    now: str | None = None,
    stale_after: float = DEFAULT_STALE_AFTER_SECONDS,
) -> dict[str, Any]:
    """读心跳并给出结论。**只有**在文件在、未过期、且写着 running 时才算在跑。"""
    stamp = now or utcnow_iso()
    target = path(settings)
    base: dict[str, Any] = {
        "seen": False, "running": False, "at": None, "pid": None, "loops": {},
        "age_seconds": None, "stale_after_seconds": stale_after,
        "reason": None, "path": str(target),
    }
    try:
        raw = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        base["reason"] = "没有找到 worker 心跳文件：这个实例的后台进程可能从未启动"
        return base
    except OSError as exc:
        base["reason"] = f"worker 心跳文件读不出来：{exc}"
        return base
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        base["reason"] = "worker 心跳文件内容不完整，按「没看到」处理"
        return base
    if not isinstance(payload, dict):
        base["reason"] = "worker 心跳文件格式不认识，按「没看到」处理"
        return base

    age = _age_seconds(payload.get("at"), stamp)
    loops = payload.get("loops")
    base.update(
        seen=True,
        at=payload.get("at"),
        pid=payload.get("pid"),
        loops={str(key): bool(value) for key, value in loops.items()} if isinstance(loops, dict) else {},
        age_seconds=age,
    )
    if not payload.get("running", True):
        base["reason"] = "后台进程最后一次心跳是自己报的「已停止」"
        return base
    if age is None:
        base["reason"] = "worker 心跳里的时间读不出来，按「没看到」处理"
        return base
    if age > stale_after:
        base["reason"] = f"最后一次心跳在 {int(age)} 秒前，已超过 {int(stale_after)} 秒，按「已停止」处理"
        return base
    if age < -30:
        # 机器时间被改过或文件来自未来：不拿它当证据。
        base["reason"] = "worker 心跳时间在未来，按「没看到」处理"
        return base
    base["running"] = True
    return base


class Heartbeat(threading.Thread):
    """周期写心跳的守护线程。与判定/综合循环平级，互不依赖。"""

    def __init__(
        self,
        settings: Settings,
        *,
        loops: Mapping[str, bool],
        interval: float = DEFAULT_INTERVAL_SECONDS,
    ) -> None:
        super().__init__(name="worker-heartbeat", daemon=True)
        self.settings = settings
        self.loops = {str(key): bool(value) for key, value in loops.items()}
        self.interval = max(float(interval), 1.0)
        self._halt = threading.Event()

    def start(self) -> None:  # noqa: D401 — 覆盖 Thread.start 只为一件事
        # 同步写第一条再起线程：页面不必等一个心跳周期，而且"刚起来"与
        # "起来了但写不出文件"也能分开看。
        self._write()
        super().start()

    def run(self) -> None:
        self._write()
        while not self._halt.wait(self.interval):
            self._write()

    def _write(self) -> None:
        from . import daily_background_settings

        loops = dict(self.loops)
        if self.settings.db_path.exists():
            try:
                if "reading_organize" in loops:
                    from . import reading_organize_worker
                    loops["reading_organize"] = reading_organize_worker.get_worker_enabled(self.settings)
                if "user_profile" in loops:
                    from . import daily_user_profile_store
                    from ..db import connect
                    profile_conn = connect(self.settings.db_path)
                    try:
                        loops["user_profile"] = bool(daily_user_profile_store.read(profile_conn)[0]["enabled"])
                    finally:
                        profile_conn.close()
                activity = daily_background_settings.get(self.settings, include_scheduler=True)
                if "nightly_consolidation" in loops:
                    loops["nightly_consolidation"] = activity["nightly_consolidation_enabled"]
                if "cognition_review" in loops:
                    loops["cognition_review"] = activity["cognition_review_enabled"]
                if "autonomous_wake" in loops:
                    loops["autonomous_wake"] = activity["wake_active"]
            except Exception:
                # A failed settings read must not advertise an active scheduler.
                for key in ("nightly_consolidation", "cognition_review", "autonomous_wake", "user_profile", "reading_organize"):
                    if key in loops:
                        loops[key] = False
                log.warning("后台活动设置暂不可读，心跳不报告对应循环已启用")
        beat(self.settings, loops=loops)

    def stop(self) -> None:
        self._halt.set()
        if self.is_alive():
            self.join(timeout=5.0)
        # 干净退出时主动写一条「已停止」，页面不必等 90 秒超时。
        beat(self.settings, loops=self.loops, running=False)
