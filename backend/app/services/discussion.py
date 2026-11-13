"""工作区讨论区的模型回复。

**这条链只有一个副作用：写一条 ``assistant`` 消息。**

不建提案、不建授权、不建作业、不派发任何东西。讨论是讨论，提案是提案，
两者之间的桥只有用户亲手点的两下——「让模型起草」与「提交提案」。
模型在讨论里说得再像"我这就去改"，也什么都没改；这正是它敢放开聊的前提。

**为什么不干脆"聊完自动生成提案"**

那样"聊天"和"承诺执行"就搅在一起了：用户一句"你看着办"，模型自己把提案提交了，
授权流程就从"人工审核"退化成"事后追认"。所以这里宁可多一步点击。

**模型能看到什么**

任务标题、目标、完成条件，以及最近若干条讨论消息（单条截断、总量有预算，
与起草共用同一套裁剪，见 :func:`recent_messages`）。**看不到**项目文件、目录、
日志、产物。它说的每句关于"你的项目里有什么"的话都是猜的，所以系统提示里
明确要求缺信息就问。

**为什么要求最后一条必须是用户消息**

回复是"对用户这句话的回应"。最后一条若是助手消息，说明已经回过了
（双击、刷新、重放请求都会造成这种局面），再回一条就会在讨论区留下
两条内容近似的回复。直接用 409 挡住，而不是"回一条空的"。
"""

from __future__ import annotations

from typing import Any

from ..config import Settings
from ..errors import Conflict, ServiceUnavailable, UpstreamFailure
from .common import db, load_task
from .draft_provider import (
    DraftProvider,
    DraftProviderEmpty,
    DraftProviderNotConfigured,
    DraftProviderTimeout,
    DraftProviderUnavailable,
    build_provider,
)
from .messages import create_internal_message

# 复用起草那边的裁剪与预算：**截断必须只有一个实现**。两处各写一份，
# 「讨论里模型看到的上下文」和「起草时模型看到的上下文」就会悄悄不一致。
from .proposal_drafts import _recent_messages as recent_messages

DEFAULT_MESSAGE_LIMIT = 20
# 回复长度上限。只是兜底：``max_tokens`` 已经限了一次，这里防的是
# 兼容接口忽略该参数时的极端输出，免得一条消息把库撑大。
MAX_REPLY_CHARS = 8000
TRUNCATION_SUFFIX = "…（回复过长已截断）"

SYSTEM_PROMPT = (
    "你是 Aevora 工作区的讨论助手。用户正在把一个任务说清楚，说清之后他会自己"
    "决定是否提交提案。\n"
    "\n"
    "你的职责：帮他把「要做什么、不要做什么、怎么算做完」聊清楚。\n"
    "\n"
    "硬性限制（不要假装能突破）：\n"
    "1. 你不能执行任何操作：不读项目文件、不联网、不运行命令、不提交提案、"
    "不创建授权、不改任何配置。\n"
    "2. 你看不到代码、目录和产物，只能看到下面的任务信息与这段对话。"
    "缺信息就直接问，不要猜、不要编文件名。\n"
    "3. 不要声称「已完成」「已修改」「已经跑过了」任何事。\n"
    "4. 不要替用户写提案的六个字段（goal / scope / command_argv / capabilities / "
    "done_criteria / risk_notes）。那是「让模型起草」按钮的事，你的任务是把想法聊清楚。\n"
    "5. 用中文回答，简短（一般 3~6 句），需要确认的地方直接提问。\n"
    "\n"
    "如果用户只是打招呼，简短回应，然后问他这次要做什么。"
)


def _system_prompt(task: dict[str, Any]) -> str:
    return (
        f"{SYSTEM_PROMPT}\n"
        "\n"
        "当前任务：\n"
        f"标题：{task['title']}\n"
        f"目标：{task['goal'] or '（未填写）'}\n"
        f"完成条件：{task['done_criteria'] or '（未填写）'}"
    )


def _history(messages: list[dict[str, Any]]) -> list[dict[str, str]]:
    """把库里的消息转成 ``chat/completions`` 的 messages。

    ``system`` 角色的历史消息按用户视角并入 user：模型没必要看见
    系统自己的内部记录，那只会让它以为"有人已经替它做过判断"。
    """
    history: list[dict[str, str]] = []
    for message in messages:
        role = "assistant" if message.get("role") == "assistant" else "user"
        content = str(message.get("content") or "").strip()
        if not content:
            continue
        history.append({"role": role, "content": content})
    return history


def _clip_reply(text: str) -> str:
    reply = (text or "").strip()
    if len(reply) > MAX_REPLY_CHARS:
        return reply[:MAX_REPLY_CHARS] + TRUNCATION_SUFFIX
    return reply


def generate_reply(
    settings: Settings,
    task_id: str,
    *,
    message_limit: int = DEFAULT_MESSAGE_LIMIT,
    provider: DraftProvider | None = None,
) -> dict[str, Any]:
    """就当前讨论生成一条助手回复并落库。

    ``provider`` 只供测试注入替身；路由层不传，生产路径恒为
    :func:`build_provider`（界面配置优先，环境变量兜底）。
    """
    limit = max(1, min(int(message_limit), 50))

    # ── 1. 读上下文（只读）────────────────────────────────────
    with db(settings) as conn:
        task = load_task(conn, task_id)
        messages = recent_messages(conn, task_id, limit)
        task_info = {
            "title": task["title"],
            "goal": task["goal"],
            "done_criteria": task["done_criteria"],
        }

    if not messages or messages[-1].get("role") != "user":
        raise Conflict("上一条已经是助手的回复，先发一条新消息再说")

    # ── 2. 调模型 ────────────────────────────────────────────
    try:
        active = provider if provider is not None else build_provider(settings)
    except DraftProviderNotConfigured as exc:
        raise ServiceUnavailable(str(exc), detail={"configured": False}) from exc

    converse = getattr(active, "converse", None)
    if converse is None:  # pragma: no cover - 防的是换实现时静默失效
        raise ServiceUnavailable("当前适配器不支持多轮对话")

    try:
        raw = converse(_system_prompt(task_info), _history(messages))
    except DraftProviderTimeout as exc:
        raise UpstreamFailure(
            f"{exc}；你的消息已经保存，只是没有回复", detail={"reason": "timeout"}
        ) from exc
    except DraftProviderEmpty as exc:
        raise UpstreamFailure(
            f"{exc}；你的消息已经保存，只是没有回复", detail={"reason": "empty"}
        ) from exc
    except DraftProviderUnavailable as exc:
        raise UpstreamFailure(str(exc), detail={"reason": "unavailable"}) from exc

    reply = _clip_reply(raw)
    if not reply:  # pragma: no cover - 适配层已挡空回复，这里是最后一道
        raise UpstreamFailure("模型返回了空回复", detail={"reason": "empty"})

    # ── 3. 落库（唯一副作用）──────────────────────────────────
    # 走 create_internal_message：助手消息只能由服务端写，公共接口一律 user。
    # 内部消息不触发每日确认——确认针对的是"用户在默认同意下发指令"。
    message = create_internal_message(settings, task_id, role="assistant", content=reply)

    return {
        "message": message,
        "model": getattr(active, "model", ""),
        "input": {"message_count": len(messages), "message_limit": limit},
    }
