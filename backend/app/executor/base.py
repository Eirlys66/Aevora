"""执行器抽象契约。

刻意用同步迭代器而不是 asyncio：首版 Worker 是单进程单线程循环，
同步模型更容易推理"拿到哪一步、崩了停在哪"。将来接入真正的流式执行器时，
在适配器内部起线程/子进程即可，不影响这层契约。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Iterator


class ExecutorUnavailable(RuntimeError):
    """执行器不可用。

    Worker 捕获它之后把作业标记为 ``not_implemented``，
    **不会**记成 succeeded，也**不会**记成 failed —— 因为什么都没跑。
    """


@dataclass
class ExecutionRequest:
    """一次执行请求。字段来自已确认的提案，不可由聊天文本拼装。"""

    job_id: str
    task_id: str
    project_id: str
    worker_id: str
    project_root: str
    goal: str
    scope: str
    argv: list[str]
    capabilities: list[str]
    done_criteria: str
    lease_token: str = ""
    recovery_point: dict[str, Any] = field(default_factory=dict)


@dataclass
class ExecutionEvent:
    """执行器向外的结构化事件。后端落库后才推给前端。"""

    type: str
    payload: dict[str, Any] = field(default_factory=dict)


class Executor(ABC):
    """执行器适配器基类。

    实现者必须保证：
    - 只在 ``project_root`` 之内产生副作用；
    - 能力清单之外的工具一律拒绝（后端已校验一次，这里再校验一次）；
    - 取消是"请求"，不承诺回滚；
    - 状态不确定时抛错或返回 needs_verification，不要谎报成功。
    """

    name: str = "abstract"

    @abstractmethod
    def inspect(self) -> dict[str, Any]:
        """自检：返回是否可用、依赖是否就绪。不得有副作用。"""

    @abstractmethod
    def start(self, request: ExecutionRequest) -> str:
        """启动一次执行，返回执行句柄（handle）。"""

    @abstractmethod
    def stream_events(self, handle: str) -> Iterator[ExecutionEvent]:
        """按顺序产出执行事件，直到终态。"""

    @abstractmethod
    def steer(self, handle: str, message: str) -> None:
        """向执行中的作业追加指示。"""

    @abstractmethod
    def cancel(self, handle: str) -> None:
        """请求取消。不保证回滚。"""

    @abstractmethod
    def recover(self, job_id: str, recovery_point: dict[str, Any]) -> dict[str, Any]:
        """尝试恢复一个中断的作业，返回恢复结论。

        不允许"直接重跑"：必须先核对已产生的副作用。
        """
