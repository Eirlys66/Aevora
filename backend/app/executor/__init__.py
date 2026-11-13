"""执行器契约与注册表。

首版的立场很明确：**接口先定死，实现故意留空**。
不接 Codex、不接 Agents SDK、不运行任何用户代码。

契约沿用设计文档 §8 的六个动作：
    start / stream_events / steer / cancel / inspect / recover
"""

from __future__ import annotations

from .base import (
    ExecutionEvent,
    ExecutionRequest,
    Executor,
    ExecutorUnavailable,
)
from .null_executor import NullExecutor
from .sandbox_executor import SandboxExecutor

__all__ = [
    "ExecutionEvent",
    "ExecutionRequest",
    "Executor",
    "ExecutorUnavailable",
    "NullExecutor",
    "SandboxExecutor",
    "get_executor",
]

_REGISTRY: dict[str, type[Executor]] = {
    "null": NullExecutor,
    "sandbox": SandboxExecutor,
}


def get_executor(name: str, settings=None) -> Executor:
    """按名字取执行器实例。

    未注册的名字直接抛 ExecutorUnavailable —— 不要退回 null 静默降级，
    否则配置写错会被当成"执行器还没接"悄悄放过。
    """
    factory = _REGISTRY.get(name)
    if factory is None:
        raise ExecutorUnavailable(f"未注册的执行器：{name!r}（首版仅注册 {sorted(_REGISTRY)}）")
    if name == "sandbox":
        return factory(settings)
    return factory()


def registered() -> list[str]:
    return sorted(_REGISTRY)
