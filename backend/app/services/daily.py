"""日常业务薄入口：发送、手动整理和启动恢复。"""

from __future__ import annotations

import asyncio
from typing import Any
from ..config import Settings
from ..errors import InvalidRequest
from . import daily_chat_stream
from . import daily_model_io
from . import daily_distillation
from . import daily_turn_run


async def run_distillation(
    settings: Settings, conversation_id: str, *, intent: str = "auto",
) -> dict[str, Any]:
    """执行一次会话蒸馏（T0 → 原子记忆）；模型调用走 memory_processing 配置。

    ``intent="manual"`` 表示用户点了"整理当前记忆"：可跳过自动数量/空闲条件，
    但会话锁、完整轮次范围、容量与来源校验照旧。
    """
    if intent not in {"auto", "manual"}:
        raise InvalidRequest("整理意图只能是 auto 或 manual")
    return await asyncio.to_thread(
        daily_distillation.run_distillation, settings, conversation_id,
        request_model=daily_model_io._request_model, intent=intent,
    )


async def send_turn(
    settings: Settings, conversation_id: str, content: str, idempotency_key: str,
    *, skip_distillation_check: bool = False, asset_ids: list[str] | None = None,
    topic_ids: list[str] | None = None, quote=None,
) -> dict[str, Any]:
    """Keep the entire connection lifetime on one thread, off the ASGI event loop.

    The turn has its own asyncio loop for cancellable model requests. User stop
    requests remain DB-backed and are polled there. No Connection crosses threads.
    """
    return await daily_chat_stream.submit(settings, conversation_id, content, idempotency_key,
        streaming=False, wait=True, skip_distillation_check=skip_distillation_check,
        asset_ids=asset_ids, topic_ids=topic_ids, quote=quote)


def recover_pending(settings: Settings) -> int:
    """启动恢复的公共业务入口；实现由回合编排模块拥有。"""
    return daily_turn_run.recover_pending(settings)
