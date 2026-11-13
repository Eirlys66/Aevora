"""空闲整理调度：给「空闲模式」的窗口找一个确实可以整理的时刻。

为什么单独一个模块：现有模式的触发是**同步拦截式**（发送前算一遍，触发就
409），而空闲模式必须由后端计时——网页关了也要生效。它既不属于聊天请求，
也不属于作业执行器，塞进任何一边都会让那一边多背一个"定时"职责。

三条边界：

* **只挑候选，不做判定**。真正的资格核验在 ``run_distillation`` 的领取事务里
  重做一遍：到期与真正开始之间隔着一次网络往返，期间可能刚进来一条新消息。
* **一轮只从每个会话做一次**。成功后锚点被重置成一个新的空闲周期，下次扫描
  看到的是"还不够久"，所以不会把积压连着榨干；失败则置暂停位，等用户决定。
* **自动失败不重试**。扫描器看到 ``distill_auto_paused=1`` 直接跳过，不会
  每次路过都再调一次模型。
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta
from typing import Any

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect
from ..errors import AevoraError
from . import daily_distillation

log = logging.getLogger(__name__)

# 粗筛：锚点至少过了最短可配置空闲时长，才值得进 Python 精确判定。
# 用最小分钟数（10）做 SQL 门槛，具体够不够由 idle_eligibility 按窗口参数算。
_SQL_CANDIDATES = """
SELECT c.* FROM daily_conversations c
WHERE c.distill_mode = 'idle'
  AND c.archived_at IS NULL
  AND c.distill_auto_paused = 0
  AND c.distill_idle_anchor_at IS NOT NULL
  AND c.distill_idle_anchor_at <= ?
  AND (c.distill_status IS NULL OR c.distill_status <> 'running' OR c.distill_expires_at <= ?)
  AND NOT EXISTS (
      SELECT 1 FROM daily_turns t WHERE t.conversation_id = c.id AND t.status = 'pending'
  )
ORDER BY c.distill_idle_anchor_at ASC
"""


def _cutoff(now_text: str, minutes: int) -> str:
    base = datetime.fromisoformat(now_text.replace("Z", "+00:00"))
    return (base - timedelta(minutes=minutes)).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def scan_candidates(
    settings: Settings, *, now: str | None = None, limit: int = 5,
) -> dict[str, Any]:
    """列出本轮真正够格的窗口。只读，不改任何状态。"""
    stamp = now or utcnow_iso()
    conn = connect(settings.db_path)
    try:
        rows = conn.execute(
            _SQL_CANDIDATES,
            (_cutoff(stamp, daily_distillation.MIN_IDLE_MINUTES), stamp),
        ).fetchall()
        picked: list[dict[str, Any]] = []
        for row in rows:
            verdict = daily_distillation.idle_eligibility(conn, row, stamp)
            if verdict["eligible"]:
                picked.append({
                    "conversation_id": str(row["id"]),
                    "persona_id": str(row["persona_id"]),
                    "idle_seconds": verdict["idle_seconds"],
                    "idle_minutes": verdict["idle_minutes"],
                    "undistilled_completed_messages": verdict["undistilled_completed_messages"],
                })
                if len(picked) >= max(limit, 1):
                    break
        return {"scanned": len(rows), "eligible": len(picked), "candidates": picked}
    finally:
        conn.close()


def run_idle_round(
    settings: Settings, *, now: str | None = None, limit: int = 5,
) -> dict[str, Any]:
    """扫描并执行一轮空闲整理。失败只影响那个会话，不中断整轮。"""
    if not settings.distill_idle_enabled:
        return {"enabled": False, "scanned": 0, "eligible": 0, "results": []}

    scan = scan_candidates(settings, now=now, limit=limit)
    results: list[dict[str, Any]] = []
    for item in scan["candidates"]:
        conversation_id = item["conversation_id"]
        try:
            outcome = daily_distillation.run_distillation(
                settings, conversation_id,
                request_model=_request_model(),
                intent="auto",
                now=now,
            )
            results.append({
                "conversation_id": conversation_id,
                "status": outcome.get("status"),
                "message_count": outcome.get("message_count"),
                "remainder_messages": outcome.get("remainder_messages"),
                "partial": outcome.get("partial"),
            })
        except AevoraError as exc:
            # 资格在领取事务里失效（刚好来了新消息 / 刚被别的入口整理）、
            # 或单轮超容量被明确阻断：都不是"坏了"，如实记下来等下一轮。
            log.info("空闲整理跳过 %s：%s", conversation_id, exc)
            results.append({
                "conversation_id": conversation_id,
                "status": "skipped",
                "reason": str(exc),
            })
        except Exception:  # noqa: BLE001 - 单个会话失败不能带倒整轮扫描
            log.exception("空闲整理失败 %s", conversation_id)
            results.append({"conversation_id": conversation_id, "status": "error"})
    return {
        "enabled": True,
        "scanned": scan["scanned"],
        "eligible": scan["eligible"],
        "results": results,
    }


def _request_model():
    """与聊天入口同一个模型请求函数（延迟导入，避免服务层循环引用）。"""
    from .daily import _request_model as request_model

    return request_model


class IdleDistillLoop:
    """常驻线程：每隔一段时间看一次有没有窗口够格。

    间隔不是"整理频率"：够不够格由专用锚点与配置决定，这里只决定
    "多久看一眼"。看太勤没有意义（空闲门槛最少 10 分钟），看太懒会让
    "20 分钟到了"变成"29 分钟才整理"。
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.interval = max(float(settings.distill_idle_scan_seconds), 5.0)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_summary: dict[str, Any] | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="distill-idle", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=max(self.interval, 5.0))

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.last_summary = run_idle_round(
                    self.settings, limit=self.settings.distill_idle_max_per_round,
                )
                if self.last_summary.get("results"):
                    log.info("空闲整理轮次：%s", self.last_summary)
            except Exception:  # noqa: BLE001 - 调度线程不能死
                log.exception("空闲整理轮次失败")
