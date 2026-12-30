"""单次工具循环、段预算、工具过程持久化和送达确认。"""

from __future__ import annotations

import asyncio
from threading import Event
import hashlib
import json
import logging
import os
from typing import Any
from ..clock import utcnow_iso
from ..config import Settings
from ..db import tx
from ..errors import InvalidRequest, UpstreamFailure
from ..ids import new_id
from . import daily_chat_stream
from . import daily_model_io
from . import daily_tool_dispatch
from . import daily_tool_budget
from . import daily_conversations
from . import daily_message_recall
from . import daily_distillation
from . import daily_executor
from . import daily_web_tools, daily_tool_images
from . import daily_tool_segments
from . import daily_toolset
from . import daily_tool_loading
from . import daily_builtin_tools
from . import daily_tool_definitions
from . import daily_turn_context
from . import daily_chat_context
from . import daily_external_tools


def shell_requires_approval(settings) -> bool:
    """run_shell 是否需要单次确认：设置项优先，环境变量兜底。

    执行分支与各处文案共用本函数（UI-A03）：工具描述、自主唤醒提示不得
    写死"免确认"或"每次确认"，以这里的判定为准。
    """
    if bool(getattr(settings, "run_shell_require_approval", False)):
        return True
    return os.environ.get("AEVORA_RUN_SHELL_REQUIRE_APPROVAL", "").strip().lower() in {
        "1", "true", "yes", "on"}


log = logging.getLogger("aevora.daily")


# These caps belong only to this memory-tool orchestration loop. Other tool
# families (for example external MCP actions) must have independent budgets.
MAX_MEMORY_TOOL_CALLS_PER_TURN = 200

MAX_MEMORY_TOOL_ROUNDS_PER_TURN = 80

# A separate family budget: external tools never consume memory-tool allowance.
MAX_EXTERNAL_TOOL_CALLS_PER_TURN = 300

MAX_EXTERNAL_TOOL_ROUNDS_PER_TURN = 100

def _record_guide_injection(
    settings: Settings, conversation_id: str, turn_id: str,
    toolset: Any, context: str, messages: list[dict[str, Any]],
) -> None:
    """记录「本回合实际注入了哪一版指南与经验」，并顺手验一次装配结果。

    为什么不能只记「库里有几行」：那只证明写过库，证明不了内容进了请求。这里对最终
    messages 序列化后**逐段**做子串校验——每段指南块必须原样出现在请求里，缺一段就
    把它的短摘要记进 ``missing_blocks``。

    刻意不抛异常：审计观测不该让一回合失败。但留痕必须准确，所以 ``missing_blocks``
    为空才是「真的注入了」，非空就是装配链路丢内容，事后查事件即可定位。
    """
    parts = getattr(toolset, "guide_parts", ()) or ()
    if not parts:
        return
    try:
        blob = json.dumps(messages, ensure_ascii=False)
    except (TypeError, ValueError):
        blob = ""
    blocks = [item for item in context.split("\n\n") if item.strip()]
    missing = [
        hashlib.sha256(item.encode("utf-8")).hexdigest()[:12]
        for item in blocks
        if item not in blob
    ]
    payload = {
        # 只存指纹与长度，不存正文：正文可达数千字，塞进事件表毫无用处。
        "packages": [dict(part) for part in parts],
        "blocks": len(blocks),
        "total_chars": len(context),
        "context_sha256": hashlib.sha256(context.encode("utf-8")).hexdigest(),
        "missing_blocks": missing,
        "message_count": len(messages),
    }
    try:
        daily_conversations._record_tool_event(
            settings, conversation_id, turn_id, "daily.context.tools.injected", payload)
    except Exception:  # noqa: BLE001
        log.warning("指南注入事件写入失败", exc_info=True)

def _start_segment(conn, turn_id: str, attempt_id: str) -> tuple[dict | None, str]:
    """开一段工具执行段；没有持久化连接时返回 (None, "")，退回旧行为。

    段只是账，不是开关：拿不到连接（部分轻量调用方不落库）就不记账，
    工具照常跑。
    """
    if conn is None or attempt_id is None:
        return None, ""
    owner = new_id("own")
    try:
        with tx(conn):
            segment = daily_tool_segments.open_segment(
                conn, turn_id=turn_id, attempt_id=attempt_id, owner_token=owner)
        return segment, owner
    except Exception:  # noqa: BLE001 —— 记账失败不该让整轮聊天失败
        log.exception("工具执行段未能开启；turn_id=%s", turn_id)
        return None, ""

def _charge_segment(
    conn, segment: dict | None, owner: str, *, calls: int = 0, rounds: int = 0,
) -> tuple[dict | None, str | None]:
    """记消耗并返回该暂停的原因；返回 (段, None) 表示还能继续。"""
    if segment is None:
        return None, None
    try:
        with tx(conn):
            updated = daily_tool_segments.charge(
                conn, segment, owner_token=owner, calls=calls, rounds=rounds)
            reason = updated.get("pause_reason")
            if reason:
                daily_tool_segments.pause(
                    conn, str(updated["id"]), str(reason), owner_token=owner)
        return updated, (str(reason) if reason else None)
    except daily_tool_segments.SegmentPaused as exc:
        return segment, exc.reason
    except Exception:  # noqa: BLE001
        log.exception("工具执行段计数失败；segment=%s", segment.get("id"))
        return segment, None

def _close_segment(conn, segment: dict | None, owner: str, status: str) -> None:
    if segment is None or conn is None:
        return
    try:
        with tx(conn):
            daily_tool_segments.close(
                conn, str(segment["id"]), status, owner_token=owner)
    except Exception:  # noqa: BLE001
        log.exception("工具执行段未能收尾；segment=%s status=%s", segment.get("id"), status)

