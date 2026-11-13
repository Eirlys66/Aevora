"""空执行器：首版的占位实现。

它**什么都不做**，而且每一次调用都明确报错。
这是刻意的：宁可让作业停在 ``not_implemented`` 让人看见，
也不要搞一个"假装成功"的假执行器，把授权链路验证得看起来通了、实际没通。
"""

from __future__ import annotations

from typing import Any, Iterator

from .base import ExecutionEvent, ExecutionRequest, Executor, ExecutorUnavailable

_REASON = (
    "首版未接入执行器：不连接 Codex App Server，不连接 Agents SDK，"
    "不在服务器上运行任何用户代码。作业已记录，等待执行器适配器实现。"
)


class NullExecutor(Executor):
    name = "null"

    def inspect(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ready": False,
            "executes_code": False,
            "reason": _REASON,
        }

    def start(self, request: ExecutionRequest) -> str:
        raise ExecutorUnavailable(_REASON)

    def stream_events(self, handle: str) -> Iterator[ExecutionEvent]:
        raise ExecutorUnavailable(_REASON)

    def steer(self, handle: str, message: str) -> None:
        raise ExecutorUnavailable(_REASON)

    def cancel(self, handle: str) -> None:
        # 取消是唯一不报错的：首版没有运行时，取消请求落库即可，无需通知谁。
        return None

    def recover(self, job_id: str, recovery_point: dict[str, Any]) -> dict[str, Any]:
        raise ExecutorUnavailable(_REASON)
