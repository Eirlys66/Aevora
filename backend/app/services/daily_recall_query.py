"""查询向量的输入文本：当前消息 + 最近 1～2 轮必要语境。

单独成模块的理由：**只有查询向量要这段文本**。词面路（FTS/关键词/实体/日期）
必须继续用当前消息原文——把上文拼进去会让关键词命中被无关词污染，也会让
"2026年11月"这类日期识别作用到不是本轮要说的话上。所以这份拼装不能塞进
``retrieve``，只能交给 ``resolve_query_vector`` 的入参。

取舍（为什么不是"永远拼两轮"）：

- 指代句（"你刚才说的第二种"）单看当前消息拿不到语义，必须带上文，而且
  **必须带助手那一侧**——用户话里指的是"我说的那个"，光拼用户消息拼不出来；
- 短问句（"然后呢"）自身信息量不足以形成有意义的向量，带上一轮能显著改善；
- 其余情况只发当前消息：长对话里随便接前一轮会把上一话题的语义掺进本次
  查询，召回反而变糊，也不是"背景"该干的事。

不拼进去的东西：整段历史、工具记录、召回注入的记忆正文。工具记录在对话表里
单独存放，本模块只读 ``daily_messages``（助手正式输出）与
``daily_source_messages``（用户输入），天然不含召回注入的系统消息。
"""

from __future__ import annotations

import logging
import re
import sqlite3
from typing import Any

from ..config import Settings
from ..db import connect

log = logging.getLogger(__name__)

#: 最多回看几轮（一轮 = 一条用户输入 + 一条助手回复）。
CONTEXT_TURNS = 2
#: 需要语境时单条助手回复保留多少字：用户指的是"你说的那几点"，
#: 开头通常就够指认，尾部反而容易掺进无关内容。
ASSISTANT_EXCERPT_CHARS = 320
#: 短问句模式下单条上下文保留的字数（更省，只为补足主语义）。
SHORT_EXCERPT_CHARS = 200
#: 整个查询文本的字符上限；超了先丢最早的轮次，当前消息永不截断。
MAX_QUERY_CHARS = 1200
#: 低于这个长度视为"自身信息量不足"，补一轮上文。
SHORT_MESSAGE_CHARS = 8

#: 指代/回指的显式标记。命中即带上文——宁可多带一轮，也不要让
#: "第二种""刚才那个"变成一条无意义的查询向量。
#:
#: 只收**回指性**强的词。"那个/这条/那些"这类既可能是回指、也可能是普通
#: 限定语（"报告里那个转氨酶"），收进来会让几乎每条消息都被判成指代句，
#: 语境就成了噪音源。宁可少判，短问句那条规则会兜住剩下的。
ANAPHORA_MARKERS = (
    "刚才", "刚刚", "上面", "前面", "之前说", "之前那个", "上次说",
    "你说的", "你刚才", "你前面", "第二种", "第一种", "第三种",
    "第二个", "第一个", "第三个", "后面呢", "后来呢",
    "接着", "然后呢", "继续", "再说说", "展开说", "前面那个",
    "哪一个", "哪个", "哪种", "哪条", "哪项", "哪边",
    "这几个", "这两个", "那两个", "那几个", "选哪", "怎么选", "该选",
)

#: 仅剥离标点与空白，用于衡量短句有效正文长度（避免末尾多问号/感叹号把 3 字短问句顶过阈值）。
_NON_CONTENT_RE = re.compile(r"[\s\W_]+", re.UNICODE)

#: 明确独立编号/版本/日期：短句若已携带自足标识且不含回指词，不拼旧话题上文。
_SELF_CONTAINED_ID_RE = re.compile(
    r"(?:[A-Za-z]{1,8}[-_]?[0-9]+[A-Za-z0-9._-]*|[0-9]+[A-Za-z]{1,6}|\d{4}\s*年\s*\d{1,2}\s*月|\d{4}-\d{1,2}(?!\d))"
)


def has_self_contained_signal(message: str) -> bool:
    return bool(_SELF_CONTAINED_ID_RE.search(message))

_HEADER = "[最近对话]"
_CURRENT = "[当前]"


def has_anaphora(message: str) -> bool:
    return any(marker in message for marker in ANAPHORA_MARKERS)


def _excerpt(text: str, limit: int) -> str:
    """压成一行并截到 limit：embedding 不需要换行，长文只留开头。"""
    flat = " ".join(str(text or "").split())
    if len(flat) <= limit:
        return flat
    return flat[:limit] + "…"


