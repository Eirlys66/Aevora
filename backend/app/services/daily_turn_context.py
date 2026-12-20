"""回合上下文记录：daily_turn_context_items 的写入、读取与校验。

职责单一：把"当时实际提供给模型的内容"按次序落库，并在下一次模型请求前
校验工具调用配对完整性。所有写入方（召回背景、显式主题、工具循环）先落
库、再发送；工具过程的 ``sent_at`` 在收到上游成功 HTTP 响应头后确认，
记录该请求起始时间；已折叠改写的工具结果不把原始全文快照标为原样发送。
NULL 表示未确认原样出站（中断时不能据此断言从未发送）；
已发送不等于模型完成或工具成功。背景记录仍保留各调用方既有时点。

不在这里做：来源有效性核验（daily_context）、工具执行策略（daily.py 现有
执行入口）、蒸馏投影（daily_distillation）。
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

from ..clock import utcnow_iso
from ..ids import new_id

log = logging.getLogger(__name__)


class ToolTranscriptError(RuntimeError):
    """工具过程落库失败：本轮不得当作可重建的成功记录继续。"""


def record_item(
    conn, *, turn_id: str, attempt_id: str, ordinal: int, kind: str,
    payload: dict[str, Any], trust_class: str, material_role: str,
    owner_message_id: str | None = None, source_kind: str | None = None,
    entity_id: str | None = None, revision_id: str | None = None,
    paragraph_no: int | None = None, call_id: str | None = None,
    sent_at: str | None = None,
) -> str:
    """写一行上下文记录。payload 先 JSON 序列化再记 sha256，读取方据此校验。"""
    payload_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    item_id = new_id("ctx")
    conn.execute(
        "INSERT INTO daily_turn_context_items "
        "(id,turn_id,attempt_id,ordinal,owner_message_id,kind,payload_json,"
        "payload_sha256,trust_class,material_role,source_kind,entity_id,"
        "revision_id,paragraph_no,call_id,created_at,sent_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            item_id, turn_id, attempt_id, ordinal, owner_message_id, kind,
            payload_json, hashlib.sha256(payload_json.encode("utf-8")).hexdigest(),
            trust_class, material_role, source_kind, entity_id, revision_id,
            paragraph_no, call_id, utcnow_iso(), sent_at,
        ),
    )
    return item_id


def has_external_results(
    conn, conversation_id: str, current_turn_id: str,
    window_turn_ids: set[str] | None = None,
) -> bool:
    """有效窗口内的历史回合是否存在外部工具返回（trust_class='external_data'）。

    **当前用途：观测与追溯，不控制工具暴露。** 外部返回曾经是"关掉受保护
    记忆工具"的开关（审计 P1-3）；2026-11-08 起该护栏下沉到提示层——记忆
    工具恒定暴露，对外部资料的防护改由 ``_openai_messages`` 记忆工具规则段
    的四条提示承担（不可信资料、可疑指令须报告、记忆不进外部参数、记忆
    变更只听用户）。因此本函数不再参与任何工具白名单计算。

    保留它是因为两个下游还需要"本次输入里到底有没有外部内容"这个事实：

    1. ``daily.py`` 在进入工具循环前记一条 ``daily.turn.external_history_visible``
       观测事件，供回合结束后追溯"回答是否读过外部资料"；
    2. 排查"刚才那轮为什么被污染"时，能直接定位到窗口内哪些回合带外部返回。

    ``window_turn_ids`` 是本次请求实际装配进历史的有效窗口（未蒸馏回合）。
    传入时只在这个集合内判定——被蒸馏出窗口的外部回合不再算"模型看得见"。
    不传时退回整个会话的存在性判定（仅测试/兼容用途）。窗口用 Python 交集
    而非 SQL IN：未蒸馏原文没有数量上限，超长会话会撞参数上限。
    """
    rows = conn.execute(
        "SELECT DISTINCT i.turn_id FROM daily_turn_context_items i "
        "JOIN daily_turn_attempts a ON a.id=i.attempt_id "
        "JOIN daily_turns t ON t.id=i.turn_id "
        "WHERE t.conversation_id=? AND t.id<>? AND t.status='completed' "
        "AND i.kind='tool_result' AND i.trust_class='external_data'",
        (conversation_id, current_turn_id),
    ).fetchall()
    if window_turn_ids is None:
        return bool(rows)
    window = window_turn_ids if isinstance(window_turn_ids, set) else set(window_turn_ids)
    return any(row[0] in window for row in rows)


def next_ordinal(conn, turn_id: str, attempt_id: str) -> int:
    """同一 attempt 内的下一个序号。"""
    row = conn.execute(
        "SELECT COALESCE(MAX(ordinal),-1)+1 FROM daily_turn_context_items "
        "WHERE turn_id=? AND attempt_id=?",
        (turn_id, attempt_id),
    ).fetchone()
    return int(row[0])


def _canonical_arguments(raw: Any) -> str:
    """工具参数规范化：JSON 重序列化（键排序）后作为稳定身份的一部分。

    解析失败退回原文——此时身份退化但不会误合并两个不同调用。
    """
    if not isinstance(raw, str):
        return json.dumps(raw, ensure_ascii=False, sort_keys=True)
    try:
        return json.dumps(json.loads(raw), ensure_ascii=False, sort_keys=True)
    except (ValueError, TypeError):
        return raw


def _mark_superseded(items: list[dict[str, Any]]) -> None:
    """标记被更晚 attempt 幂等重放取代的调用（补充审计 9235cab P1）。

    稳定操作身份 = (工具名, 规范化参数)。同一身份在**更晚 attempt**再次
    出现时，较早 occurrence 的 call_id 记入所属 item 的
    ``superseded_call_ids``——重试重放不会撤销已发生的操作，但同一操作
    重复叙述没有意义，以最晚一次的确认结果为权威状态。只做跨 attempt
    取代：同一 attempt 内的合法重复调用（如两次查询）各自保留。

    batch 行标注其被取代的调用子集；result 行标注自身 call_id。
    """
    call_index: dict[str, tuple[tuple[str, str], int, int]] = {}
    for item in items:
        if item["kind"] != "tool_call_batch":
            continue
        for call in item["payload"].get("tool_calls") or []:
            call_id = str(call.get("id") or "")
            fn = call.get("function") or {}
            if not call_id:
                continue
            call_index[call_id] = (
                (str(fn.get("name") or ""), _canonical_arguments(fn.get("arguments"))),
                int(item["attempt_no"]), int(item["ordinal"]),
            )
    latest: dict[tuple[str, str], tuple[int, int]] = {}
    for entry in call_index.values():
        identity, attempt_no, ordinal = entry
        cur = latest.get(identity)
        if cur is None or (attempt_no, ordinal) > cur:
            latest[identity] = (attempt_no, ordinal)
    for item in items:
        item["superseded_call_ids"] = set()
        if item["kind"] == "tool_call_batch":
            for call in item["payload"].get("tool_calls") or []:
                call_id = str(call.get("id") or "")
                entry = call_index.get(call_id)
                if entry is None:
                    continue
                identity, attempt_no, ordinal = entry
                if (attempt_no, ordinal) < latest[identity]:
                    item["superseded_call_ids"].add(call_id)
        elif item["kind"] == "tool_result":
            call_id = str(item["payload"].get("tool_call_id") or "")
            entry = call_index.get(call_id)
            if entry is not None and (
                entry[1], entry[2]) < latest[entry[0]]:
                item["superseded_call_ids"].add(call_id)


def load_execution_items(
    conn, turn_id: str, *, kinds: set[str] | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """取回合的执行记录：**跨 attempt 聚合**（补充审计 9235cab P1）。

    旧口径只取"有工具记录的最新 attempt"——多次重试时，较早尝试中已
    确认的副作用会被从上下文抹掉（重试不撤销已发生的操作）。现聚合全部
    有工具记录的 attempt，返回 ``(items, attempt_status)``：

    - items 按 (attempt_no, ordinal) 全序排列，每行附带 ``attempt_no``、
      ``attempt_status`` 与 ``superseded_call_ids``（幂等重放取代标记）；
    - ``attempt_status`` = 有工具记录的最新 attempt 的状态：
      'completed' 时调用方按正常 transcript 回放**该 attempt** 的记录，
      其余（较早失败）attempt 的记录渲染恢复状态；否则全部渲染恢复
      状态。都不能静默丢弃，也不能当成"没发生过"。
    """
    # Background has its own verified reconstruction path. Mixing it into this
    # stream duplicates recall and can replay unverified/stale background.
    execution_kinds = {"tool_call_batch", "tool_result"}
    selected_kinds = execution_kinds if kinds is None else execution_kinds & kinds
    if not selected_kinds:
        return [], None
    attempts = conn.execute(
        "SELECT a.id, a.status, a.attempt_no FROM daily_turn_attempts a "
        "WHERE a.turn_id=? AND EXISTS (SELECT 1 FROM daily_turn_context_items x "
        "WHERE x.turn_id=a.turn_id AND x.attempt_id=a.id "
        "AND x.kind IN ('tool_call_batch','tool_result')) "
        "ORDER BY a.attempt_no",
        (turn_id,),
    ).fetchall()
    if not attempts:
        return [], None
    items: list[dict[str, Any]] = []
    for row in attempts:
        for item in load_items(conn, turn_id, attempt_id=str(row["id"]), kinds=selected_kinds):
            item["attempt_no"] = int(row["attempt_no"])
            item["attempt_status"] = str(row["status"])
            items.append(item)
    _mark_superseded(items)
    return items, str(attempts[-1]["status"])


def load_items(
    conn, turn_id: str, *, attempt_id: str | None = None,
    kinds: set[str] | None = None,
) -> list[dict[str, Any]]:
    """按序读取某回合（默认最终成功 attempt）的上下文记录。

    不传 ``attempt_id`` 时取该回合成功 attempt 的记录；历史回放只重建
    成功 attempt，失败 attempt 不拼入正常历史。payload sha256 不符的行
    丢弃并记日志（损坏的记录不能当背景注入）。
    """
    if attempt_id is None:
        row = conn.execute(
            "SELECT id FROM daily_turn_attempts "
            "WHERE turn_id=? AND status='completed' "
            "ORDER BY attempt_no DESC LIMIT 1",
            (turn_id,),
        ).fetchone()
        if row is None:
            return []
        attempt_id = str(row["id"])
    sql = (
        "SELECT * FROM daily_turn_context_items "
        "WHERE turn_id=? AND attempt_id=?"
    )
    params: list[Any] = [turn_id, attempt_id]
    if kinds:
        sql += " AND kind IN (%s)" % ",".join("?" * len(kinds))
        params.extend(sorted(kinds))
    sql += " ORDER BY ordinal"
    items: list[dict[str, Any]] = []
    for row in conn.execute(sql, params).fetchall():
        digest = hashlib.sha256(
            str(row["payload_json"]).encode("utf-8")).hexdigest()
        if digest != row["payload_sha256"]:
            log.warning(
                "上下文记录哈希不符，丢弃：turn_id=%s ordinal=%s",
                turn_id, row["ordinal"],
            )
            continue
        item = dict(row)
        item["payload"] = json.loads(row["payload_json"])
        items.append(item)
    return items


def successful_attempt_id(conn, turn_id: str) -> str | None:
    row = conn.execute(
        "SELECT id FROM daily_turn_attempts "
        "WHERE turn_id=? AND status='completed' "
        "ORDER BY attempt_no DESC LIMIT 1",
        (turn_id,),
    ).fetchone()
    return str(row["id"]) if row is not None else None


def recent_injected_keys(
    conn, conversation_id: str, current_turn_id: str, *, turns: int = 5,
) -> set[tuple[str, str, str, int]]:
    """最近 N 个成功回合实际注入过的段落键（§6.3 Step 3 精排后冷却）。

    只认 ``recalled_memory`` / ``explicit_topic`` 两类背景记录；键用
    ``(source_kind, entity_id, revision_id, paragraph_no)``，与 ``visible_keys``
    同一形状。冷却只影响"这一轮要不要再主动注入"，不代表内容失效：正文
    换个段落、换一版仍可召回，真实在窗口可见的条目走的是另一条去重路径。
    """
    rows = conn.execute(
        "SELECT id FROM daily_turns "
        "WHERE conversation_id=? AND status='completed' AND id<>? "
        "ORDER BY COALESCE(seq, 0) DESC, created_at DESC LIMIT ?",
        (conversation_id, current_turn_id, max(1, turns)),
    ).fetchall()
    turn_ids = [str(row["id"]) for row in rows]
    if not turn_ids:
        return set()
    placeholders = ",".join("?" * len(turn_ids))
    keys: set[tuple[str, str, str, int]] = set()
    for row in conn.execute(
        "SELECT source_kind, entity_id, revision_id, paragraph_no "
        "FROM daily_turn_context_items "
        f"WHERE turn_id IN ({placeholders}) "
        "AND kind IN ('recalled_memory','explicit_topic') "
        "AND source_kind IS NOT NULL AND entity_id IS NOT NULL "
        "AND revision_id IS NOT NULL AND paragraph_no IS NOT NULL",
        turn_ids,
    ):
        keys.add((str(row["source_kind"]), str(row["entity_id"]),
                  str(row["revision_id"]), int(row["paragraph_no"])))
    return keys


def assert_calls_paired(messages: list[dict[str, Any]]) -> None:
    """校验消息序列里每个 assistant tool_call 都有随后的 tool result。

    在下一次模型请求前调用：没有完成配对的调用不得作为成功回合历史
    回放，也不能再出站（不完整请求会被供应商拒绝或诱发孤立 tool 消息）。
    """
    open_calls: list[str] = []
    for msg in messages:
        role = msg.get("role")
        if role == "assistant":
            calls = msg.get("tool_calls") or []
            if calls:
                # 上一批必须已闭合：批间交错会产生孤立结果。
                if open_calls:
                    raise ToolTranscriptError(
                        "工具调用批次未闭合就出现新批次")
                open_calls = [
                    str(c.get("id")) for c in calls
                    if isinstance(c, dict) and c.get("id")
                ]
        elif role == "tool":
            call_id = str(msg.get("tool_call_id") or "")
            if call_id not in open_calls:
                raise ToolTranscriptError(
                    f"工具结果没有匹配的调用：tool_call_id={call_id}")
            open_calls.remove(call_id)
    if open_calls:
        raise ToolTranscriptError(
            f"存在没有结果的工具调用：{','.join(open_calls)}")