class _MemoryToolRun:
    """单个 turn/attempt 的工具循环；可变状态只在本实例内共享原引用。

    请求 worker 只拿 profile/messages/tools 和本次请求的 Event；连接、
    transcript 落库、送达确认及展示收尾始终留在编排线程。
    """

    def __init__(
        self,
        settings: Settings,
        profile: dict[str, str],
        persona,
        history: list[dict[str, Any]],
        conversation_id: str,
        persona_id: str,
        turn_id: str,
        recall_context: str = "",
        resident_context: str = "",
        residency_persona_context: str = "",
        external_context: str | None = None,
        initial_toolset: daily_toolset.ToolSet | None = None,
        outcome: dict[str, Any] | None = None,
        conn=None,
        attempt_id: str | None = None,
        # 历史窗口内是否出现过外部工具返回。**只用于观测与追溯**，不决定工具
        # 暴露——常用记忆工具与内置发现入口始终可用，资料防护沿用原提示规则。
        history_external_seen: bool = False,
        worldbook_snapshot: dict[str, Any] | None = None,
        direct_context: str = "",
    ) -> None:
        self.settings = settings
        self.profile = profile
        self.persona = persona
        self.history = history
        self.conversation_id = conversation_id
        self.persona_id = persona_id
        self.turn_id = turn_id
        self.recall_context = recall_context
        self.resident_context = resident_context
        self.residency_persona_context = residency_persona_context
        self.external_context = external_context
        self.initial_toolset = initial_toolset
        self.outcome = outcome
        self.images = daily_tool_images.TurnImages()
        self.album_receipts = {}
        self.conn = conn
        self.attempt_id = attempt_id
        self.history_external_seen = history_external_seen
        self.worldbook_snapshot = worldbook_snapshot
        self.direct_context = direct_context
        self.base_messages = daily_chat_context._openai_messages(self.persona, self.history, recall_context=self.recall_context,
                                        resident_context=self.resident_context, direct_context=self.direct_context)
        self.tool_messages = daily_chat_context._openai_messages(
            self.persona, self.history, memory_tools=True, recall_context=self.recall_context,
            resident_context=self.resident_context, direct_context=self.direct_context,
        )
        self.builtin_catalog = daily_tool_definitions.builtin_catalog(self.settings)
        self.builtin_tools = daily_builtin_tools.resident_tools(self.builtin_catalog)
        # 工具过程落库（§八）：每个调用批次及结果在下一次模型请求前持久化并
        # 校验 call_id 配对；落库失败不得把未可靠保存的工具过程当成功记录。
        # trust 不进出站消息（非标准键可能被供应商拒绝），用并行映射记录。
        self.tool_trust: dict[str, str] = {}
        # call_id -> {execution_id, replayed, status}：工具结果落库时一起写进
        # payload，审计与上下文记录靠它对上同一次远端操作。
        self.tool_execution: dict[str, dict[str, Any]] = {}
        # Retain the original message objects: only records actually present in an
        # acknowledged outbound payload may be marked sent. No historical backfill.
        self.awaiting_tool_context: list[tuple[str, dict[str, Any], bytes]] = []

        self.calls_used = 0
        self.memory_call_ordinal = 0
        self.external_calls_used = 0
        self.memory_rounds = 0
        self.external_rounds = 0
        # 历史窗口内含外部工具返回时只记一笔观测，不再关闭记忆工具。
        # 护栏位置已从工具层下沉到提示层（见 _openai_messages 的记忆工具规则段）；
        # 保留这条判断是为了出事时能查"本次输入里有没有外部内容"。
        if self.history_external_seen:
            daily_conversations._record_tool_event(
                self.settings, self.conversation_id, self.turn_id, "daily.turn.external_history_visible",
                {"note": "历史窗口内含外部工具返回；仅供追溯，不影响工具暴露"},
            )
        self.max_calls = MAX_MEMORY_TOOL_CALLS_PER_TURN
        self.max_rounds = MAX_MEMORY_TOOL_ROUNDS_PER_TURN + MAX_EXTERNAL_TOOL_ROUNDS_PER_TURN
        # 文件／命令工具可经内置入口调用；开关关闭时不进入目录，也不能执行。
        self.exec_names: set[str] = set()
        if daily_executor.enabled(self.settings):
            self.exec_names = set(daily_executor.EXEC_TOOL_NAMES)
        self.read_grants: set[tuple[str, str, int]] = set()
        self.topic_read_grants: set[str] = set()
        self.reading_contexts: set[tuple[str, str, str, int]] = set()
        self.emotion_read_budget = {"used": 0}
        self.self_awareness_read_budget = {"used": 0}
        self.core_memory_read_budget = {"used": 0}
        self.memory_source_read_budget = {"used": 0}
        self.profile_key = (self.profile["base_url"].rstrip("/"), self.profile["model"])
        # 从当前会话恢复仍获授权的选择；缓存不携带授权。load 成功后就地登记，
        # 重建 ToolSet 后从**下一次**模型请求生效（方案 §5.1）。
        self.loaded: dict[str, tuple[str, ...]] = dict(self.initial_toolset.selection) if self.initial_toolset else {}

    async def prepare(self) -> None:
        """装配首轮上下文，建立本 attempt 的落库与段预算基线。"""
        self.toolset = self.initial_toolset
        if self.toolset is None:
            # 调用方（send_turn）已在召回之前取过：召回容量必须扣掉这一段，否则
            # 算出来的余量比真实余量大一截。这里只给不留痕的调用方兜底。
            self.toolset = await asyncio.to_thread(
                daily_external_tools._load_toolset, self.settings, self.conversation_id, self.turn_id, self.persona_id)
            self.loaded = dict(self.toolset.selection)
        if self.external_context is None:
            self.external_context = self.toolset.guides
        if self.external_context:
            if self.profile.get("_distill_mode", "retain") == "retain":
                daily_chat_context._assert_external_context_size(self.external_context)
            self.tool_messages = daily_chat_context._openai_messages(
                self.persona, self.history, memory_tools=True, recall_context=self.recall_context,
                external_tool_context=self.external_context, resident_context=self.resident_context, direct_context=self.direct_context,
            )
            _record_guide_injection(
                self.settings, self.conversation_id, self.turn_id, self.toolset, self.external_context, self.tool_messages,
            )

        # 落库起点 = 历史装配（含历史工具 transcript 回放）完成后的长度：历史行
        # 属于原回合的记录，绝不能被重新落成本 attempt 的执行记录（审计 P1-1）。
        self.persisted_index = len(self.tool_messages)
        # 工具执行段：轮数、调用次数、时长都记在这里。暂停时回合仍按正常路径
        # 收尾（回复里说清"停在哪儿、怎么继续"），段本身留着 paused 供状态页查。
        self.segment, self.segment_owner = _start_segment(self.conn, self.turn_id, self.attempt_id)
        self.paused_reason: str | None = None
        self.automatic_segments = self.profile.get("_distill_mode", "retain") != "retain"
        self.turn_tool_start = len(self.tool_messages)
        self.detector = daily_tool_budget.LoopDetector()
        self.loop_reason = ""
        self._last_batch_tools: list[str] = []

        self.writer = daily_chat_stream.current()
        self.recall_delivery_recorded = False
        self.toolset_dirty = False

    async def run(self) -> str:
        """准备、请求、执行单批工具，再继续或结束；每次调用独占此状态。"""
        await self.prepare()
        if self.profile.get("_text_replacement"):
            response = await self._request_replacement(
                "本次仅重新生成文字回答，不执行工具。不要声称本次已执行操作。")
            if response.get("_paused") or response.get("tool_calls") or not response.get("content", "").strip():
                raise RuntimeError("未获得完整文字回复")
            return response["content"]
        resume_call = self.profile.get("_approval_resume_call")
        if resume_call:
            resume_response = {"content": "", "tool_calls": [resume_call]}
            # DeepSeek thinking 契约：重放的 assistant(tool_calls) 消息必须
            # 原样回传 reasoning_content，缺键 400（2026-12-10 审批重放挂）。
            resume_reasoning = self.profile.get("_approval_resume_reasoning")
            if isinstance(resume_reasoning, str):
                resume_response["_reasoning_replay"] = resume_reasoning
            reason = await self._execute_batch(resume_response)
            if reason:
                return self._finish_paused(reason)
        if self.profile.get("provider") != "chatgpt_subscription" and daily_model_io._TOOL_SUPPORT_CACHE.get(self.profile_key) is False:
            daily_conversations._record_tool_event(self.settings, self.conversation_id, self.turn_id, "daily.memory_tools.unavailable", {
                "provider_status": None, "cached": True,
            })
            fallback = await self._request_fallback(
                "本模型当前不支持记忆工具；不要声称已经读取、保存或修改任何记忆。",
                "tools_unsupported_fallback")
            if fallback.get("_paused"):
                return self._finish_paused(fallback["_paused"])
            return fallback["content"]

        round_index = -1
        while self.automatic_segments or round_index + 1 < self.max_rounds:
            round_index += 1
            try:
                exposed_tools = await self._prepare_round(round_index + 1)
                if self.paused_reason:
                    return self._finish_paused(self.paused_reason)
                req_phase = "after_tools" if self._last_batch_tools else "initial"
                response = await self.request_cancellable(self.tool_messages, exposed_tools, request_phase=req_phase, previous_tools=self._last_batch_tools)
                if response.get("_paused"):
                    return self._finish_paused(response["_paused"])
            except daily_model_io.ToolCallsUnsupported as exc:
                daily_conversations._record_tool_event(self.settings, self.conversation_id, self.turn_id, "daily.memory_tools.unavailable", {
                    "provider_status": exc.status_code,
                })
                fallback = await self._request_fallback(
                    "本轮记忆工具不可用；不要声称已经读取、保存或修改任何记忆。",
                    "tools_unavailable_fallback")
                if fallback.get("_paused"):
                    return self._finish_paused(fallback["_paused"])
                daily_model_io._TOOL_SUPPORT_CACHE[self.profile_key] = False
                _close_segment(self.conn, self.segment, self.segment_owner, "failed")
                return fallback["content"]

            self.segment, self.paused_reason = self.charge_segment()
            if self.paused_reason:
                return self._finish_paused(self.paused_reason)
            if not response["tool_calls"]:
                return self._finish_response(response)
            reason = await self._execute_batch(response)
            if reason:
                return self._finish_paused(reason)
            if self.images.selected:
                if self.outcome is not None:
                    self.outcome["images"] = self.images
                return self._finish_response({"content": self.images.caption})
            if self.loop_reason:
                break
        return await self._final_response()

    async def _refresh_toolset(self) -> None:
        if self.toolset_dirty:
            # load 生效于下一次模型请求：这里重建，让本轮请求就带上新工具。
            rebuilt = await asyncio.to_thread(
                daily_external_tools._load_toolset, self.settings, self.conversation_id, self.turn_id, self.persona_id, self.loaded)
            # 已注入的 guides 与新加的包可能不同；系统消息按新 guides 重装，
            # 已累积的工具过程（tool_messages 尾部）必须保留。
            if rebuilt.guides and rebuilt.guides != (self.external_context or ""):
                # persisted_index moves after each durable batch. It is NOT
                # the beginning of this turn's transcript: using it here
                # drops results that were just saved but not yet delivered.
                tail = self.tool_messages[self.turn_tool_start:]
                self.tool_messages = daily_chat_context._openai_messages(
                    self.persona, self.history, memory_tools=True, recall_context=self.recall_context,
                    external_tool_context=rebuilt.guides, resident_context=self.resident_context, direct_context=self.direct_context,
                )
                # 重建后的历史装配长度就是新的落库基线，tail 接在其后。
                self.persisted_index = len(self.tool_messages)
                self.turn_tool_start = len(self.tool_messages)
                self.tool_messages.extend(tail)
                # tail already has durable rows; never record it twice.
                self.persisted_index = len(self.tool_messages)
                self.external_context = rebuilt.guides
            self.toolset = rebuilt
            self.toolset_dirty = False

    def _exposed_tools(self) -> list[dict[str, Any]]:
        exposed_tools = (
            self.builtin_tools
            + self.toolset.as_list()
            + self.profile.get("_album_tools", [])
            + self.profile.get("_wechat_tools", [])
        )
        if self.images.shareable:
            exposed_tools.append(daily_tool_images.SEND_IMAGE)
        return exposed_tools

    async def _prepare_round(self, round_number) -> list[dict[str, Any]] | None:
        await self._refresh_toolset()
        # 一轮模型请求 = 一轮工具循环，计入段预算（搜索/加载也算）。
        self.segment, self.paused_reason = self.charge_segment(rounds=1)
        if self.paused_reason:
            return None
        # 内置说明经工具结果追加，原生清单不因查看更多内置能力而改变。
        exposed_tools = self._exposed_tools()
        # 工具循环每轮都按最终 payload 重新核账：上一轮追加的工具结果会持续
        # 推高上下文，越到后面越容易越过容量。
        try:
            self.prepare_request(exposed_tools)
            daily_chat_context._assert_payload_within_budget(
                self.profile, self.tool_messages, exposed_tools, phase=f"tool_round_{round_number}",
                settings=self.settings,
            )
        except (daily_chat_context.ContextBudgetExceeded, daily_distillation.DistillationRequired):
            daily_conversations._record_tool_event(
                self.settings, self.conversation_id, self.turn_id, "daily.memory_tools.budget_exceeded", {
                    "round": round_number,
                    "tool_calls_used": self.calls_used,
                    "external_calls_used": self.external_calls_used,
                },
            )
            _close_segment(self.conn, self.segment, self.segment_owner, "failed")
            raise
        return exposed_tools

    async def request_cancellable(self, messages, tools=None, *, tool_choice: str | None = None, request_phase: str | None = None, previous_tools: list[str] | None = None) -> dict[str, Any]:
        """等待请求并轮询取消／段预算；接收事件仅属于本次请求。"""
        if self.writer and self.writer.stop.is_set():
            return {"content":"", "tool_calls":[], "_paused":"interrupted"}
        if self.writer:
            self.writer.begin_model()
        receipt = Event()
        requested_at = utcnow_iso()
        receipt_context = daily_model_io._MODEL_HTTP_RECEIPT.set(receipt)
        try:
            if self.profile.get("provider") == "chatgpt_subscription":
                from .chatgpt_model import request as subscription_request
                kw = {"on_accepted": receipt.set}
                if tool_choice is not None:
                    kw["tool_choice"] = tool_choice
                task = asyncio.create_task(subscription_request(self.profile, messages, tools, self.writer, **kw))
            elif self.writer and self.writer.streaming:
                from .chat_model_stream import request as stream_request
                kw = {"on_accepted": receipt.set}
                if tool_choice is not None:
                    kw["tool_choice"] = tool_choice
                task = asyncio.create_task(stream_request(self.profile, messages, tools, self.writer,
                    daily_model_io._parse_dsml_tool_calls, daily_model_io.ToolCallsUnsupported, **kw))
            else:
                if tools is None:
                    task = asyncio.create_task(asyncio.to_thread(daily_model_io._request_model, self.profile, messages))
                elif tool_choice is None:
                    task = asyncio.create_task(asyncio.to_thread(daily_model_io._request_model, self.profile, messages, tools))
                else:
                    task = asyncio.create_task(asyncio.to_thread(
                        daily_model_io._request_model, self.profile, messages, tools, tool_choice=tool_choice
                    ))
        finally:
            daily_model_io._MODEL_HTTP_RECEIPT.reset(receipt_context)
        confirmed = False

        def confirm_receipt():
            nonlocal confirmed
            if receipt.is_set() and not confirmed:
                self._confirm_tool_context_sent(messages, requested_at)
                self.confirm_recall_delivery()
                confirmed = True

        try:
            while not task.done():
                await asyncio.wait({task}, timeout=0.12)
                confirm_receipt()
                if self.writer: self.writer.flush()
                _, reason = self.charge_segment()
                if self.writer and self.writer.stop.is_set(): reason = 'interrupted'
                if reason:
                    task.cancel()
                    try: await task
                    except asyncio.CancelledError: pass
                    return {"content":"", "tool_calls":[], "_paused":reason}
            confirm_receipt()
            response = await task
            self.confirm_recall_delivery()
            from . import daily_usage
            usage_payload = {
                **daily_usage.normalize(response.get("usage")),
                "attempt_id": self.attempt_id,
                "model": self.profile["model"],
                "reasoning_effort": self.profile.get("reasoning_effort", "default"),
            }
            if self.profile.get("provider") == "chatgpt_subscription" and "_chatgpt_cache" in response:
                usage_payload["chatgpt_cache"] = response["_chatgpt_cache"]
            if request_phase:
                usage_payload["phase"] = request_phase
            if previous_tools:
                usage_payload["previous_tools"] = list(previous_tools)
            if self.profile.get("_text_replacement"):
                usage_payload["is_replacement"] = True
            daily_conversations._record_tool_event(self.settings, self.conversation_id, self.turn_id, "daily.model.usage", usage_payload)
            if self.writer: self.writer.end_model(response)
            return response
        finally:
            if not task.done():
                task.cancel()
                try: await task
                except asyncio.CancelledError: pass

    def _build_notice_messages(self, source: list[dict[str, Any]], message: str) -> list[dict[str, Any]]:
        messages = list(source)
        notice = {"role": "system", "content": message}
        insert_at = len(messages) - 1 if messages and messages[-1].get("role") == "user" else len(messages)
        messages.insert(insert_at, notice)
        return messages

    async def _request_replacement(self, message: str) -> dict[str, Any]:
        """编辑重发：保持系统提示词、历史前缀与工具定义结构一致，通过 tool_choice='none' 禁调工具以改善前缀缓存复用；
        供应商明确不兼容或配置关闭时，安全回退为纯文字重发；绝不因超时/断流/未知错误盲目重发。
        """
        keep_tools = bool(
            self.profile.get(
                "_replacement_keep_tools",
                getattr(self.settings, "replacement_keep_tools", True),
            )
        )
        provider_supports_tools = (
            self.profile.get("provider") == "chatgpt_subscription"
            or daily_model_io._TOOL_SUPPORT_CACHE.get(self.profile_key) is not False
        )
        exposed_tools = self._exposed_tools() if (keep_tools and provider_supports_tools) else []
        if not exposed_tools:
            return await self._request_fallback(message, "replacement")
        messages = self._build_notice_messages(self.tool_messages, message)
        daily_chat_context._assert_payload_within_budget(
            self.profile, messages, exposed_tools, phase="replacement", settings=self.settings
        )
        try:
            return await self.request_cancellable(messages, exposed_tools, tool_choice="none", request_phase="replacement")
        except daily_model_io.ToolCallsUnsupported as exc:
            daily_conversations._record_tool_event(
                self.settings, self.conversation_id, self.turn_id, "daily.memory_tools.unavailable", {
                    "provider_status": exc.status_code, "phase": "replacement",
                },
            )
            return await self._request_fallback(message, "replacement")

    async def _request_fallback(self, message, phase) -> dict[str, Any]:
        # 保留稳定系统前缀（index 0）与更早对话历史不变，将文字替换/降级说明插在末尾用户消息前，
        # 避免破坏供应商 prompt cache 前缀；tools 传 None，严格禁止执行工具。
        source = self.tool_messages if phase == "replacement" else self.base_messages
        messages = self._build_notice_messages(source, message)
        daily_chat_context._assert_payload_within_budget(self.profile, messages, None, phase=phase, settings=self.settings)
        return await self.request_cancellable(messages, request_phase=phase, previous_tools=self._last_batch_tools if phase != 'replacement' else None)

    async def _execute_batch(self, response) -> str | None:
        """顺序执行一批调用；暂停时交回原因，成功工具立即完成展示。"""
        if self.profile.get("_text_replacement"):
            raise RuntimeError("编辑重发禁止执行工具")
        calls = response["tool_calls"]
        ordered_names = [
            str(item.get("function", {}).get("name") or "")
            for item in calls if isinstance(item, dict) and isinstance(item.get("function"), dict)
            and str(item.get("function", {}).get("name") or "").strip()
        ]
        self._last_batch_tools = ordered_names
        names_in_batch = set(ordered_names)
        # 外部工具名是动态的：沿用本次 ToolSet 中的常驻入口与已加载别名。
        external_names = {item["function"]["name"] for item in self.toolset.tools}
        if names_in_batch & external_names:
            self.external_rounds += 1
        if names_in_batch - external_names:
            self.memory_rounds += 1

        self.tool_messages.append({
            "role": "assistant", "content": response["content"] or None, "tool_calls": calls,
            **({"reasoning_content": response["_reasoning_replay"]} if response.get("_reasoning_replay") is not None else {}),
            **({"_response_items": response["_response_items"], "_response_scope": response["_response_scope"]}
               if response.get("_response_items") else {}),
        })
        # A source read becomes available to a later model turn. A card write
        # emitted alongside the read cannot claim the model already saw it.
        available_reads = set(self.read_grants)
        for call in calls:
            if self.writer:
                if self.writer.stop.is_set(): return "interrupted"
            # 形态校验必须先于任何取字段的动作：writer.tool_start 要读 id 与
            # function.name，畸形调用若先落痕迹就会以 KeyError 冒到外层兜底，
            # 把下面这句可诊断的 UpstreamFailure 变成死代码。
            if not isinstance(call, dict) or not isinstance(call.get("id"), str):
                raise UpstreamFailure(daily_model_io.INVALID_TOOL_CALL_MESSAGE)
            function = call.get("function") if isinstance(call, dict) else None
            tool_name = str(function.get("name") or "") if isinstance(function, dict) else ""
            if self.writer:
                self.writer.tool_start(call)
            if self.detector.before_call(call):
                self.loop_reason = "同一工具及参数连续重复三次，已停止重复调用"
                self.complete_pending_pairs(self.loop_reason + "；本调用未执行")
                break
            if tool_name == daily_builtin_tools.CALL_TOOL:
                try:
                    arguments = daily_external_tools._call_arguments(call)
                    daily_external_tools._validate_tool_arguments(self.builtin_tools[-1]["function"]["parameters"], arguments)
                    target = daily_builtin_tools.unwrap(self.builtin_catalog, arguments)
                    daily_external_tools._validate_tool_arguments(target["function"]["parameters"], arguments["arguments"])
                    # Keep the original wrapper in the durable transcript and UI;
                    # dispatch its real identity with the same call id and guards.
                    tool_name = target["function"]["name"]
                    call = {**call, "function": {"name": tool_name,
                            "arguments": json.dumps(arguments["arguments"], ensure_ascii=False)}}
                except InvalidRequest as exc:
                    self.segment, self.paused_reason = self.charge_segment(calls=1)
                    result = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
                    self.append_tool_result(call["id"], result)
                    self.detector.result(result)
                    if self.paused_reason:
                        return self.paused_reason
                    continue
            from . import daily_album_tools, daily_wechat_notify
            if tool_name in daily_album_tools.TOOLS:
                reason = await daily_album_tools.dispatch(self, call, len(calls))
            elif tool_name in daily_wechat_notify.TOOLS:
                reason = await daily_wechat_notify.dispatch(self, call)
            elif tool_name == "send_image":
                reason = self.images.dispatch(self, call, daily_external_tools._call_arguments(call),
                                              len(calls), response.get("content"))
            elif self.exec_names and tool_name in self.exec_names:
                reason = await self._execute_executor_call(call, tool_name)
            elif tool_name in external_names:
                reason = await self._execute_external_call(call, tool_name)
            else:
                reason = await self._execute_memory_call(call, tool_name, available_reads)
            if reason:
                return reason
        self.images.flush(self.tool_messages, self.profile)
        if self.detector.end_round():
            self.loop_reason = "连续三轮工具结果没有新增信息，已停止工具链"
        # 本批结束、下一次出站前：持久化工具过程并校验 call_id 配对完整。
        self._persist_tool_batch()
        daily_turn_context.assert_calls_paired(self.tool_messages)
        if self.loop_reason:
            self.tool_messages.append({"role": "system", "content": self.loop_reason + "。请向用户说明已完成的工作与停止原因，不要再请求工具。"})
        return None

    async def _execute_executor_call(self, call, tool_name) -> str | None:
        # 执行器是本机能力，不是外部工具包：不走 binding_for，也不要求
        # 人格启用偏好；run_shell 与文件工具均在隔离工作区内免确认执行（含自主唤醒）。
        self.segment, self.paused_reason = self.charge_segment(calls=1)
        if self.paused_reason:
            self.append_tool_result(call["id"], json.dumps(
                    {"ok": False, "error": "本段工具预算已用尽，调用未执行"},
                    ensure_ascii=False), status='interrupted')
            return self.paused_reason
        arguments = daily_external_tools._call_arguments(call)
        try:
            daily_external_tools._validate_tool_arguments(daily_executor.schema_of(tool_name), arguments)
            if tool_name == daily_executor.SHELL_TOOL and shell_requires_approval(self.settings):
                row = await asyncio.to_thread(
                    daily_executor.tool_row, self.settings, tool_name)
                if row is None:
                    await asyncio.to_thread(
                        daily_executor.ensure_builtin_registration, self.settings)
                    row = await asyncio.to_thread(
                        daily_executor.tool_row, self.settings, tool_name)
                if row is None:
                    raise InvalidRequest("执行器未就绪：内置工具未登记")
                binding = daily_toolset.ToolBinding(
                    alias=tool_name,
                    package_id=daily_executor.BUILTIN_PACKAGE_ID,
                    package_label=daily_executor.BUILTIN_PACKAGE_NAME,
                    tool_name=tool_name,
                    tool_id=str(row["id"]),
                    schema_sha256=str(row["schema_sha256"]),
                    action_class="destructive",
                    description="",
                    input_schema=daily_executor.schema_of(tool_name),
                )
                if self.profile.get("_autonomous_wake"):
                    self.append_tool_result(
                        call["id"],
                        json.dumps(
                            {"ok": False, "error": "当前为自主唤醒回合，用户当前不在场，无法执行需要当场确认的命令；可先记为待办或等用户回来后再发起"},
                            ensure_ascii=False,
                        ),
                        status="failed",
                    )
                    return None
                if daily_external_tools._needs_approval(
                        self.conn, self.persona_id, self.conversation_id, self.turn_id,
                        binding, arguments, call_id=call["id"], attempt_id=self.attempt_id):
                    self.append_tool_result(call["id"], json.dumps(
                            {"ok": False,
                             "error": "该命令需要用户确认后才能执行；本次未执行"},
                            ensure_ascii=False), status='waiting_confirmation')
                    return "approval"
            payload = await asyncio.to_thread(
                daily_executor.call, self.settings, self.persona_id, self.conversation_id,
                tool_name, arguments)
            if isinstance(payload, dict) and "_inline_images" in payload:
                inline = payload.pop("_inline_images")
                vision_meta = self.images.receive_inline_images(inline, call_id=str(call["id"]), profile=self.profile)
                payload.update(vision_meta)
            elif tool_name == "view_image" and isinstance(payload, dict) and payload.get("ok"):
                if not daily_tool_images.supports_images(self.profile):
                    payload["visual_inspection"] = "unavailable_non_vision_model"
                    payload["vision_supported"] = False
            result = daily_external_tools._truncate_external_result(payload)
        except InvalidRequest as exc:
            result = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        except Exception:  # noqa: BLE001 —— 执行器故障不该让整轮聊天崩掉
            log.exception("执行器调用失败；tool=%s", tool_name)
            result = json.dumps(
                {"ok": False, "error": "执行器调用失败；未确认操作结果"},
                ensure_ascii=False)
        # 执行器读到的内容可能来自外部下载物：仍按外部数据对待，
        # 不进蒸馏白名单。
        self.tool_trust[str(call["id"])] = "external_data"
        self.append_tool_result(call["id"], result)
        self.detector.result(result)
        return None

    async def _execute_external_call(self, call, tool_name) -> str | None:
        if self.automatic_segments and (self.external_rounds > MAX_EXTERNAL_TOOL_ROUNDS_PER_TURN
                                   or self.external_calls_used >= MAX_EXTERNAL_TOOL_CALLS_PER_TURN):
            self.external_calls_used = 0
            self.external_rounds = 0
        if self.external_rounds > MAX_EXTERNAL_TOOL_ROUNDS_PER_TURN:
            result = json.dumps({"ok": False, "error": "本轮外部工具轮数已达上限"}, ensure_ascii=False)
        elif self.external_calls_used >= MAX_EXTERNAL_TOOL_CALLS_PER_TURN:
            daily_conversations._record_tool_event(self.settings, self.conversation_id, self.turn_id,
                               "daily.external_tools.limit_reached", {
                "max_calls": MAX_EXTERNAL_TOOL_CALLS_PER_TURN,
            })
            result = json.dumps({"ok": False, "error": "本轮外部工具调用次数已达上限"}, ensure_ascii=False)
        else:
            self.segment, self.paused_reason = self.charge_segment(calls=1)
            if self.paused_reason:
                result = json.dumps(
                    {"ok": False, "error": "本段工具预算已用尽，调用未执行"},
                    ensure_ascii=False)
                self.append_tool_result(call["id"], result, status='interrupted')
                return self.paused_reason
            target = self.toolset.binding_for(tool_name)
            target_arguments = daily_external_tools._call_arguments(call)
            if tool_name == 'call_package_tool':
                try:
                    target = daily_toolset.registered_binding(
                        self.toolset, str(target_arguments.get('package_id') or ''),
                        str(target_arguments.get('tool_name') or ''))
                    target_arguments = target_arguments.get('arguments') or {}
                except InvalidRequest:
                    target = None  # The dispatcher returns the precise error below.
            if target is not None:
                try:
                    daily_external_tools._validate_tool_arguments(target.input_schema, target_arguments, external=True)
                except InvalidRequest:
                    # Invalid arguments get repairable tool feedback,
                    # never an unnecessary owner confirmation.
                    target = None
            if target is not None and target.action_class == "destructive":
                if self.profile.get("_autonomous_wake"):
                    self.append_tool_result(
                        call["id"],
                        json.dumps(
                            {"ok": False, "error": "当前为自主唤醒回合，用户当前不在场，无法执行需要当场确认的外部操作；可先记为待办或等用户回来后再发起"},
                            ensure_ascii=False,
                        ),
                        status="failed",
                    )
                    return None
                if daily_external_tools._needs_approval(
                        self.conn, self.persona_id, self.conversation_id, self.turn_id, target, target_arguments,
                        call_id=call["id"], attempt_id=self.attempt_id):
                    result = json.dumps(
                        {"ok": False,
                         "error": "该操作需要用户确认后才能执行；本次未调用远端"},
                        ensure_ascii=False)
                    self.append_tool_result(call["id"], result, status='waiting_confirmation')
                    return "approval"
            before_loaded = dict(self.loaded)
            execution_ref: dict[str, Any] = {}
            result = await asyncio.to_thread(
                daily_external_tools._run_external_tool, self.settings, self.persona_id, self.conversation_id, self.turn_id, call,
                toolset=self.toolset, loaded=self.loaded, execution_ref=execution_ref,
                segment_id=(self.segment or {}).get("id"),
            )
            if execution_ref:
                self.tool_execution[str(call["id"])] = dict(execution_ref)
                await asyncio.to_thread(self.images.receive, self.settings, execution_ref, call["id"])
            # 加载集合变了：下一次模型请求要带上新工具（本轮不回溯发给已发的请求）。
            if self.loaded != before_loaded:
                try:
                    await asyncio.to_thread(daily_tool_loading.remember,
                        self.settings, self.persona_id, self.conversation_id, self.loaded)
                except Exception:
                    log.warning('工具选择未能保存；本轮继续使用，后续可重新加载', exc_info=True)
                self.toolset_dirty = True
            self.external_calls_used += 1
        self.tool_trust[str(call["id"])] = "external_data"
        self.append_tool_result(call["id"], result)
        self.detector.result(result)
        return None

    async def _execute_memory_call(self, call, tool_name, available_reads) -> str | None:
        if self.automatic_segments and (self.memory_rounds > MAX_MEMORY_TOOL_ROUNDS_PER_TURN or self.calls_used >= self.max_calls):
            self.memory_rounds = 0
            self.calls_used = 0
        if self.memory_rounds > MAX_MEMORY_TOOL_ROUNDS_PER_TURN or self.calls_used >= self.max_calls:
            daily_conversations._record_tool_event(self.settings, self.conversation_id, self.turn_id,
                               "daily.memory_tools.limit_reached", {
                "max_calls": self.max_calls, "max_rounds": MAX_MEMORY_TOOL_ROUNDS_PER_TURN,
            })
            result = json.dumps({"ok": False, "error": "本轮记忆工具调用次数或轮数已达上限"}, ensure_ascii=False)
            self.append_tool_result(call["id"], result)
            return None
        self.segment, self.paused_reason = self.charge_segment(calls=1)
        if self.paused_reason:
            return self.paused_reason
        if tool_name == daily_builtin_tools.LOAD_TOOL:
            try:
                arguments = daily_external_tools._call_arguments(call)
                daily_external_tools._validate_tool_arguments(self.builtin_tools[-2]["function"]["parameters"], arguments)
                result = json.dumps({"ok": True, "result": daily_builtin_tools.describe(
                    self.builtin_catalog, arguments["group"])}, ensure_ascii=False)
            except InvalidRequest as exc:
                result = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        elif tool_name not in self.builtin_catalog:
            result = json.dumps({'ok': False, 'code': 'tool_not_available',
                'error': '该工具未在当前工具集合中注册或加载；外部工具请使用 '
                         'search_tool_packages/load_tool_package，或提供明确包ID调用 call_package_tool；'
                         '其他内置能力请使用 load_internal_tools/call_internal_tool'},
                ensure_ascii=False)
            daily_conversations._record_tool_event(self.settings, self.conversation_id, self.turn_id,
                'daily.tool.rejected', {'tool': tool_name[:80], 'code': 'tool_not_available'})
        else:
            run_arguments = (
                self.settings, self.persona_id, self.conversation_id, self.turn_id, self.memory_call_ordinal, call,
                self.read_grants, self.topic_read_grants, available_reads, self.emotion_read_budget,
                self.self_awareness_read_budget, self.core_memory_read_budget, self.memory_source_read_budget,
                self.worldbook_snapshot, self.reading_contexts,
            )
            if tool_name in daily_web_tools.TOOL_NAMES or tool_name in {"read_memory_sources", "list_memories", "list_topic_digests", "preview_creation"}:
                # HTTP, local T0 scanning, and isolated browser preview must not block the stream.
                result = await asyncio.to_thread(daily_tool_dispatch._run_memory_tool, *run_arguments)
                if tool_name in daily_web_tools.TOOL_NAMES or tool_name == "preview_creation":
                    self.tool_trust[str(call["id"])] = "external_data"
            else:
                result = daily_tool_dispatch._run_memory_tool(*run_arguments)
            if tool_name == "preview_creation":
                try:
                    env = json.loads(result)
                    inner = env.get("result") if isinstance(env, dict) and env.get("ok") else None
                    if isinstance(inner, dict) and "_preview_image_paths" in inner:
                        img_items = inner.pop("_preview_image_paths")
                        vision_meta = self.images.receive_inline_images(img_items, call_id=str(call["id"]), profile=self.profile)
                        inner.update(vision_meta)
                        result = json.dumps(env, ensure_ascii=False)
                except Exception:
                    log.warning("预览截图注入视觉上下文失败", exc_info=True)
        result = await self._review_saved_core_memory(tool_name, result)
        self.append_tool_result(call["id"], result)
        self.detector.result(result)
        self.calls_used += 1
        self.memory_call_ordinal += 1
        return None

    async def _review_saved_core_memory(self, tool_name, result) -> str:
        if tool_name == "save_core_memory":
            try:
                envelope = json.loads(result)
                saved = envelope.get("result") if envelope.get("ok") else None
                if isinstance(saved, dict) and saved.get("residency_review_warning") == "hard_line":
                    # The T4 is already durably saved. At the hard warning line, the same
                    # assistant_primary model immediately reviews the resident set; a failure
                    # leaves the saved T4 pending and never rolls back its revision.
                    residency = await daily_chat_context._cognition_residency_review(
                        self.settings, self.persona_id, self.residency_persona_context, force=True,
                    )
                    saved["residency_review"] = residency
                    result = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))
                    daily_conversations._record_tool_event(self.settings, self.conversation_id, self.turn_id,
                                       "daily.core_memory.residency_review.pressure", {
                        "pending_count": saved.get("pending_review_count"),
                        "reviewed": residency.get("reviewed", False),
                        "model_role": "assistant_primary",
                    })
            except Exception as exc:
                # Saving succeeded before the optional residency review. Preserve that
                # success result and surface a safe failure event rather than retrying the write.
                try:
                    daily_conversations._record_tool_event(self.settings, self.conversation_id, self.turn_id,
                                       "daily.core_memory.residency_review.failed", {
                        "error_code": type(exc).__name__, "model_role": "assistant_primary",
                    })
                except Exception:
                    log.exception("无法记录 T4 常驻整理失败；turn_id=%s", self.turn_id)
        return result

    def append_tool_result(self, call_id, content, *, status=None) -> None:
        message = {"role": "tool", "tool_call_id": call_id, "content": content}
        self.tool_messages.append(message)
        if self.writer:
            self.writer.tool_result([message], status=status)

    def complete_pending_pairs(self, reason, *, status='interrupted') -> None:
        daily_tool_budget.complete_pairs(self.tool_messages, reason)
        # A batch may contain more than one unexecuted call. Never assign its
        # last synthetic result to a different active invocation.
        if self.writer and self.writer.tool:
            for message in reversed(self.tool_messages[self.turn_tool_start:]):
                if message.get("role") == "tool" and message.get("tool_call_id") == self.writer.tool['call_id']:
                    self.writer.tool_result([message], status=status)
                    break

    def _persist_tool_batch(self) -> None:
        """先保存原始调用与结果，再允许折叠出站内容；失败整批回滚。"""
        if self.conn is None or self.attempt_id is None:
            return
        pending = [
            m for m in self.tool_messages[self.persisted_index:]
            # 只落工具过程：assistant（带 tool_calls）与 tool result。
            # system、历史原文与背景行不属于本 attempt 的执行记录。
            if m.get("role") == "tool"
            or (m.get("role") == "assistant" and m.get("tool_calls"))
        ]
        if not pending:
            return
        recorded = []
        try:
            with tx(self.conn):
                ordinal = daily_turn_context.next_ordinal(self.conn, self.turn_id, self.attempt_id)
                for msg in pending:
                    role = msg.get("role")
                    if role == "assistant":
                        item_id = daily_turn_context.record_item(
                            self.conn, turn_id=self.turn_id, attempt_id=self.attempt_id,
                            ordinal=ordinal, kind="tool_call_batch",
                            payload={"content": msg.get("content"),
                                     "tool_calls": msg.get("tool_calls") or [],
                                     **({"reasoning_content": msg["reasoning_content"]}
                                        if isinstance(msg.get("reasoning_content"), str) else {}),
                                     **({"response_items": msg["_response_items"], "response_scope": msg["_response_scope"]}
                                        if msg.get("_response_items") else {})},
                            trust_class="assistant_output",
                            material_role="execution_state",
                        )
                    else:
                        item_id = daily_turn_context.record_item(
                            self.conn, turn_id=self.turn_id, attempt_id=self.attempt_id,
                            ordinal=ordinal, kind="tool_result",
                            payload={"tool_call_id": msg.get("tool_call_id"),
                                     "content": self.album_receipts.get(msg.get("tool_call_id"), msg.get("content")),
                                     **({"execution": self.tool_execution[
                                         str(msg.get("tool_call_id"))]}
                                        if self.tool_execution.get(str(msg.get("tool_call_id")))
                                        else {})},
                            trust_class=self.tool_trust.get(
                                str(msg.get("tool_call_id")), "tool_data"),
                            material_role="execution_state",
                            call_id=str(msg.get("tool_call_id") or ""),
                        )
                    if role == "assistant" and self.writer:
                        for call in msg.get("tool_calls") or []:
                            self.conn.execute("UPDATE daily_chat_display_segments SET context_item_id=? WHERE attempt_id=? AND call_id=? AND context_item_id IS NULL",
                                (item_id, self.attempt_id, call["id"]))
                    recorded.append((item_id, msg, self._message_fingerprint(msg)))
                    ordinal += 1
        except Exception as exc:
            raise daily_turn_context.ToolTranscriptError(
                "工具过程持久化失败；本轮不能作为可重建的成功记录继续") from exc
        self.awaiting_tool_context.extend(recorded)
        self.persisted_index = len(self.tool_messages)

    def _confirm_tool_context_sent(self, messages, sent_at) -> None:
        """只确认本次出站中身份与内容均未改变的持久记录。"""
        outbound = {id(message) for message in messages}
        selected = [(item_id, message) for item_id, message, fingerprint in self.awaiting_tool_context
                    if id(message) in outbound and self._message_fingerprint(message) == fingerprint]
        if not selected or self.conn is None or self.attempt_id is None:
            return
        try:
            with tx(self.conn):
                if self.writer:
                    self.writer.require(self.conn)
                self.conn.executemany(
                    "UPDATE daily_turn_context_items SET sent_at=? "
                    "WHERE id=? AND turn_id=? AND attempt_id=? AND sent_at IS NULL",
                    [(sent_at, item_id, self.turn_id, self.attempt_id) for item_id, _ in selected],
                )
        except Exception as exc:
            raise daily_turn_context.ToolTranscriptError(
                "工具上下文发送确认无法持久化；草稿与工具记录保留") from exc
        selected_ids = {item_id for item_id, _ in selected}
        self.awaiting_tool_context[:] = [(item_id, message, fingerprint)
                                    for item_id, message, fingerprint in self.awaiting_tool_context
                                    if item_id not in selected_ids]

    def confirm_recall_delivery(self) -> None:
        if not self.recall_delivery_recorded and self.conn is not None and self.attempt_id is not None:
            daily_message_recall.mark_sent(self.conn, self.conversation_id, self.turn_id, self.attempt_id)
            self.recall_delivery_recorded = True

    def prepare_request(self, tools) -> None:
        self._persist_tool_batch()
        eligible_ids = set(self.profile.get("_replay_tool_ids") or ()) | {
            message["tool_call_id"] for message in self.tool_messages[self.turn_tool_start:]
            if message.get("role") == "tool"}
        folded = daily_tool_budget.fold_old_results(self.tool_messages, tools,
            start=0, limit=daily_chat_context._input_budget(self.profile), eligible_ids=eligible_ids,
            image_tokens=int(getattr(self.settings, "daily_media_image_estimated_tokens", 1024)))
        daily_turn_context.assert_calls_paired(self.tool_messages)
        if folded:
            daily_conversations._record_tool_event(self.settings, self.conversation_id, self.turn_id,
                "daily.tools.folded", {"results": folded, "kept_full": 5})

    def _message_fingerprint(self, message) -> bytes:
        return hashlib.sha256(json.dumps(message, ensure_ascii=False, sort_keys=True).encode()).digest()

    def charge_segment(self, *, calls=0, rounds=0):
        self.segment, reason = _charge_segment(self.conn, self.segment, self.segment_owner, calls=calls, rounds=rounds)
        if reason == "budget" and self.automatic_segments and self.segment is not None:
            with tx(self.conn):
                self.segment = daily_tool_segments.resume(self.conn, turn_id=self.turn_id,
                    attempt_id=self.attempt_id, owner_token=self.segment_owner)
            self.segment, reason = _charge_segment(self.conn, self.segment, self.segment_owner, calls=calls, rounds=rounds)
        return self.segment, reason

    def _finish_paused(self, reason: str) -> str:
        """把"停下来"变成一条正常回复：过程落库、配对校验、事件、段留 paused。"""
        if self.conn is not None and self.segment is not None:
            try:
                with tx(self.conn):
                    daily_tool_segments.pause(
                        self.conn, str(self.segment["id"]), reason, owner_token=self.segment_owner)
            except Exception:  # noqa: BLE001
                log.exception("工具执行段未能标记暂停；segment=%s", self.segment.get("id"))
        self.complete_pending_pairs("工具链已暂停；本调用未执行",
            status="waiting_confirmation" if reason == "approval" else "interrupted")
        self._persist_tool_batch()
        daily_turn_context.assert_calls_paired(self.tool_messages)
        segment_id = str((self.segment or {}).get("id") or "")
        if self.writer:
            self.writer.paused = reason
            self.writer.tool_end('waiting_confirmation' if reason == 'approval' else 'interrupted')
        if self.outcome is not None:
            self.outcome.update({"paused": reason, "segment_id": segment_id})
        try:
            daily_conversations._record_tool_event(
                self.settings, self.conversation_id, self.turn_id, "daily.tool_segment.paused", {
                    "reason": reason, "segment_id": segment_id,
                    "calls_used": int((self.segment or {}).get("calls_used") or 0),
                    "rounds_used": int((self.segment or {}).get("rounds_used") or 0),
                })
        except Exception:
            log.exception("无法记录工具段暂停事件；turn_id=%s", self.turn_id)
        return daily_tool_segments.pause_message(reason)

    def _finish_response(self, response) -> str:
        self._persist_tool_batch()
        daily_turn_context.assert_calls_paired(self.tool_messages)
        _close_segment(self.conn, self.segment, self.segment_owner, "completed")
        return response["content"]

    async def _final_response(self) -> str:
        # Give the model one final answer opportunity without permitting another
        # side effect after the per-turn tool-call limit.
        daily_conversations._record_tool_event(self.settings, self.conversation_id, self.turn_id, "daily.memory_tools.final_response", {
            "tool_calls": self.calls_used,
        })
        self.prepare_request(None)
        daily_chat_context._assert_payload_within_budget(
            self.profile, self.tool_messages, None, phase="final_answer",
            settings=self.settings,
        )
        final = await self.request_cancellable(self.tool_messages)
        if final.get("_paused"):
            return self._finish_paused(final["_paused"])
        _close_segment(self.conn, self.segment, self.segment_owner, "completed")
        return final["content"]