def _recent_turns(
    conn: sqlite3.Connection, conversation_id: str, current_turn_id: str, limit: int,
) -> list[dict[str, Any]]:
    """取当前回合之前最近的若干成功回合（用户输入 + 助手正式输出）。

    ``limit`` 是轮数。任一侧缺失时那一侧留空：只有用户说了、助手还没回完
    的残局不该让整段语境作废。
    """
    rows = conn.execute(
        "SELECT t.id AS turn_id, "
        "CASE WHEN t.turn_kind IN ('autonomous_wake','cognition_introspect') THEN '' ELSE s.content END AS user_content, "
        "m.content AS assistant_content "
        "FROM daily_turns t "
        "LEFT JOIN daily_visible_inputs s ON s.turn_id = t.id "
        "LEFT JOIN daily_visible_replies m ON m.turn_id = t.id "
        "WHERE t.conversation_id=? AND t.id<>? AND t.status='completed' "
        "AND NOT (t.turn_kind IN ('autonomous_wake','cognition_introspect') AND m.id IS NULL) "
        "ORDER BY t.created_at DESC, t.seq DESC LIMIT ?",
        (conversation_id, current_turn_id, int(limit)),
    ).fetchall()
    return [
        {
            "turn_id": str(row["turn_id"]),
            "user": str(row["user_content"] or ""),
            "assistant": str(row["assistant_content"] or ""),
        }
        for row in rows
    ]


def build_query_text(
    settings: Settings,
    conversation_id: str,
    current_turn_id: str,
    current_message: str,
    *,
    max_chars: int = MAX_QUERY_CHARS,
) -> dict[str, Any]:
    """拼出送给 embedding 的查询文本。返回::

        {"text": str, "mode": "current"|"short"|"anaphora",
         "turns": int,          # 实际拼进去的轮数
         "chars": int}          # text 的长度

    本函数不抛异常：读历史失败就退回"只用当前消息"，召回不能因为拼装语境
    而整体失败。
    """
    message = str(current_message or "")
    mode = "current"
    stripped = message.strip()
    if stripped and has_anaphora(stripped):
        mode = "anaphora"
    elif (
        stripped
        and len(_NON_CONTENT_RE.sub("", stripped)) < SHORT_MESSAGE_CHARS
        and not has_self_contained_signal(stripped)
    ):
        mode = "short"
    if mode == "current":
        return {"text": message, "mode": "current", "turns": 0, "chars": len(message)}

    budget = max_chars - len(message) - len(_HEADER) - len(_CURRENT) - 8
    if budget <= 0:
        # 当前消息本身就撑满了：再拼上文只会被服务端截断，不如不发。
        return {"text": message, "mode": "current", "turns": 0, "chars": len(message)}

    try:
        conn = connect(settings.db_path)
        try:
            turn_limit = CONTEXT_TURNS if mode == "anaphora" else 1
            history = _recent_turns(conn, conversation_id, current_turn_id, turn_limit)
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 —— 语境是增强项，读不到就退回当前消息
        log.warning("查询语境读取失败，退回当前消息；conversation_id=%s", conversation_id)
        return {"text": message, "mode": "current", "turns": 0, "chars": len(message)}
    if not history:
        return {"text": message, "mode": "current", "turns": 0, "chars": len(message)}

    excerpt_limit = (ASSISTANT_EXCERPT_CHARS if mode == "anaphora"
                     else SHORT_EXCERPT_CHARS)
    blocks: list[str] = []
    used = 0
    turns = 0
    for turn in history:
        user = _excerpt(turn["user"], excerpt_limit)
        assistant = _excerpt(turn["assistant"], excerpt_limit)
        lines = []
        if user:
            lines.append("用户：" + user)
        if assistant:
            lines.append("助手：" + assistant)
        if not lines:
            continue
        block = "\n".join(lines)
        if used + len(block) + 1 > budget:
            break
        blocks.insert(0, block)  # 历史是倒序取的，插到前面还原时间顺序
        used += len(block) + 1
        turns += 1
    if not blocks:
        return {"text": message, "mode": "current", "turns": 0, "chars": len(message)}
    text = "\n".join([_HEADER, *blocks, _CURRENT, message])
    return {"text": text, "mode": mode, "turns": turns, "chars": len(text)}
