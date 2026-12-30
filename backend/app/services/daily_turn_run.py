"""单次发送编排、回合与attempt收尾、完成读取及恢复。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from typing import Any
from . import daily_persona_activity as activity_gate
from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, InvalidRequest, NotFound, ServiceUnavailable, UpstreamFailure
from ..ids import new_id
from ..model_profiles import get_chat_profile
from .. import chatgpt_auth
from . import daily_chat_stream, daily_message_actions as actions
from . import daily_model_io
from . import daily_conversations
from . import daily_context
from . import daily_message_recall
from . import daily_recall_engine
from .daily_recall_shared import atomic_dedup_key
from . import daily_assets
from . import daily_private_letters
from . import daily_worldbook
from . import daily_distillation
from . import daily_tool_definitions
from . import daily_turn_context
from . import daily_chat_context
from . import daily_external_tools
from . import daily_tool_images, daily_tool_loop


log = logging.getLogger("aevora.daily")


class _SendTurnRun:
    """单次发送的局部状态；连接由入口在当前线程建立、使用并最终关闭。

    这里只拆职责，不调整原事务、上下文顺序、重试或异常分类。
    """

    def __init__(
        self,
        settings: Settings, conversation_id: str, content: str, idempotency_key: str,
        *, skip_distillation_check: bool = False, asset_ids: list[str] | None = None,
        topic_ids: list[str] | None = None,
        resume_approval_id: str | None = None,
        wake_meta: dict[str, Any] | None = None,
    ) -> None:
        self.quote = self.operation = None
        self.settings = settings
        self.conversation_id = conversation_id
        self.content = content
        self.idempotency_key = idempotency_key
        self.skip_distillation_check = skip_distillation_check
        self.asset_ids = asset_ids
        self.topic_ids = topic_ids
        self.resume_approval_id = resume_approval_id
        self.wake_meta = dict(wake_meta) if wake_meta else None
        self.wake_context = ''
        self.resume_call = None
        self.resume_reasoning = None
        self.writer = daily_chat_stream.current()
        self.content = self.content.strip()
        self.asset_ids = list(dict.fromkeys(self.asset_ids or []))
        # @主题：去重保序、上限 5；空列表视为未选择。选择随回合持久化，
        # 重试沿用同一选择并重新解析当前有效版本（§7.3）。
        self.topic_ids = list(dict.fromkeys(
            str(t).strip() for t in (self.topic_ids or []) if str(t).strip()))
        if len(self.topic_ids) > 5:
            raise InvalidRequest("一条消息最多引用 5 个主题")
        if len(self.asset_ids) > daily_assets.MAX_TURN_ASSETS:
            raise InvalidRequest(f"一条消息最多带 {daily_assets.MAX_TURN_ASSETS} 个附件")
        if not self.content and not self.asset_ids:
            raise InvalidRequest("消息内容不能为空：文字与附件至少要有一个")

    async def run(self) -> dict[str, Any]:
        """事务内校验／建档，事务外准备与请求，可靠保存后返回；异常按原阶段收尾。"""
        with tx(self.conn):
            replay = self._validate_request()
            if replay is not None:
                return replay
            self._establish_turn()
            self._snapshot_history()
        if self.writer:
            self.writer.accepted_now()
        await self._prepare_context()
        self._persist_background()
        self._assemble_memory_reference()
        try:
            await self._request_reply()
        except daily_turn_context.ToolTranscriptError:
            self._handle_tool_transcript_failure()
        except (daily_chat_context.ContextBudgetExceeded, daily_distillation.DistillationRequired) as budget_error:
            self._handle_budget_failure(budget_error)
        except Exception as error:
            self._handle_provider_failure(error)
        return self._save_reply()

    def _validate_assets_and_digest(self) -> None:
        """按有序附件身份算摘要；纯文字沿用 sha256(content)。"""
        if self.asset_ids:
            self.checked = []
            for asset_id in self.asset_ids:
                row = self.conn.execute("SELECT * FROM daily_assets WHERE id=?", (asset_id,)).fetchone()
                if row is None:
                    raise InvalidRequest(f"附件不存在：{asset_id}")
                if row["conversation_id"] != self.conversation_id:
                    raise InvalidRequest(f"附件属于其他会话，不能跨会话发送：{asset_id}")
                if row["status"] != "ready":
                    raise InvalidRequest(f"附件尚未就绪：{asset_id}")
                self.checked.append(row)
            digest_input = "v1-assets\x00" + self.content + "\x00" + "\n".join(
                f"{row['id']}:{row['sha256']}" for row in self.checked
            )
            self.request_digest = hashlib.sha256(digest_input.encode("utf-8")).hexdigest()
        else:
            self.checked = []
            self.request_digest = hashlib.sha256(self.content.encode("utf-8")).hexdigest()

    def _validate_prior_topics(self) -> None:
        if self.prior is not None:
            # 主题选择参与请求身份（补充审计 9235cab P2）：同键更换
            # 主题会改变实际注入的背景，静默重放旧答案等于无视用户的
            # 新选择；失败重试路径也不能再拿 prior 的旧选择覆盖新传
            # 主题。只比对规范化主题 ID（有序、去重、去空白）——主题
            # 自动换版（revision 更新）不破坏幂等回放；旧纯文字请求与
            # 空主题列表行为不变。已完成旧请求照常回放。
            try:
                prior_topics = (
                    list(dict.fromkeys(
                        str(t).strip()
                        for t in (json.loads(self.prior["topic_ids"]) or [])
                        if str(t).strip()))
                    if self.prior["topic_ids"] else []
                )
            except (TypeError, ValueError):
                prior_topics = []
            if prior_topics != self.topic_ids:
                raise Conflict(
                    "相同幂等标识不能用于不同的主题选择；"
                    "请保持原主题选择，或更换请求标识后重新发送")

    def _check_distillation_gate(self) -> None:
        if not self.skip_distillation_check and self.distillation_mode == daily_distillation.MODE_RETAIN:
            # 聊天提交前的整理触发检查：触发则拒绝建 turn，零写入，
            # 由前端先完成蒸馏再重发（同幂等键）。
            state = daily_distillation.pending_state(
                self.conn, self.conversation_id,
                daily_distillation.resolve_retain_count(self.conversation),
            )
            if state.get("blocked") or state.get("count_triggered"):
                raise daily_distillation.DistillationRequired(
                    "已积累足够的未整理对话，需要先蒸馏成记忆再继续；"
                    "你的消息尚未提交，整理完成后会自动重新发送",
                    detail={
                        "pending_messages": state["pending_messages"],
                        "pending_chars": state["pending_chars"],
                        "retain_count": state["retain_count"],
                        # 兜底生效时把原因透出：保留端自身顶到阻塞线，
                        # 已临时少保留完整回合（前置修正 v2 C）。
                        "retain_compressed": state.get("retain_compressed"),
                    },
                )

    def _validate_request(self) -> dict[str, Any] | None:
        """同一写事务核验会话、幂等、整理资格和并发限制；完成请求直接重放。"""
        self.conversation = self.conn.execute("SELECT * FROM daily_conversations WHERE id=? AND archived_at IS NULL", (self.conversation_id,)).fetchone()
        if self.conversation is None:
            raise NotFound("会话不存在或已归档")
        activity_gate.register_tx(self.activity_stack, self.conn, self.settings, self.conversation["persona_id"], "chat")
        if (self.conversation["distill_status"] == "running"
                and daily_distillation.resolve_mode(self.conversation) == "retain"):
            # 蒸馏锁仍在租约内：同会话写入必须等待，其他会话不受影响。
            now_check = utcnow_iso()
            if (self.conversation["distill_expires_at"] or "") > now_check:
                raise Conflict(
                    "该会话正在整理记忆；请等待本次整理结束后再发送",
                    detail={"code_hint": "distillation_in_progress"},
                )
        self.prior = self.conn.execute(
            "SELECT * FROM daily_turns WHERE conversation_id=? AND idempotency_key=?",
            (self.conversation_id, self.idempotency_key),
        ).fetchone()
        if self.operation:
            replay_id = actions.begin(self)
            if replay_id:
                return _completed_result(self.conn, replay_id)
            self.distillation_mode = daily_distillation.resolve_mode(self.conversation)
            return None
        if self.conn.execute("SELECT 1 FROM daily_message_actions WHERE conversation_id=? AND request_id=?",
                             (self.conversation_id, self.idempotency_key)).fetchone():
            raise Conflict("请求已用于消息操作")
        if self.prior and self.conn.execute("SELECT 1 FROM daily_hidden_messages WHERE turn_id=?",
                                           (self.prior["id"],)).fetchone():
            raise Conflict("原消息已删除")
        if self.quote:
            actions.target(self.conn, self.conversation_id, self.quote)
            self.request_digest = actions.digest([self.request_digest, self.quote])
        self._validate_prior_topics()
        if self.resume_approval_id:
            from . import daily_approval_resume
            if self.prior is None:
                raise Conflict("原回合不存在")
            frozen = daily_approval_resume.validate(self.conn, self.prior, self.resume_approval_id)
            # 重放的 assistant 消息必须带原批次的 reasoning_content，否则
            # DeepSeek thinking 模式按契约拒绝（缺键 400，2026-12-10 实测）。
            self.resume_reasoning = daily_approval_resume.frozen_reasoning(
                self.conn, self.prior["id"], frozen)
            self.resume_call = {"id": "resume_" + self.resume_approval_id, "type": "function",
                                "function": {"name": "run_shell", "arguments": json.dumps(frozen['arguments'], ensure_ascii=False)}}
        if self.prior is not None and self.prior["status"] == "completed" and not self.resume_approval_id:
            if self.prior["request_digest"] != self.request_digest:
                raise Conflict("相同幂等标识不能用于不同消息内容")
            return _completed_result(self.conn, self.prior["id"])
        if self.prior is not None and self.prior["status"] == "pending":
            raise Conflict("该请求仍在处理中；请稍后用相同请求标识重试")
        if self.prior is not None and self.prior["request_digest"] != self.request_digest:
            raise Conflict("相同幂等标识不能用于不同消息内容")
        # 只有现有模式在发送前拦截。空闲/手动模式不挡聊天：前者由后台
        # 按空闲资格整理，后者等用户点按钮；拿条数把消息顶回去等于把
        # "手动模式"变成"每条都强制整理"。
        self.distillation_mode = daily_distillation.resolve_mode(self.conversation)
        self._check_distillation_gate()
        active = self.conn.execute(
            "SELECT id FROM daily_turns WHERE conversation_id=? AND status='pending'",
            (self.conversation_id,),
        ).fetchone()
        if active is not None:
            raise Conflict("该会话已有一轮请求处理中")
        return None

    def _create_turn(self) -> None:
        """原文、attempt、附件绑定与开始事件留在调用者写事务。"""
        self.turn_id, self.user_id, now = new_id("turn"), new_id("message"), utcnow_iso()
        turn_seq = int(self.conn.execute(
            "SELECT COALESCE(MAX(seq),0)+1 FROM daily_turns WHERE conversation_id=?",
            (self.conversation_id,),
        ).fetchone()[0])
        turn_kind = ("cognition_introspect" if isinstance(self.wake_meta, dict) and self.wake_meta.get("turn_kind") == "cognition_introspect" else ("autonomous_wake" if self.wake_meta else "user"))
        wake_json = json.dumps(self.wake_meta, ensure_ascii=False) if self.wake_meta else None
        self.conn.execute(
            "INSERT INTO daily_turns (id,conversation_id,idempotency_key,request_digest,status,seq,user_message_id,topic_ids,turn_kind,wake_meta_json,created_at,updated_at) "
            "VALUES (?,?,?,?,'pending',?,?,?,?,?,?,?)", (self.turn_id, self.conversation_id, self.idempotency_key, self.request_digest, turn_seq, self.user_id, json.dumps(self.topic_ids) if self.topic_ids else None, turn_kind, wake_json, now, now),
        )
        self.attempt_id = new_id("attempt")
        self.conn.execute(
            "INSERT INTO daily_turn_attempts (id,turn_id,attempt_no,status,context_schema_version,created_at) "
            "VALUES (?,?,1,'running','1',?)", (self.attempt_id, self.turn_id, now),
        )
        self.conn.execute(
            "INSERT INTO daily_source_messages (id,conversation_id,turn_id,content,created_at) VALUES (?,?,?,?,?)",
            (self.user_id, self.conversation_id, self.turn_id, self.content, now),
        )
        from .daily_user_profile_store import enqueue_message
        enqueue_message(self.conn, self.user_id)
        # 附件绑定与消息同一事务；跨会话/未就绪在这里被拒绝并整体回滚。
        if self.asset_ids:
            daily_assets.bind_message_assets(
                self.conn, turn_id=self.turn_id, source_message_id=self.user_id,
                assistant_message_id=None, asset_ids=self.asset_ids,
                purpose="user_attachment", persona_id=self.conversation["persona_id"],
                conversation_id=self.conversation_id,
            )
        if not self.conversation["title"]:
            fallback = self.content[:60] or next(
                (row["original_filename"] for row in self.checked if row["original_filename"]),
                "（附件消息）",
            )
            self.conn.execute("UPDATE daily_conversations SET title=?,updated_at=? WHERE id=?", (fallback, now, self.conversation_id))
        else:
            self.conn.execute("UPDATE daily_conversations SET updated_at=? WHERE id=?", (now, self.conversation_id))
        # 新消息被接受 → 本轮空闲资格作废；等这轮回复与工具全部
        # 结束再重新起算（见 turn completed / failed 两处）。
        daily_distillation.clear_idle_anchor(self.conn, self.conversation_id)
        daily_conversations._event(self.conn, self.conversation_id, self.turn_id, "daily.message.archived", {"message_id": self.user_id, "role": "user"})

    def _retry_turn(self) -> None:
        """沿用原文和主题身份，只新建 attempt，不重复保存用户消息。"""
        self.turn_id = self.prior["id"]
        now = utcnow_iso()
        self.conn.execute(
            "UPDATE daily_turns SET status='pending',attempt_count=attempt_count+1,error_code=NULL,updated_at=? WHERE id=?",
            (now, self.turn_id),
        )
        self.attempt_id = new_id("attempt")
        self.conn.execute(
            "INSERT INTO daily_turn_attempts (id,turn_id,attempt_no,status,context_schema_version,created_at) "
            "VALUES (?,?,?,'running','1',?)", (self.attempt_id, self.turn_id, self.prior["attempt_count"] + 1, now),
        )
        self.user_id = self.prior["user_message_id"]
        # 重试沿用回合持久化的 @主题选择；当前有效版本在事务外
        # 重新解析（换版不破坏用户请求幂等，§7.3）。
        try:
            self.topic_ids = list(dict.fromkeys(
                json.loads(self.prior["topic_ids"]))) if self.prior["topic_ids"] else []
        except (TypeError, ValueError):
            self.topic_ids = []
        daily_distillation.clear_idle_anchor(self.conn, self.conversation_id)
        daily_conversations._event(self.conn, self.conversation_id, self.turn_id, "daily.turn.retry_started", {"attempt": self.prior["attempt_count"] + 1})

    def _establish_turn(self) -> None:
        if self.prior is None:
            self._create_turn()
            if self.quote:
                self.conn.execute("INSERT INTO daily_message_quotes VALUES(?,?,?,?)",
                    (self.turn_id, self.quote["id"], self.quote["role"], self.quote["fingerprint"]))
        else:
            topics = self.topic_ids
            self._retry_turn()
            if self.operation:
                self.topic_ids = topics
                self.conn.execute("INSERT INTO daily_message_actions VALUES(?,?,?,?,?)",
                    (self.conversation_id, self.idempotency_key, self.operation_digest,
                     self.operation["action"], self.attempt_id))
        if self.resume_approval_id:
            claimed = self.conn.execute(
                "UPDATE daily_tool_approvals SET resumed_attempt_id=? WHERE id=? AND resumed_attempt_id IS NULL AND status='approved'",
                (self.attempt_id, self.resume_approval_id))
            if claimed.rowcount != 1:
                raise Conflict("该确认已经启动过执行")
        if self.writer:
            self.writer.bind(self.conn, self.conversation_id, self.turn_id, self.attempt_id)

    def _snapshot_history(self) -> None:
        """与用户原文／attempt 同事务固定世界书快照和历史，不派发模型或工具。"""
        self.persona = self.conn.execute("SELECT * FROM daily_personas WHERE id=?", (self.conversation["persona_id"],)).fetchone()
        # 聊天上下文按会话维护：全部未蒸馏原文（不再用固定 LIMIT 40 截断）。
        # 当前用户消息刚插入，自然处于未蒸馏原文末尾。
        self.context_state = daily_distillation.pending_state(
            self.conn, self.conversation_id,
            daily_distillation.resolve_retain_count(self.conversation),
        )
        if self.operation:
            items = self.context_state["undistilled"]
            question = next((m for m in items if m["turn_id"] == self.turn_id and m["kind"] == "user"), None)
            if question is None:
                raise Conflict("原提问已离开当前上下文")
            question.update(content=self.content, selected_assets=self.asset_ids)
        if self.resume_approval_id or self.operation:
            self.context_state['undistilled'] = [item for item in self.context_state['undistilled']
                if not (item['turn_id'] == self.turn_id and item['kind'] == 'assistant')]
        # 历史重建（§六）：召回/主题背景随所属回合保留——从成功 attempt
        # 的上下文记录读回并拼回各自回合；工具 transcript 以合法配对重建，
        # 只重建消息不派发操作。旧回合无记录走纯文字兼容路径。失效来源
        # 不注入正文、保留 recovery 占位（§7.2）。
        from .daily_user_profile_store import snapshot as profile_snapshot
        self.shared_profile = profile_snapshot(self.conn)
        if self.shared_profile["context"]:
            daily_conversations._event(self.conn, self.conversation_id, self.turn_id,
                "daily.user_profile.injected", {k:v for k,v in self.shared_profile.items() if k != "context"})
        self.worldbook_snapshot = daily_worldbook.take_snapshot(self.conn, str(self.conversation["persona_id"]))
        self.history_spans: dict[str, tuple[int, int]] = {}
        self.history, self.history_visible_keys, stale_history = daily_context.build_history(
            self.conn, self.settings, str(self.conversation["persona_id"]),
            self.context_state["undistilled"], current_turn_id=self.turn_id, turn_spans=self.history_spans,
            worldbook_snapshot=self.worldbook_snapshot,
        )
        # 唤醒通知是当前回合唯一的"用户输入"，但 _timeline 刻意排除
        # autonomous_wake 的 user 原文（不进蒸馏材料）。副作用：唤醒请求
        # 以历史 assistant 收尾、没有任何当前输入——DeepSeek thinking 模式
        # 对这种续写形态强制要求回传 reasoning_content，直接 400
        # （2026-12-08 唤醒三连挂根因，快照取证 turn_e4ceffbc / turn_3c75276c；
        # 聊天请求始终以当前 user 消息收尾，因此同一历史不受影响）。
        # 这里把通知补回历史末尾：只进模型上下文，不回写时间线与蒸馏材料；
        # recall_context 注入点随"最后一条 user 消息"自然归位到通知之前。
        if self.wake_meta and self.content:
            self.history.append({"role": "user", "content": self.content})
        if stale_history:
            daily_conversations._event(self.conn, self.conversation_id, self.turn_id, "daily.context.sources_invalidated", {
                "count": len(stale_history),
                "keys": [
                    list(k) for item in stale_history
                    for k in item.get("payload", {}).get("keys", [])
                ][:20],
                # T0 原文快照没有段落键，只看 keys 会让"原文回捞被拦下"
                # 这件事在事件里查不到（审计 P1-1）。这里带上来源与原因。
                "sources": [
                    {
                        "source_kind": item.get("source_kind"),
                        "entity_id": item.get("entity_id"),
                        "revision_id": item.get("revision_id"),
                        "layer": (item.get("payload") or {}).get("layer"),
                        "reason": item.get("stale_reason"),
                    }
                    for item in stale_history
                ][:20],
            })
        daily_conversations._event(self.conn, self.conversation_id, self.turn_id, "daily.turn.started", {
            "user_message_id": self.user_id, "context_messages": len(self.history),
        })

    async def _prepare_context(self) -> None:
        """保持 T4、最新整理组、显式主题、工具指南、信封及召回的准备顺序。"""
        self.persona = self.worldbook_snapshot
        self.persona_id = str(self.conversation["persona_id"])
        # 人格认知层：唯一入口（常驻注入 + 按期评估），失败降级不阻断聊天。
        cognition = await daily_chat_context._persona_cognition(
            self.settings, self.persona_id, self.persona, self.conn, self.conversation_id, self.turn_id,
        )
        self.resident_context = cognition["resident_context"]
        self.residency_persona_context = cognition["residency_persona_context"]
        await self._prepare_direct_memories()
        self._resolve_explicit_topics()
        self._prepare_visible_keys()
        await self._prepare_recall()

    async def _prepare_direct_memories(self) -> None:
        """只直注最新有效整理的整组原子，完整请求仍受预算核验。"""
        self.injected_atomic_ids: list[str] = []
        self.direct_body_fingerprints: set[str] = set()
        atomic_parts: list[str] = []
        atomic_sel: dict[str, Any] = {"injected": [], "evicted_budget": [], "unindexed_blocked": []}
        atomic_budget = daily_chat_context._recall_max_tokens(
            self.settings, self.persona, self.history, self.shared_profile["context"],
            resident_context=self.resident_context, mode=self.distillation_mode,
        )
        atomic_sel = await asyncio.to_thread(
            daily_distillation.select_atomic_memories_for_injection,
            self.settings, self.conversation_id,
            hard_budget_tokens=atomic_budget,
        )
        if atomic_sel["evicted_budget"]:
            daily_conversations._event(self.conn, self.conversation_id, self.turn_id, "daily.context.atomic_evicted", {
                "atomic_ids": [i["atomic_memory_id"] for i in atomic_sel["evicted_budget"]],
                "budget_tokens": atomic_budget,
            })
        if atomic_sel["unindexed_blocked"]:
            daily_conversations._event(self.conn, self.conversation_id, self.turn_id, "daily.context.atomic_unindexed_blocked", {
                "atomic_ids": [i["atomic_memory_id"] for i in atomic_sel["unindexed_blocked"]],
            })
        if atomic_sel["injected"]:
            atomic_lines: list[str] = []
            for item in atomic_sel["injected"]:
                fp = atomic_dedup_key(
                    str(item.get("content") or ""),
                    domain_name=str(item.get("domain_name") or ""),
                    event_date=str(item.get("event_date") or ""),
                )
                if fp and fp in self.direct_body_fingerprints:
                    self.injected_atomic_ids.append(str(item["atomic_memory_id"]))
                    continue
                if fp:
                    self.direct_body_fingerprints.add(fp)
                self.injected_atomic_ids.append(str(item["atomic_memory_id"]))
                ev = f"{item['event_date']} · " if item.get("event_date") else ""
                atomic_lines.append(
                    f"[{ev}{item['domain_name']}] {item['content']}（记忆编号：{item['atomic_memory_id']}）"
                )
            if atomic_lines:
                atomic_parts.append("· 最近刚整理过的对话记忆：\n" + "\n".join(atomic_lines))
        atomic_context = "\n\n".join(atomic_parts)
        self.direct_context = ("【你记得的事情】\n" + atomic_context) if atomic_context else ""

    def _resolve_explicit_topics(self) -> None:
        """显式主题失效或越权按原路径失败，不静默降级。"""
        self.explicit_topics: list[daily_context.ExplicitTopic] = []
        if self.topic_ids:
            try:
                # 同步调用：内部用主线程的 conn；文件读一次性小 IO。
                self.explicit_topics = daily_context.resolve_explicit_topics(
                    self.conn, self.settings, self.persona_id, self.topic_ids,
                )
            except ValueError as exc:
                try:
                    with tx(self.conn):
                        actions.fail_turn(self.conn, self.turn_id, 'explicit_topic_invalid', utcnow_iso())
                        _finish_attempts(self.conn, self.turn_id, "failed", "explicit_topic_invalid")
                        daily_conversations._event(self.conn, self.conversation_id, self.turn_id, "daily.turn.failed", {
                            "code": "explicit_topic_invalid", "message": str(exc),
                        })
                except Exception:
                    log.exception("无法记录 explicit_topic_invalid 失败；turn_id=%s", self.turn_id)
                raise Conflict(str(exc)) from None

    def _prepare_visible_keys(self) -> None:
        self.visible_keys = daily_context.build_visible_keys(
            self.conn, self.settings, self.conversation_id, current_turn_id=self.turn_id,
            injected_atomic_memory_ids=self.injected_atomic_ids,
            undistilled_message_ids={
                item["message_id"] for item in self.context_state["undistilled"]
            },
        ) | self.history_visible_keys
        # §7.3：本轮再次选择已可见（同版全文）的主题时不重复注入正文，
        # 只记录引用归属；旧回合退出后新引用仍能继续保留。
        for topic in self.explicit_topics:
            if topic.passage_keys and topic.passage_keys <= self.visible_keys:
                topic.deduplicated = True
        for topic in self.explicit_topics:
            self.visible_keys |= topic.passage_keys

    async def _prepare_recall(self) -> None:
        """先预留确定的主题／信封／工具内容，再把剩余预算交给自动召回。"""
        self.toolset, self.external_context = await asyncio.to_thread(
            daily_external_tools._load_external_context, self.settings, self.conversation_id, self.turn_id, self.persona_id)
        from . import daily_album_tools, daily_wechat_notify
        self.album_tools = daily_album_tools.definitions(self.conn, self.persona_id, bool(self.wake_meta))
        self.wechat_tools = daily_wechat_notify.definitions(self.settings, self.persona_id)
        self.first_tools = daily_tool_definitions.resident_builtin_tools(self.settings) + self.toolset.as_list() + self.album_tools + self.wechat_tools
        # @主题正文是"已确定内容"：优先于新的自动召回（先预留本轮参考区，
        # 召回容量按剩余计算），装不下时预算检查会明确报错而非静默丢弃。
        self.topic_context = "\n\n".join(
            "· 她本轮明确提到的主题（topic_id=" + t.topic_id
            + "，revision=" + t.revision_id + "）：\n" + t.content
            for t in self.explicit_topics if not t.deduplicated
        )
        # 私密信箱元数据块（暗房信箱）：只有信封，没有正文；最多 3 封、整块
        # ≤600 tokens。它属于"已经确定要发的内容"，所以先算进已占用预算，
        # 再按剩余余量给自动召回——否则召回会把这点空间吃掉、块却已经成型。
        self.private_context = await asyncio.to_thread(
            daily_private_letters.build_context_block, self.settings, self.persona_id)
        self.wechat_context = await asyncio.to_thread(
            daily_wechat_notify.build_context_block, self.settings, self.persona_id)
        # 自动召回固定原子／摘要四路提名、RRF、精排与注入前版本复核。
        self.recall = await daily_recall_engine.prepare(
            self.settings, self.persona_id, self.conversation_id, self.turn_id, self.content, daily_model_io._request_model,
            attempt_id=self.attempt_id,
            turn_kind=(str(self.prior['turn_kind'] or 'user') if self.prior else ('cognition_introspect' if isinstance(self.wake_meta, dict) and self.wake_meta.get('turn_kind') == 'cognition_introspect' else ('autonomous_wake' if self.wake_meta else 'user'))),
            # 已直注的原子记忆本轮排除召回：未注入的旧记录仍可召回。
            exclude_atomic_ids=set(self.injected_atomic_ids) if self.injected_atomic_ids else None,
            exclude_body_fingerprints=self.direct_body_fingerprints or None,
            max_chars=daily_chat_context._recall_max_chars(
                self.settings, self.persona, self.history,
                # Reserve the same heading/system-message overhead even when
                # only the not-yet-selected automatic recall will fill it.
                "\n\n".join(part for part in (self.shared_profile["context"],
                    "【本轮记忆参考】\n" + "\n\n".join(part for part in (
                        self.topic_context, self.private_context, self.wechat_context) if part)) if part),
                external_tool_context=self.external_context,
                resident_context=self.resident_context,
                direct_context=self.direct_context,
                tools=self.first_tools,
                mode=self.distillation_mode,
            ),
            visible_keys=self.visible_keys,
            # 只做记录：面板要区分"最新组直注"与"召回后注入"。
            direct={"memory_ids": [],
                    "atomic_ids": list(self.injected_atomic_ids or ())},
        )

    def _record_explicit_topic(self, topic, ordinal) -> None:
        daily_turn_context.record_item(
            self.conn, turn_id=self.turn_id, attempt_id=self.attempt_id,
            ordinal=ordinal, kind="explicit_topic",
            payload={
                "topic_id": topic.topic_id, "title": topic.title,
                # 快照始终保留完整正文（审计 P2-5）：deduplicated
                # 只是"本轮不重复发送"的发送决策；若只存空正文，
                # 承载回合退出后正文会断层却仍被判定为可见。
                "content": topic.content,
                "deduplicated": topic.deduplicated,
                "keys": sorted(
                    [k[0], k[1], k[2], k[3]]
                    for k in topic.passage_keys
                ),
            },
            trust_class="recalled_background",
            material_role="memory_background",
            source_kind="topic_digest", entity_id=topic.topic_id,
            revision_id=topic.revision_id,
            sent_at=utcnow_iso(),
        )

    def _record_recalled_unit(self, unit, ordinal) -> str:
        src = unit.get("source") or {}
        keys = [[
            str(src.get("source_kind")), str(src.get("entity_id")),
            str(src.get("revision_id")), int(unit.get("paragraph_no") or 0),
        ]]
        if unit.get("dependency"):
            keys.append([
                str(src.get("source_kind")), str(src.get("entity_id")),
                str(src.get("revision_id")),
                int(unit["dependency"].get("paragraph_no") or 0),
            ])
        recall_record_id = daily_turn_context.record_item(
            self.conn, turn_id=self.turn_id, attempt_id=self.attempt_id,
            ordinal=ordinal, kind="recalled_memory",
            payload={
                "keys": keys,
                "content": unit.get("content"),
                "title": src.get("title"),
                "paragraph_no": unit.get("paragraph_no"),
                "dependency": unit.get("dependency"),
            },
            trust_class="recalled_background",
            material_role="memory_background",
            source_kind=str(src.get("source_kind") or "") or None,
            entity_id=str(src.get("entity_id") or "") or None,
            revision_id=str(src.get("revision_id") or "") or None,
            paragraph_no=unit.get("paragraph_no"),
            sent_at=utcnow_iso(),
        )
        return recall_record_id

    def _record_surface_block(self, block, ordinal) -> str:
        domain = str(block.get("domain_name") or "")
        event_date = str(block.get("event_date") or "")
        title = f"[{domain}]".strip()
        if event_date:
            title = f"{title} {event_date}".strip()
        # S1（2026-12-14）：浮现快照必须留下可见段落键。此前 keys 恒为空，
        # build_visible_keys 读不到历史证据，同一条原子在相邻轮重复注入。
        # 口径与 _passage_keys_for_atomic_memory / explicit_topic 一致：
        # [source_kind, entity_id, revision_id, paragraph_no]，对当时
        # 注入的正文确定性拆段；不塞进 _block()，避免污染上下文与预算。
        atomic_id = str(block.get("atomic_memory_id") or "")
        revision_id = str(block.get("revision_id") or "")
        passage_keys: list[list[Any]] = []
        if atomic_id and revision_id:
            from .daily_recall_index import split_passages
            passage_keys = sorted(
                ["atomic_memory", atomic_id, revision_id, int(p["paragraph_no"])]
                for p in split_passages(str(block.get("content") or ""))
            )
        surface_record_id = daily_turn_context.record_item(
            self.conn, turn_id=self.turn_id, attempt_id=self.attempt_id,
            ordinal=ordinal, kind="recalled_memory",
            payload={
                "layer": "surface",
                "keys": passage_keys,
                "content": block.get("content"),
                "title": title or "未命名记忆",
                "surfaced_by": block.get("surfaced_by"),
            },
            trust_class="recalled_background",
            material_role="memory_background",
            source_kind="atomic_memory",
            entity_id=str(block.get("atomic_memory_id") or "") or None,
            revision_id=str(block.get("revision_id") or "") or None,
            sent_at=utcnow_iso(),
        )
        return surface_record_id

    def _record_t0_item(self, item, ordinal) -> str:
        t0_record_id = daily_turn_context.record_item(
            self.conn, turn_id=self.turn_id, attempt_id=self.attempt_id,
            ordinal=ordinal, kind="recalled_memory",
            payload={
                "layer": "t0",
                "keys": [],
                "content": item.get("content"),
                "title": "原文回捞 · " + (
                    "用户原话" if str(item.get("role")) == "user" else "我的原话"),
                "message_id": item.get("message_id"),
                "role": item.get("role"),
                "created_at": item.get("created_at"),
            },
            trust_class="recalled_background",
            material_role="memory_background",
            source_kind="atomic_memory",
            entity_id=str(item.get("atomic_memory_id") or "") or None,
            revision_id=str(item.get("revision_id") or "") or None,
            sent_at=utcnow_iso(),
        )
        return t0_record_id

    def _persist_background(self) -> None:
        """所有背景行及召回清单在原同一事务保存；失败保留原来的释放与重试边界。"""
        try:
            with tx(self.conn):
                ordinal = daily_turn_context.next_ordinal(self.conn, self.turn_id, self.attempt_id)
                recall_record_ids: list[str] = []
                for topic in self.explicit_topics:
                    self._record_explicit_topic(topic, ordinal)
                    ordinal += 1
                for unit in self.recall.get("injected") or []:
                    recall_record_id = self._record_recalled_unit(unit, ordinal)
                    recall_record_ids.append(recall_record_id)
                    ordinal += 1
                # 常驻层与原文回捞同样是"实际发出去的背景"，必须一起落库：
                # 只存 injected 会让读取接口在模型明明收到 [背景浮现] 的回合上
                # 回 state="empty"，历史也无从还原那部分底色（审计 P1-5）。
                # layer 放 payload 而不新增 kind：kind 是 CHECK 白名单，且这三层
                # 在"这是一段被发送的记忆正文"这件事上是同一类东西。
                for block in (self.recall.get("surface") or {}).get("blocks") or []:
                    surface_record_id = self._record_surface_block(block, ordinal)
                    recall_record_ids.append(surface_record_id)
                    ordinal += 1
                for item in (self.recall.get("_t0") or {}).get("items") or []:
                    t0_record_id = self._record_t0_item(item, ordinal)
                    recall_record_ids.append(t0_record_id)
                    ordinal += 1
                daily_message_recall.save_manifest(
                    self.conn, self.conversation_id, self.turn_id, self.attempt_id, recall_record_ids,
                    str(self.recall.get("engine") or "unknown"),
                )
        except Exception:
            log.exception("背景上下文落库失败；turn_id=%s", self.turn_id)
            # 统一失败收尾（审计 P1-4）：不能让回合停在 pending——那会让
            # 相同幂等键的重试收到 409、同会话新请求也被 pending 挡住。
            self._release_recall()
            try:
                with tx(self.conn):
                    actions.fail_turn(self.conn, self.turn_id, 'context_record_persist_failed', utcnow_iso())
                    _finish_attempts(self.conn, self.turn_id, "failed", "context_record_persist_failed")
                    daily_conversations._event(self.conn, self.conversation_id, self.turn_id, "daily.turn.failed", {
                        "code": "context_record_persist_failed",
                    })
            except Exception:
                log.exception("无法记录 context_record_persist_failed；turn_id=%s", self.turn_id)
            raise ServiceUnavailable(
                "本轮背景记录无法保存；本次回复不会被保留，请用相同请求标识重试"
            ) from None

    def _assemble_memory_reference(self) -> None:
        if self.wake_meta:
            from . import daily_autonomy_wake
            studio_delivery: dict[str, Any] = {}
            self.wake_context = daily_autonomy_wake.build_wake_prompt_context(
                self.settings, self.persona_id,
                source=str(self.wake_meta.get("source") or "natural"),
                reason=str(self.wake_meta.get("reason") or ""),
                wakeup_id=self.wake_meta.get("wakeup_id"),
                studio_event_ids=self.wake_meta.get("studio_event_ids"),
                studio_delivery_out=studio_delivery,
            )
            if studio_delivery:
                self.wake_meta = {**self.wake_meta, **studio_delivery}
                try:
                    c_wm = connect(self.settings.db_path)
                    try:
                        with tx(c_wm):
                            c_wm.execute(
                                "UPDATE daily_turns SET wake_meta_json=? WHERE id=?",
                                (json.dumps(self.wake_meta, ensure_ascii=False), self.turn_id),
                            )
                    finally:
                        c_wm.close()
                except Exception:
                    pass
        memory_body = "\n\n".join(
            part for part in (
                self.wake_context,
                self.topic_context,
                self.recall.get("context", ""), self.private_context, self.wechat_context) if part
        )
        self.recall["context"] = "\n\n".join(part for part in (
            self.shared_profile["context"],
            ("【本轮记忆参考】\n" + memory_body) if memory_body else "") if part)

    async def _request_reply(self) -> None:
        """在写事务外完成回放折叠、预算检查及工具模型循环。"""
        from . import daily_personas
        chat_role = daily_personas.get_persona_chat_model_role(self.settings, self.persona['id'] if self.persona else None)
        self.chat_role = chat_role
        self.profile = dict(get_chat_profile(self.settings, chat_role))
        if self.album_tools:
            self.profile["_album_tools"] = self.album_tools
        if self.wechat_tools:
            self.profile["_wechat_tools"] = self.wechat_tools
        daily_tool_images.adapt_history(self.history, self.profile)
        if self.operation and self.operation["action"] != "retry":
            self.profile["_text_replacement"] = True
        if self.resume_call:
            self.profile['_approval_resume_call'] = self.resume_call
            self.profile['_approval_resume_reasoning'] = self.resume_reasoning
        self.profile.update(_distill_mode=self.distillation_mode, _conversation_id=self.conversation_id, _turn_id=self.turn_id, _autonomous_wake=bool(self.wake_meta))
        span_start, span_end = self.history_spans.get(self.turn_id, (len(self.history), len(self.history)))
        self.profile["_replay_tool_ids"] = {message["tool_call_id"] for message in self.history[span_start:span_end]
                                       if message.get("role") == "tool"}
        daily_chat_context._fold_replayed_turn(self.profile, self.persona, self.history, str(self.recall["context"]),
                            self.external_context, self.first_tools, self.settings, resident_context=self.resident_context,
                            direct_context=self.direct_context)
        # 完整上下文对照模型输入预算（系统提示+人格+常驻+原子直注+全部原文+召回
        # +当前输入）；skip_distillation_check 只跳过整理触发，不跳过预算。
        if self.distillation_mode == "retain":
            daily_chat_context._assert_external_context_size(self.external_context)
        daily_chat_context._assert_context_within_budget(
            self.profile, self.persona, self.history, str(self.recall["context"]),
            external_tool_context=self.external_context,
            resident_context=self.resident_context,
            direct_context=self.direct_context,
            settings=self.settings,
            tools=self.first_tools,
        )
        tool_outcome: dict[str, Any] = {}
        self.generated_id = None
        self.output_images = []
        self.reply = await daily_tool_loop._reply_with_memory_tools(
            self.settings, self.profile, self.persona, self.history, self.conversation_id,
            self.persona_id, self.turn_id, recall_context=self.recall["context"],
            resident_context=self.resident_context,
            direct_context=self.direct_context,
            residency_persona_context=self.residency_persona_context,
            external_context=self.external_context,
            initial_toolset=self.toolset,
            outcome=tool_outcome,
            conn=self.conn, attempt_id=self.attempt_id,
            history_external_seen=daily_turn_context.has_external_results(
                self.conn, self.conversation_id, self.turn_id,
                # 有效窗口 = 本次实际装配进历史的未蒸馏回合：外部回合
                # 被蒸馏出窗口后工具恢复开放（复核 457754a P1）。
                window_turn_ids={
                    item["turn_id"] for item in self.context_state["undistilled"]
                },
            ),
            worldbook_snapshot=self.worldbook_snapshot,
        )

        if images := tool_outcome.get("images"):
            self.generated_id = images.generated_id
            self.output_images = await asyncio.to_thread(
                images.register, self.settings, self.persona_id, self.conversation_id)

    def _handle_tool_transcript_failure(self) -> None:
        """未可靠保存的工具过程不能作为成功回复；保留原文与已存证据。"""
        self._release_recall()
        try:
            with tx(self.conn):
                actions.fail_turn(self.conn, self.turn_id, 'tool_transcript_persist_failed', utcnow_iso())
                _finish_attempts(self.conn, self.turn_id, "failed", "tool_transcript_persist_failed")
                daily_conversations._event(self.conn, self.conversation_id, self.turn_id, "daily.turn.failed", {
                    "code": "tool_transcript_persist_failed",
                })
        except Exception:
            log.exception("无法记录 tool_transcript_persist_failed；turn_id=%s", self.turn_id)
        raise ServiceUnavailable(
            "工具过程记录保存失败；本次回复不会被保留，请用相同请求标识重试"
        ) from None

    def _handle_budget_failure(self, budget_error) -> None:
        self._release_recall()
        try:
            with tx(self.conn):
                actions.fail_turn(self.conn, self.turn_id, budget_error.code, utcnow_iso())
                _finish_attempts(self.conn, self.turn_id, "failed", budget_error.code)
                daily_conversations._event(self.conn, self.conversation_id, self.turn_id, "daily.turn.failed", {
                    "code": "context_budget_exceeded",
                })
        except Exception:
            log.exception("无法记录 context_budget_exceeded 失败；turn_id=%s", self.turn_id)
        raise

    def _handle_provider_failure(self, error) -> None:
        """保留模型错误分类与脱敏文案，用原独立连接记录失败。"""
        from .model_sampling import TemperatureRejected
        from .chat_model_stream import ReasoningOnly
        code = "model_provider_failed"
        if not self.wake_meta and self.writer and not self.writer.stop.is_set():
            has_public_thought = bool(self.writer.thinking_buffer.strip()) or any(
                i["kind"] == "thinking" and i["model_request_id"] == self.writer.model_id and i["body"].strip()
                for i in self.writer.presentation)
            if isinstance(error, ReasoningOnly):
                code = "reasoning_only"
                if not has_public_thought:
                    self.writer.thinking(error.text)
            elif (has_public_thought and isinstance(error, chatgpt_auth.ChatGPTError)
                  and error.code == "chatgpt_connection_failed" and str(error) == "ChatGPT 未返回可显示的回复。"):
                # Only the completed, tool-free response parser emits this exact diagnostic.
                code = "reasoning_only"
        invalid_tool_shape = (
            isinstance(error, UpstreamFailure) and str(error) == daily_model_io.INVALID_TOOL_CALL_MESSAGE
        )
        failure_message = (
            daily_model_io.INVALID_TOOL_CALL_MESSAGE if invalid_tool_shape
            else str(error) if isinstance(error, (chatgpt_auth.ChatGPTError, TemperatureRejected))
            else "模型服务不可用、超时或返回格式无效"
        )
        connection_detail = ({"connection_code": error.code, "provider_status": error.status,
                              "request_id": error.request_id}
                             if isinstance(error, chatgpt_auth.ChatGPTError) else {})
        self._release_recall()
        conn2 = connect(self.settings.db_path)
        try:
            with tx(conn2):
                failed_at = utcnow_iso()
                actions.fail_turn(conn2, self.turn_id, code, failed_at)
                _finish_attempts(conn2, self.turn_id, "failed", code)
                # 失败也算"这一轮结束了"：不重新起算，空闲模式会永远等下去。
                daily_distillation.arm_idle_anchor(conn2, self.conversation_id, failed_at)
                daily_conversations._event(conn2, self.conversation_id, self.turn_id, "daily.turn.failed", {
                    "code": code, "message": failure_message, **connection_detail
                })
        finally:
            conn2.close()
        if code == "reasoning_only":
            raise UpstreamFailure("这次没有生成回复正文。", detail={"finish_reason": code}) from None
        raise UpstreamFailure(
            failure_message if invalid_tool_shape or isinstance(error, (chatgpt_auth.ChatGPTError, TemperatureRejected))
            else "模型调用失败；用户消息已保存，可用相同请求标识重试",
            detail=connection_detail,
        ) from None

    def _save_reply(self) -> dict[str, Any]:
        """正式回复、完成标记与展示完成同事务提交；提交失败不返回生成结果。"""
        if self.writer:
            self.writer.flush()
            self.writer.emit('state', {'state':'saving'}, state='saving')
        assistant_id, now = new_id("message"), utcnow_iso()
        try:
            with tx(self.conn):
                if self.writer: self.writer.require(self.conn)
                from . import daily_autonomy_wake
                silent_wake = not self.output_images and bool(self.wake_meta) and daily_autonomy_wake.is_no_action_reply(self.reply)
                if self.operation:
                    actions.save(self)
                if self.operation and self.prior["assistant_message_id"]:
                    assistant_id = self.prior["assistant_message_id"]
                elif silent_wake:
                    assistant_id = None
                    daily_conversations._event(self.conn, self.conversation_id, self.turn_id, "daily.wake.no_action", {
                        "persona_id": self.persona_id,
                        "source": self.wake_meta.get("source"),
                    })
                elif self.resume_approval_id and self.prior['assistant_message_id']:
                    from .daily_approval_resume import save_continued_answer
                    assistant_id = self.prior['assistant_message_id']
                    save_continued_answer(self.conn, assistant_id, self.attempt_id, self.reply, self.profile['model'], getattr(self, "chat_role", "assistant_primary"))
                else:
                    effective_role = getattr(self, "chat_role", "assistant_primary")
                    self.conn.execute(
                        "INSERT INTO daily_messages (id,conversation_id,turn_id,role,content,source_kind,model_role,model_name,created_at) "
                        "VALUES (?,?,?,'assistant',?,'model_output',?,?,?)",
                        (assistant_id, self.conversation_id, self.turn_id, self.reply, effective_role, self.profile["model"], now),
                    )
                if self.output_images:
                    if self.generated_id:
                        from .daily_image_settings import publish
                        publish(self.conn, self.persona_id, self.turn_id, self.generated_id, bool(self.wake_meta))
                    daily_assets.bind_message_assets(
                        self.conn, turn_id=self.turn_id, source_message_id=None, assistant_message_id=assistant_id,
                        asset_ids=self.output_images, purpose="generated_output", persona_id=self.persona_id,
                        conversation_id=self.conversation_id)
                self.conn.execute(
                    "UPDATE daily_turns SET status='completed',assistant_message_id=?,error_code=NULL,updated_at=? WHERE id=?",
                    (assistant_id, now, self.turn_id),
                )
                _finish_attempts(self.conn, self.turn_id, "completed")
                self.conn.execute("UPDATE daily_conversations SET updated_at=? WHERE id=?", (now, self.conversation_id))
                if self.wake_meta:
                    self.conn.execute(
                        "UPDATE daily_autonomous_wake_claims SET status='completed', turn_id=?, updated_at=? "
                        "WHERE conversation_id=? AND idempotency_key=?",
                        (self.turn_id, now, self.conversation_id, self.idempotency_key),
                    )
                    self.conn.execute(
                        "UPDATE daily_autonomous_state SET last_wake_turn_id=?, updated_at=? "
                        "WHERE persona_id=? AND (last_wake_turn_id IS NULL OR last_wake_turn_id='')",
                        (self.turn_id, now, self.persona_id),
                    )
                    if self.wake_meta.get("wakeup_id"):
                        self.conn.execute(
                            "UPDATE daily_self_wakeups SET last_triggered_turn_id=?, updated_at=? "
                            "WHERE id=? AND persona_id=? AND last_triggered_turn_id IS NULL",
                            (self.turn_id, now, self.wake_meta["wakeup_id"], self.persona_id),
                        )
                # 回复与工具都结束了，空闲计时从这里重新开始（只对空闲模式生效）。
                daily_distillation.arm_idle_anchor(self.conn, self.conversation_id, now)
                if self.distillation_mode != "retain":
                    measurements = self.conn.execute(
                        "SELECT payload FROM daily_events WHERE conversation_id=? AND turn_id=? "
                        "AND type='daily.context.tokens'", (self.conversation_id, self.turn_id)).fetchall()
                    maximum = max((int(json.loads(row[0]).get("request_tokens", 0)) for row in measurements), default=0)
                    daily_chat_context._emit_context_notice(self.conn, self.conversation_id, self.turn_id, self.distillation_mode,
                        maximum, int(self.profile["max_input_tokens"]))
                daily_conversations._event(self.conn, self.conversation_id, self.turn_id, "daily.turn.completed", {"assistant_message_id": assistant_id, "model_role": getattr(self, "chat_role", "assistant_primary")})
                daily_recall_engine.finalize(self.conn, self.persona_id, self.conversation_id, self.turn_id, self.recall)
                if self.writer: self.writer.complete(self.conn, assistant_id)
        except Exception:
            # Best-effort recovery: a failed final transaction never returns an unpersisted reply.
            self._release_recall()
            try:
                with tx(self.conn):
                    failed_at = utcnow_iso()
                    actions.fail_turn(self.conn, self.turn_id, "assistant_persist_failed", failed_at)
                    _finish_attempts(self.conn, self.turn_id, "failed", "assistant_persist_failed")
                    daily_distillation.arm_idle_anchor(self.conn, self.conversation_id, failed_at)
                    daily_conversations._event(self.conn, self.conversation_id, self.turn_id, "daily.turn.failed", {"code": "assistant_persist_failed"})
            except Exception:
                pass
            raise ServiceUnavailable("回复已生成，但保存失败。原始用户消息仍在；请用相同请求标识重试") from None
        return _completed_result(self.conn, self.turn_id)

    def _release_recall(self) -> None:
        try:
            daily_recall_engine.release(self.settings, self.persona_id, self.turn_id)
        except Exception:
            log.exception("无法释放自动召回预留；turn_id=%s", self.turn_id)


async def _send_turn_on_thread(
    settings: Settings, conversation_id: str, content: str, idempotency_key: str,
    *, skip_distillation_check: bool = False, asset_ids: list[str] | None = None,
    topic_ids: list[str] | None = None,
    resume_approval_id: str | None = None,
    wake_meta: dict[str, Any] | None = None,
    quote=None, operation=None,
) -> dict[str, Any]:
    run = _SendTurnRun(
        settings, conversation_id, content, idempotency_key,
        skip_distillation_check=skip_distillation_check, asset_ids=asset_ids,
        topic_ids=topic_ids, resume_approval_id=resume_approval_id,
        wake_meta=wake_meta,
    )
    from contextlib import ExitStack, closing
    with ExitStack() as stack, closing(connect(settings.db_path)) as conn:
        run.activity_stack = stack
        run.conn = conn
        run.quote, run.operation = quote, operation
        run._validate_assets_and_digest()
        return await run.run()

def _finish_attempts(conn, turn_id: str, status: str, error_code: str | None = None) -> None:
    """把一轮所有 running attempt 收口。幂等：已终态的行不动。"""
    conn.execute(
        "UPDATE daily_turn_attempts SET status=?,finished_at=COALESCE(finished_at,?),error_code=? "
        "WHERE turn_id=? AND status='running'",
        (status, utcnow_iso(), error_code, turn_id),
    )

def _completed_result(conn, turn_id: str) -> dict[str, Any]:
    turn = conn.execute("SELECT * FROM daily_turns WHERE id=?", (turn_id,)).fetchone()
    rows = conn.execute(
        "SELECT * FROM ("
        " SELECT s.id,s.conversation_id,s.turn_id,'user' AS role,s.content,s.attachments,'user_input' AS source_kind,"
        " NULL AS model_role,NULL AS model_name,s.created_at,0 AS message_order FROM daily_visible_inputs s WHERE s.turn_id=?"
        " UNION ALL"
        " SELECT m.id,m.conversation_id,m.turn_id,m.role,m.content,'[]' AS attachments,m.source_kind,"
        " m.model_role,m.model_name,m.created_at,1 AS message_order FROM daily_visible_replies m WHERE m.turn_id=?"
        ") ORDER BY message_order",
        (turn_id, turn_id),
    ).fetchall()
    public_turn = {key: turn[key] for key in (
        "id", "conversation_id", "status", "attempt_count", "user_message_id",
        "assistant_message_id", "error_code", "created_at", "updated_at",
    )}
    return {"turn": public_turn, "messages": daily_conversations._with_assets(conn, [dict(row) | {"attachments": json.loads(row["attachments"])} for row in rows])}

def recover_pending(settings: Settings) -> int:
    """进程重启后把遗留的 pending turn 标成 failed，原文保留，允许同键重试。"""
    conn = connect(settings.db_path)
    try:
        rows = conn.execute("SELECT id,conversation_id FROM daily_turns WHERE status='pending'").fetchall()
        if not rows:
            return 0
        with tx(conn):
            for row in rows:
                actions.fail_turn(conn, row["id"], "server_interrupted", utcnow_iso())
                daily_conversations._event(conn, row["conversation_id"], row["id"], "daily.turn.interrupted", {"code": "server_interrupted"})
                _finish_attempts(conn, row["id"], "failed", "server_interrupted")
        return len(rows)
    finally:
        conn.close()
