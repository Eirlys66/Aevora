"""``require_detail`` 时的 T0 原文回捞（Phase 3 §6.3 Step 4）。

只在明确追问原话/细节时启用：把命中记忆对应的**原始对话切片**直接带进
上下文，避免"背景刚浮现了摘要，追问原话却被去重挡住捞不到原文"。

边界（规格书给的数）：

- 单源切片 ≤ ``SLICE_CHARS``（400 字），取与查询最相关的那一段；
- 最多 ``MAX_SOURCES``（3）个来源；
- 整块 ≤ ``MAX_TOKENS``（1500）tokens，装不下就不装（不截半句强塞）。

两条铁律：

- 每条来源都校验 ``source_content_sha256``：哈希不符说明原文已变或记录被
  改，宁可这条不回捞，也不注入无法核验的内容；
- 切片仍是不可信资料，进上下文要带明确包装，不是指令。
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

from ..config import Settings
from ..db import connect
from . import token_count
from .daily_recall_shared import _tokens

log = logging.getLogger("aevora.daily.recall_t0")

#: 单源切片上限（字符）：§6.3 Step 4。
SLICE_CHARS = 400
#: 最多回捞几个来源。
MAX_SOURCES = 3
#: 整块 token 预算。
MAX_TOKENS = 1500

_PREAMBLE = (
    "· 追问细节时想起来的当时原话（逐字摘录）：\n"
)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _slice(content: str, query: str, limit: int) -> str:
    """取与查询最相关的一段：命中词附近开窗，截断处补省略号。"""
    text = content.strip()
    if len(text) <= limit:
        return text
    tokens = [token for token in _tokens(query) if token]
    lowered = text.lower()
    positions = [lowered.find(token.lower()) for token in tokens]
    positions = [pos for pos in positions if pos >= 0]
    if not positions:
        return text[:limit] + "……"
    start = max(0, min(positions) - limit // 5)
    end = min(len(text), start + limit)
    start = max(0, end - limit)
    return ("……" if start > 0 else "") + text[start:end] + ("……" if end < len(text) else "")


def _sources_for(conn, persona_id: str, atomic_memory_id: str, revision_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT src.ordinal, src.source_content_sha256, 'user' AS role, "
        "s.id AS message_id, s.content, s.created_at "
        "FROM daily_atomic_memory_sources src "
        "JOIN daily_visible_inputs s ON s.id = src.source_user_message_id "
        "WHERE src.atomic_memory_id=? AND src.revision_id=? AND src.persona_id=? "
        "UNION ALL "
        "SELECT src.ordinal, src.source_content_sha256, 'assistant' AS role, "
        "m.id AS message_id, m.content, m.created_at "
        "FROM daily_atomic_memory_sources src "
        "JOIN daily_visible_replies m ON m.id = src.source_assistant_message_id "
        "WHERE src.atomic_memory_id=? AND src.revision_id=? AND src.persona_id=? "
        "ORDER BY ordinal",
        (atomic_memory_id, revision_id, persona_id,
         atomic_memory_id, revision_id, persona_id),
    ).fetchall()
    return [dict(row) for row in rows]


def _resolve_ref(
    conn, persona_id: str, atomic_memory_id: str, revision_id: str,
) -> tuple[str, str | None]:
    """回捞前的现况复核，返回 ``(当前修订, 拒绝原因)``。

    T0 是"绕过正文去重"的入口——已浮现/已可见的记忆仍要能捞到原话。既然绕过
    了去重，就不能同时绕过状态与域隔离（审计 P1-3）：调用方给的引用可能是精排
    期间就失效的旧版本，也可能是刚被移进私密域的记忆。这里一律按**现在**的库
    状态判定，不看调用方手里那份快照。

    ``revision_id`` 允许为空：直注记忆只有 id（它压根没进检索），此时用当前
    修订补齐——这正是"最新这条记忆的原话是什么"能回捞的前提（审计 P2-4）。
    """
    row = conn.execute(
        "SELECT m.status, m.current_revision_id, COALESCE(d.system_key,'') AS system_key "
        "FROM daily_atomic_memories m JOIN daily_domains d ON d.id = m.domain_id "
        "WHERE m.id=? AND m.persona_id=?",
        (atomic_memory_id, persona_id),
    ).fetchone()
    if row is None:
        return "", "not_found"
    if str(row["system_key"]) == "private":
        return "", "private"
    if str(row["status"]) != "active":
        return "", "not_active"
    current = str(row["current_revision_id"] or "")
    if not current:
        return "", "no_revision"
    if revision_id and revision_id != current:
        return "", "stale_revision"
    return current, None


def _assemble(items: list[dict[str, Any]]) -> str:
    """整块序列化（含包装与定位字段）：预算要按它核，不能只算正文。"""
    return _PREAMBLE + json.dumps(items, ensure_ascii=False, separators=(",", ":"))


def fetch_t0_slices(
    settings: Settings,
    persona_id: str,
    refs: list[dict[str, Any]],
    *,
    query: str,
    max_sources: int = MAX_SOURCES,
    slice_chars: int = SLICE_CHARS,
    max_tokens: int = MAX_TOKENS,
) -> dict[str, Any]:
    """按命中记忆回捞原始切片。返回::

        {"context": str,          # 空串 = 本轮不回捞
         "items": [...],          # 实际装入的切片（含记忆/消息定位）
         "dropped": [...],        # 未装入的来源与原因
         "tokens": int}           # 整块 tokens（含包装、ID、时间等）

    ``refs`` 每项至少含 ``atomic_memory_id``；``revision_id`` 可省（直注记忆
    没有检索快照，由当前修订补齐）。顺序即优先级，调用方按精排名次排。任何
    读取失败都只跳过该来源——回捞是加分项，坏了不能挡住聊天。
    """
    dropped: list[dict[str, Any]] = []
    items: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    budget = max(0, int(max_tokens))
    conn = connect(settings.db_path)
    try:
        for ref in refs:
            atomic_id = str(ref.get("atomic_memory_id") or "")
            revision_id = str(ref.get("revision_id") or "")
            if not atomic_id:
                continue
            try:
                resolved, reason = _resolve_ref(conn, persona_id, atomic_id, revision_id)
            except Exception:  # noqa: BLE001 —— 单条失败不影响其他来源
                log.warning("原文回捞复核失败；atomic_memory_id=%s", atomic_id)
                dropped.append({"atomic_memory_id": atomic_id, "reason": "read_failed"})
                continue
            if reason:
                dropped.append({"atomic_memory_id": atomic_id, "reason": reason})
                continue
            revision_id = resolved
            if (atomic_id, revision_id) in seen:
                continue
            seen.add((atomic_id, revision_id))
            if len(items) >= max_sources:
                dropped.append({"atomic_memory_id": atomic_id, "reason": "over_sources"})
                continue
            try:
                rows = _sources_for(conn, persona_id, atomic_id, revision_id)
            except Exception:  # noqa: BLE001 —— 单条失败不影响其他来源
                log.warning("原文回捞读取失败；atomic_memory_id=%s", atomic_id)
                dropped.append({"atomic_memory_id": atomic_id, "reason": "read_failed"})
                continue
            verified = [row for row in rows
                        if _sha256_text(str(row["content"])) == str(row["source_content_sha256"])]
            if not verified:
                dropped.append({"atomic_memory_id": atomic_id,
                                "reason": "unverifiable" if rows else "no_sources"})
                continue
            # 取与查询最相关的一条来源（词面覆盖），同等覆盖优先用户原话。
            query_tokens = _tokens(query)
            best = max(
                verified,
                key=lambda row: (
                    len(query_tokens & _tokens(str(row["content"]))),
                    1 if row["role"] == "user" else 0,
                    -int(row["ordinal"]),
                ),
            )
            snippet = _slice(str(best["content"]), query, slice_chars)
            candidate = {
                "atomic_memory_id": atomic_id,
                "revision_id": revision_id,
                "message_id": str(best["message_id"]),
                "role": str(best["role"]),
                "ordinal": int(best["ordinal"]),
                "created_at": str(best["created_at"]),
                "content": snippet,
            }
            # 预算按**整块序列化结果**核：提示说明、JSON 键、记忆 ID、消息 ID、
            # 时间戳都真实占 token。只累加正文字数会算少一截——审计实测"剩余 36
            # tokens、实际装了 85 tokens"，长对话里这正好会把请求顶到容量上限。
            if token_count.estimate_tokens(_assemble(items + [candidate])) > budget:
                dropped.append({"atomic_memory_id": atomic_id, "reason": "over_budget"})
                continue
            items.append(candidate)
    finally:
        conn.close()

    if not items:
        return {"context": "", "items": [], "dropped": dropped, "tokens": 0}
    context = _assemble(items)
    for item in items:
        # 逐条 tokens 只记**正文口径**（用于展示"这条原话多长"），不等于整块
        # 分摊值；整块总量在下面的 "tokens"。
        item["tokens"] = token_count.estimate_tokens(str(item["content"]))
    return {
        "context": context,
        "items": items,
        "dropped": dropped,
        "tokens": token_count.estimate_tokens(context),
    }


def revalidate(settings: Settings, persona_id: str, t0: dict[str, Any]) -> dict[str, Any]:
    """发送前的现况复核：把已失效（换版/归档/移入私密域）的切片剔掉。

    回捞发生在精排之后、出站之前，中间还有装配与落库；窗口不长但存在，而
    私密域是"移进去就必须立刻不再外发"的语义，不能靠"刚才是公开的"放行
    （审计 P1-3）。
    """
    items = list(t0.get("items") or [])
    if not items:
        return t0
    dropped = list(t0.get("dropped") or [])
    kept: list[dict[str, Any]] = []
    conn = connect(settings.db_path)
    try:
        for item in items:
            try:
                _revision, reason = _resolve_ref(
                    conn, persona_id, str(item["atomic_memory_id"]), str(item["revision_id"]))
            except Exception:  # noqa: BLE001 —— 复核不了就不发，宁缺勿错
                reason = "read_failed"
            if reason:
                dropped.append({"atomic_memory_id": str(item["atomic_memory_id"]), "reason": reason})
                continue
            kept.append(item)
    finally:
        conn.close()
    if len(kept) == len(items):
        return t0
    context = _assemble(kept) if kept else ""
    return {**t0, "context": context, "items": kept, "dropped": dropped,
            "tokens": token_count.estimate_tokens(context) if context else 0}