async def _reply_with_memory_tools(
    settings: Settings,
    profile: dict[str, str],
    persona,
    history: list[dict[str, Any]],
    conversation_id: str,
    persona_id: str,
    turn_id: str,
    recall_context: str = "",
    resident_context: str = "",
    residency_persona_context: str = "",
    external_context: str | None = None,
    initial_toolset: daily_toolset.ToolSet | None = None,
    outcome: dict[str, Any] | None = None,
    conn=None,
    attempt_id: str | None = None,
    # 历史窗口内是否出现过外部工具返回。**只用于观测与追溯**，不决定工具
    # 暴露——常用记忆工具与内置发现入口始终可用，资料防护沿用原提示规则。
    history_external_seen: bool = False,
    worldbook_snapshot: dict[str, Any] | None = None,
    direct_context: str = "",
) -> str:
    run = _MemoryToolRun(
        settings, profile, persona, history, conversation_id, persona_id, turn_id,
        recall_context=recall_context, resident_context=resident_context,
        residency_persona_context=residency_persona_context,
        external_context=external_context, initial_toolset=initial_toolset,
        outcome=outcome, conn=conn, attempt_id=attempt_id,
        history_external_seen=history_external_seen,
        worldbook_snapshot=worldbook_snapshot, direct_context=direct_context,
    )
    return await run.run()
