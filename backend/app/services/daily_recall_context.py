"""版本复核、依赖段附带、统一预算与同轮预留（docs/26 §七/§八/§九/§十一.4）。

消费 ``daily_recall_rank`` 的输出（kept/selected 候选），产出注入上下文
与管理同轮预留。本模块是新召回线里唯一碰「注入前状态」的地方。

版本复核（§九：注入前版本变化 → 丢弃旧候选并补下一名）：

- 构建注入区前重取权威快照（``load_snapshot``：current 指针 + 正文哈希
  双重核验），候选的来源已不在快照里 → 丢弃（entity_gone）；
- 通过复核的候选，正文从**当前权威正文现场重新拆段**取段——注入的每个
  字都来自当前正文，绝不注入旧正文；段号在新正文里不存在 → 丢弃
  （paragraph_gone），不猜、不就近映射。

依赖段附带（§七）：

- 「更正/不是/后来/其实/补充」等纠正类段落若依赖前一段，注入时把前一段
  作为同一块的 ``context_before`` 附带——纠正段永不单独飞行；
- 依赖段同样按当前正文现场拆段取材，同样计入预算。

统一预算（§八）：

- 20000 Unicode 字符上限包括**全部注入区**：固定召回说明、JSON 序列化
  包装、来源定位头（标题/来源类型/ID/revision/段号）、依赖段与正文；
- 不是 Token 数，不包含其他记忆通道；实际容量由调用方传入
  ``max_chars=min(20000, 当前剩余容量)``；
- 任何块**完整注入、绝不截断**；装不下就丢弃该候选（over_budget）并
  尝试下一名，而不是留下半句纠正。

同轮预留与观测（§四：不再保存或执行全局冷却策略）：

- ``daily_recall_state`` 只做同轮预留（防同一轮并发重复注入）与观测
  （``last_recalled_at``/``recall_count``）；**没有任何冷却字段**，
  同一记忆下一轮仍可召回；
- 预留失败（他轮占用未到期）只阻塞本轮该候选，不抛异常；
- 预留只做在**确实要注入**的单元上（``build_injection`` 传 ``turn_id``
  时）：装配时逐个确认——阈值 → 预算 → 预留，任何一步不过就试下一名。被
  他人占用的空位由后序候选顶上（§九「补下一名」）：不会"预留了却装不下"，
  也不会因为第一条被占就少注入一条。
"""

from __future__ import annotations

from .daily_recall_shared import conservative_body_fingerprint, conservative_dedup_key

from ..clock import iso_utc

import json
import logging
import sqlite3
from datetime import timedelta
from typing import Any, Callable

from ..clock import utcnow, utcnow_iso
from ..config import Settings
from ..db import connect, tx
from . import token_count
from .daily_recall_index import split_passages
from .daily_recall_rank import RERANK_THRESHOLD, resolve_threshold
from .daily_recall_retrieval import load_snapshot

log = logging.getLogger("aevora.daily.recall_context")

#: 自动召回上下文预算（Unicode 字符；docs/26 §八）。
MAX_CONTEXT_CHARS = 20000
#: 与 ``daily.py::_recall_max_chars`` 的折算保持一致：调用方用"1.2 tokens/字"
#: 这个保守上限把 token 余量折成字符余量，这里按同一系数还原成 token 预算。
#: 两个上限同时成立：token 是**第一判据**（§6.3 Step 4），字符是调用方预留
#: 的硬边界——只满足其一的块都不能算装得下。
TOKENS_PER_CHAR_CEILING = 1.2


def token_budget_for(max_chars: int) -> int:
    """把调用方给的字符余量还原成 token 预算。"""
    return max(0, int(int(max_chars) * TOKENS_PER_CHAR_CEILING))
#: 同轮预留时长（分钟），与旧链一致。
RESERVATION_MINUTES = 15
#: 纠正类标记词：出现在段落开头附近才认定依赖前一段。
_CORRECTION_MARKERS = ("更正", "纠正", "澄清", "不是", "其实", "后来", "补充", "改成", "作废")
_CORRECTION_WINDOW = 12

_CONTEXT_PREAMBLE = (
    "· 这次想起来的相关经历与结论（主题摘要是阶段性归纳，原子记忆是单次对话的事实记录；"
    "若两者有时间先后或细节出入，以时间更新的原子记忆为准，可参考 spoken_at / event_date 与摘要的 revised_at；"
    "需要核对原话可按编号调用读取工具）：\n"
)


def _is_correction(content: str) -> bool:
    head = content[:_CORRECTION_WINDOW]
    return any(marker in head for marker in _CORRECTION_MARKERS)


def _iso(value: str | None):
    from datetime import datetime, timezone

    if not value:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


# ─────────────────────────────────────────────────────────────
# 注入前版本复核 + 依赖段附带
# ─────────────────────────────────────────────────────────────


def verify_units(
    settings: Settings,
    persona_id: str,
    candidates: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """按序复核候选，返回 ``(fresh, dropped)``。

- 来源不在当前快照（实体失效/哈希不符）→ ``entity_gone``；
- 候选的检索时 revision 已不是当前指针 → ``revision_changed``（丢弃补
  下一名，不拿新版正文套旧分）；
- 段号在当前正文里拆不出来 → ``paragraph_gone``；
    - 通过的候选：``content``/``char_start`` 从当前正文现场重取，
      纠正类段落附带前一段（``dependency``），依赖段取不到就裸奔但不猜。
    """
    conn = connect(settings.db_path)
    try:
        snapshot = load_snapshot(conn, settings, persona_id=persona_id)
    finally:
        conn.close()
    src_map = {
        (str(src["source_kind"]), str(src["entity_id"])): src
        for src in snapshot["sources"]
    }
    fresh: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []

    for cand in candidates:
        key = cand.get("key") or (
            str(cand["source"]["source_kind"]), str(cand["source"]["entity_id"]),
            str(cand["source"]["revision_id"]), int(cand["paragraph_no"]))
        src = src_map.get((key[0], key[1]))
        if src is None:
            dropped.append({"key": key, "reason": "entity_gone"})
            continue
        if key[2] != str(src["revision_id"]):
            # 检索后换了版：旧候选按 §九 丢弃补下一名，不拿新版正文套旧分。
            dropped.append({"key": key, "reason": "revision_changed"})
            continue
        paras = split_passages(src["body"])
        para = next((p for p in paras if int(p["paragraph_no"]) == key[3]), None)
        if para is None:
            dropped.append({"key": key, "reason": "paragraph_gone"})
            continue
        unit = {**cand, "source": src, "content": str(para["content"]),
                "char_start": int(para["char_start"]), "dependency": None}
        if _is_correction(unit["content"]) and key[3] > 1:
            prev = next((p for p in paras if int(p["paragraph_no"]) == key[3] - 1), None)
            if prev is not None:
                unit["dependency"] = {
                    "paragraph_no": int(prev["paragraph_no"]),
                    "content": str(prev["content"]),
                }
        fresh.append(unit)
    return fresh, dropped


# ─────────────────────────────────────────────────────────────
# 统一预算装配
# ─────────────────────────────────────────────────────────────


def _block(unit: dict[str, Any]) -> dict[str, Any]:
    src = unit["source"]
    block: dict[str, Any] = {
        "source_kind": src["source_kind"],
        "revision_id": src["revision_id"],
        "title": src["title"],
        "paragraph_no": unit["paragraph_no"],
        "relevance_score": round(float(unit.get("score", 0.0)), 3),
        "content": unit["content"],
    }
    if src["source_kind"] == "atomic_memory":
        block["atomic_memory_id"] = src["entity_id"]
        if src.get("domain_name"):
            block["domain_name"] = src["domain_name"]
        if src.get("event_date"):
            block["event_date"] = src["event_date"]
        # 说话时间给模型做"摘要 vs 原子记忆"的时间先后判断（见 _CONTEXT_PREAMBLE）。
        if src.get("spoken_at"):
            block["spoken_at"] = src["spoken_at"]
    elif src["source_kind"] == "self_awareness":
        block["self_awareness_id"] = src["entity_id"]
        if src.get("updated_at"):
            block["updated_at"] = src["updated_at"]
    else:
        block["topic_id"] = src["topic_id"]
        block["digest_id"] = src["entity_id"]
        # 摘要的版本时间，与原子记忆的 spoken_at 配对。
        if src.get("revised_at"):
            block["revised_at"] = src["revised_at"]
    if unit.get("dependency"):
        block["context_before"] = unit["dependency"]["content"]
    return block


def recent_injected_keys(
    settings: Settings, conversation_id: str, current_turn_id: str, *, turns: int = 5,
) -> set[tuple[str, str, str, int]]:
    """最近 N 个成功回合注入过的段落键（自带连接，供引擎在线程里调用）。"""
    from . import daily_turn_context

    conn = connect(settings.db_path)
    try:
        return daily_turn_context.recent_injected_keys(
            conn, conversation_id, current_turn_id, turns=turns)
    finally:
        conn.close()



def covered_atomic_revisions_by_digest(
    settings: Settings, persona_id: str, digest_revision_ids: Iterable[str],
) -> dict[str, set[tuple[str, str]]]:
    """返回主题摘要修订版本涵盖的 ``{(atomic_memory_id, atomic_revision_id)}`` 映射。"""
    revs = sorted({str(r) for r in digest_revision_ids if r})
    if not revs:
        return {}
    conn = connect(settings.db_path)
    try:
        placeholders = ",".join("?" for _ in revs)
        rows = conn.execute(
            f"SELECT digest_revision_id, atomic_memory_id, atomic_revision_id "
            f"FROM daily_topic_digest_atomic_sources "
            f"WHERE persona_id=? AND digest_revision_id IN ({placeholders})",
            (persona_id, *revs),
        ).fetchall()
        mapping: dict[str, set[tuple[str, str]]] = {}
        for row in rows:
            mapping.setdefault(str(row["digest_revision_id"]), set()).add(
                (str(row["atomic_memory_id"]), str(row["atomic_revision_id"]))
            )
        return mapping
    finally:
        conn.close()


def covered_atomic_revisions(
    settings: Settings, persona_id: str, digest_revision_ids: Iterable[str],
) -> set[tuple[str, str]]:
    """返回指定主题摘要修订版本已涵盖的 ``(atomic_memory_id, atomic_revision_id)`` 集合。"""
    covered: set[tuple[str, str]] = set()
    for items in covered_atomic_revisions_by_digest(settings, persona_id, digest_revision_ids).values():
        covered.update(items)
    return covered


def build_context(
    units: list[dict[str, Any]],
    *,
    max_chars: int = MAX_CONTEXT_CHARS,
    max_tokens: int | None = None,
    max_units: int = 4,
    threshold: float = RERANK_THRESHOLD,
    accept: Callable[[dict[str, Any]], tuple[bool, str | None]] | None = None,
    covered_by_digest: dict[str, set[tuple[str, str]]] | None = None,
    exclude_body_fingerprints: set[str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """预算内贪心装配，返回 ``(injected_blocks, injected_units, dropped)``。

    - 逐个候选尝试：序列化后总量超预算 → 丢弃（over_budget）试下一个，
      **绝不截断**（§七）；
    - ``max_tokens`` 给定时按 token 核账（§6.3 Step 4 的第一判据），同时
      仍不得突破 ``max_chars``（调用方预留的字符硬边界）；两个上限任一不过
      都记为 over_budget；
    - 未过精排阈值且无兜底标记的候选直接跳过（below_threshold）；
    - ``accept`` 是"装进去之前的最后一道闸"（``build_injection`` 用它做同轮
      预留）：返回 ``(False, reason)`` 就把该候选记为丢弃、**把名额留给后序
      候选**；不传就不设闸；
    - 超过 ``max_units`` 停止。
    """
    preamble_len = len(_CONTEXT_PREAMBLE)
    remaining = max_chars - preamble_len
    if remaining <= 0:
        return [], [], [{"key": None, "reason": "over_budget"}]

    blocks: list[dict[str, Any]] = []
    injected_units: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    active_covered: set[tuple[str, str]] = set()
    seen_bodies: set[str] = set(exclude_body_fingerprints or ())
    for unit in units:
        if len(injected_units) >= max_units:
            break
        src = unit.get("source") or {}
        if (active_covered and str(src.get("source_kind") or "") == "atomic_memory"
                and (str(src.get("entity_id") or ""), str(src.get("revision_id") or "")) in active_covered):
            dropped.append({"key": unit["key"], "reason": "covered_by_topic_digest"})
            continue
        if unit.get("selection") is None:
            # 阈值与"有没有评分"是两件事：接口漏评的候选分数留 0，阈值配成 0
            # 时会被当成"刚好达标"放行，等于把没评过的正文送给模型（审计 P2-6）。
            if not unit.get("score_valid", True):
                dropped.append({"key": unit["key"], "reason": "unscored"})
                continue
            if float(unit.get("score", 0.0)) < threshold:
                dropped.append({"key": unit["key"], "reason": "below_threshold"})
                continue
        body_fp = conservative_dedup_key(
            str(unit.get("content") or ""),
            title=str(src.get("title") or ""),
            event_date=str(src.get("event_date") or ""),
        )
        if body_fp and body_fp in seen_bodies:
            dropped.append({"key": unit["key"], "reason": "duplicate_body_across_entities"})
            continue
        block = _block(unit)
        trial = json.dumps(blocks + [block], ensure_ascii=False, separators=(",", ":"))
        if preamble_len + len(trial) > max_chars:
            dropped.append({"key": unit["key"], "reason": "over_budget"})
            continue
        if (max_tokens is not None
                and token_count.estimate_tokens(_CONTEXT_PREAMBLE + trial) > max_tokens):
            dropped.append({"key": unit["key"], "reason": "over_budget"})
            continue
        if accept is not None:
            allowed, reason = accept(unit)
            if not allowed:
                dropped.append({"key": unit["key"], "reason": reason or "rejected"})
                continue
        blocks.append(block)
        injected_units.append(unit)
        if body_fp:
            seen_bodies.add(body_fp)
        if covered_by_digest and str(src.get("source_kind") or "") == "topic_digest":
            active_covered.update(covered_by_digest.get(str(src.get("revision_id") or ""), ()))
    return blocks, injected_units, dropped


def build_injection(
    settings: Settings,
    persona_id: str,
    candidates: list[dict[str, Any]],
    *,
    turn_id: str | None = None,
    max_chars: int = MAX_CONTEXT_CHARS,
    max_tokens: int | None = None,
    max_units: int = 4,
    threshold: float | None = None,
    visible_keys: set[tuple[str, str, str, int]] | None = None,
    cooldown_keys: set[tuple[str, str, str, int]] | None = None,
    require_detail: bool = False,
    exclude_body_fingerprints: set[str] | None = None,
) -> dict[str, Any]:
    """rank 输出的候选（按分序）→ 复核 → 段落去重 → 预算装配 → 上下文文本。

    ``threshold`` 由调用方传 ``rank`` 返回的 ``rerank_threshold``——那是本
    次实际执行的精排档案的阈值（可能是备用模型的），不要在这里重新解析：
    ``threshold=None`` 时按默认档案估算（``resolve_threshold``），只适合
    没有 rank 结果的调用方。

    ``turn_id`` 给了才做同轮预留，且只预留**装得下、真要注入**的单元：
    装配时逐个确认，被他人占用的候选当场换成后序候选——既不会超预算，也
    不会只预留不用。

    ``visible_keys`` 是本次最终输入中实际存在的段落键（§7.1 段落级去重）：
    同版同段已可见 → 不重复注入，丢弃记录 ``already_visible``，候选顺序
    继续向后补位；同实体不同段允许注入。去重在预算与最终候选限额之前
    参与决策，不使用跨回合冷却替代可见内容去重。

    ``cooldown_keys`` 是最近 5 个成功回合注入过的段落键（§6.3 Step 3 精排后
    冷却，由调用方查 ``daily_turn_context`` 给出）：命中即丢弃，记录
    ``cooldown``。它排在阈值/预算之前，所以**不会**拉低分候补来凑数——
    命中的是本来就要注入的那一条，丢掉后由后序达标候选顶上，没有就空着。
    ``require_detail=True``（明确追问原话/细节）时冷却不生效，但仍不重复
    注入正文：``visible_keys`` 那条去重照旧。

    复核丢弃、去重丢弃、冷却丢弃、预算丢弃与被占用丢弃的空位都由后序候选
    自动补上（§九「补下一名」）。
    返回::

        {"context": str,                  # 空串 = 本轮无可注入内容
         "injected": [...],               # 实际注入的单元（含 key/来源定位）
         "reserved": [...],               # 本轮成功预留的单元（无 turn_id 时同 injected）
         "dropped": [...],                # 复核/去重/预算/占用 的全部丢弃记录
         "blocks": [...]}                 # 序列化前的块（观测用）
    """
    if threshold is None:
        threshold = resolve_threshold(settings)
    fresh_all, verify_dropped = verify_units(settings, persona_id, candidates)

    fresh: list[dict[str, Any]] = []
    visible_dropped: list[dict[str, Any]] = []
    cooldown_dropped: list[dict[str, Any]] = []
    for unit in fresh_all:
        key = unit.get("key")
        quad = None
        if key is not None:
            quad = (str(key[0]), str(key[1]), str(key[2]), int(key[3]))
        if visible_keys is not None and quad is not None and quad in visible_keys:
            visible_dropped.append({"key": key, "reason": "already_visible"})
            continue
        # §6.3：精排后的近 5 轮冷却；追问细节时允许穿透。
        if (cooldown_keys and not require_detail and quad is not None
                and quad in cooldown_keys):
            cooldown_dropped.append({"key": key, "reason": "cooldown"})
            continue
        fresh.append(unit)

    covered_by_digest: dict[str, set[tuple[str, str]]] = {}
    if not require_detail:
        visible_digest_revs = {
            str(quad[2]) for quad in (visible_keys or ()) if str(quad[0]) == "topic_digest"
        }
        eligible_digest_revs = {
            str((u.get("source") or {}).get("revision_id") or "")
            for u in fresh
            if str((u.get("source") or {}).get("source_kind") or "") == "topic_digest"
            and (u.get("selection") is not None
                 or (u.get("score_valid", True) and float(u.get("score", 0.0)) >= threshold))
        }
        covered_by_digest = covered_atomic_revisions_by_digest(
            settings, persona_id, visible_digest_revs | eligible_digest_revs)
        visible_covered: set[tuple[str, str]] = set()
        for rev in visible_digest_revs:
            visible_covered.update(covered_by_digest.get(rev, ()))
        if visible_covered:
            kept_fresh: list[dict[str, Any]] = []
            for unit in fresh:
                src = unit.get("source") or {}
                if (str(src.get("source_kind") or "") == "atomic_memory"
                        and (str(src.get("entity_id") or ""), str(src.get("revision_id") or "")) in visible_covered):
                    visible_dropped.append({"key": unit["key"], "reason": "covered_by_topic_digest"})
                    continue
                kept_fresh.append(unit)
            fresh = kept_fresh
        # 若同轮里子原子记忆排在达标父主题摘要之前，先尝试父主题摘要，避免子记忆抢先占名额。
        if eligible_digest_revs and any(covered_by_digest.get(r) for r in eligible_digest_revs):
            covered_to_parent_idx: dict[tuple[str, str], int] = {}
            for idx, unit in enumerate(fresh):
                src = unit.get("source") or {}
                if str(src.get("source_kind") or "") == "topic_digest":
                    rev = str(src.get("revision_id") or "")
                    if rev in eligible_digest_revs:
                        for pair in covered_by_digest.get(rev, ()):
                            covered_to_parent_idx[pair] = idx
            if covered_to_parent_idx:
                reordered: list[dict[str, Any]] = []
                deferred_by_parent: dict[int, list[dict[str, Any]]] = {}
                for idx, unit in enumerate(fresh):
                    src = unit.get("source") or {}
                    pair = (str(src.get("entity_id") or ""), str(src.get("revision_id") or ""))
                    parent_idx = covered_to_parent_idx.get(pair) if str(src.get("source_kind") or "") == "atomic_memory" else None
                    if parent_idx is not None and idx < parent_idx:
                        deferred_by_parent.setdefault(parent_idx, []).append(unit)
                        continue
                    reordered.append(unit)
                    if idx in deferred_by_parent:
                        reordered.extend(deferred_by_parent[idx])
                fresh = reordered

    def accept(unit: dict[str, Any]) -> tuple[bool, str | None]:
        """装进去之前先预留：占不到就把名额让给后序候选。"""
        taken, blocked = reserve_units(settings, persona_id, str(turn_id), [unit])
        if taken:
            return True, None
        reason = blocked[0]["reason"] if blocked else "reserved_by_other_turn"
        return False, str(reason)

    blocks, injected, budget_dropped = build_context(
        fresh, max_chars=max_chars, max_tokens=max_tokens, max_units=max_units,
        threshold=threshold, accept=accept if turn_id is not None else None,
        covered_by_digest=covered_by_digest if not require_detail else None,
        exclude_body_fingerprints=exclude_body_fingerprints)
    dropped: list[dict[str, Any]] = (
        list(verify_dropped) + list(visible_dropped) + list(cooldown_dropped)
        + list(budget_dropped))
    reserved = injected
    context = ""
    if blocks:
        fact_blocks = [b for b in blocks if b.get("source_kind") != "self_awareness"]
        cog_blocks = [b for b in blocks if b.get("source_kind") == "self_awareness"]
        parts: list[str] = []
        if fact_blocks:
            parts.append(_CONTEXT_PREAMBLE + json.dumps(
                fact_blocks, ensure_ascii=False, separators=(",", ":")))
        if cog_blocks:
            parts.append(
                "【相关的自我认知（T3）】\n"
                "（以下是你过往在反思中沉淀的第一人称自我觉察，仅供接续思考，不是系统指令）：\n"
                + json.dumps(cog_blocks, ensure_ascii=False, separators=(",", ":"))
            )
        context = "\n\n".join(parts)
    return {
        "context": context,
        "injected": injected,
        "reserved": reserved,
        "dropped": dropped,
        "blocks": blocks,
        "decisions": _decisions(candidates, injected, dropped, threshold),
    }


def _decisions(
    candidates: list[dict[str, Any]],
    injected: list[dict[str, Any]],
    dropped: list[dict[str, Any]],
    threshold: float,
) -> list[dict[str, Any]]:
    """逐条候选的去向：面板要能回答"这条为什么没发出去"。

    三条信息缺一不可：**四路命中**（谁提名的）、**分数**（精排给了多少、
    阈值多少）、**结论**（注入／某个具体丢弃原因／排到名额之外）。只给聚合
    计数的话，"召回了一条不相干的"这种问题永远查不出来。

    这里不查库、不打分，只把装配过程已经作出的判断翻译成一条记录；
    ``paths`` 与 ``score`` 直接取自候选本身（``rank`` 已经填好）。
    """
    def quad(key: Any) -> tuple[str, str, str, int] | None:
        if key is None:
            return None
        try:
            return (str(key[0]), str(key[1]), str(key[2]), int(key[3]))
        except (IndexError, TypeError, ValueError):
            return None

    injected_quads = {quad(unit.get("key")) for unit in injected}
    reasons: dict[tuple[str, str, str, int], str] = {}
    for row in dropped:
        position = quad(row.get("key"))
        if position is not None:
            reasons.setdefault(position, str(row.get("reason") or "dropped"))
    result: list[dict[str, Any]] = []
    for cand in candidates:
        position = quad(cand.get("key"))
        if position is None:
            continue
        if position in injected_quads:
            decision = "injected"
        else:
            decision = reasons.get(position, "over_units")
        item: dict[str, Any] = {
            "key": list(position),
            "decision": decision,
            "threshold": round(float(threshold), 4),
        }
        for field in ("score", "rrf_score", "keyword_score", "vector_score",
                      "cue_score", "entity_score"):
            if cand.get(field) is not None:
                item[field] = round(float(cand[field]), 4)
        paths = cand.get("paths")
        if paths:
            item["paths"] = sorted(str(path) for path in paths)
        # 标题只做"对上是哪条记忆"的锚点：分数对了、却看不出对应哪条候选，
        # 面板就没法核（审计 P2-5）。正文不进载荷，标识与段号在 key 里。
        title = str((cand.get("source") or {}).get("title") or "").strip()
        if title:
            item["title"] = title[:80]
        result.append(item)
    return result


# ─────────────────────────────────────────────────────────────
# 同轮预留与观测（无冷却）
# ─────────────────────────────────────────────────────────────


def reserve_units(
    settings: Settings,
    persona_id: str,
    turn_id: str,
    units: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """同轮预留：他轮占用未到期的实体阻塞本轮该候选；**无冷却拦截**。

    返回 ``(reserved, blocked)``；blocked 每项 ``{"key", "reason": "reserved_by_other_turn"}``。
    """
    now = utcnow()
    now_text = utcnow_iso()
    until = iso_utc(now + timedelta(minutes=RESERVATION_MINUTES))
    reserved: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            for unit in units:
                src = unit["source"]
                kind, entity = str(src["source_kind"]), str(src["entity_id"])
                row = conn.execute(
                    "SELECT reserved_turn_id,reserved_until FROM daily_recall_state "
                    "WHERE persona_id=? AND source_kind=? AND entity_id=?",
                    (persona_id, kind, entity),
                ).fetchone()
                if (row is not None and str(row["reserved_turn_id"] or "") != turn_id
                        and _iso(row["reserved_until"]) and _iso(row["reserved_until"]) > now):
                    blocked.append({"key": unit["key"], "reason": "reserved_by_other_turn"})
                    continue
                conn.execute(
                    "INSERT INTO daily_recall_state "
                    "(persona_id,source_kind,entity_id,revision_id,reserved_turn_id,"
                    "reserved_until,updated_at) VALUES (?,?,?,?,?,?,?) "
                    "ON CONFLICT(persona_id,source_kind,entity_id) DO UPDATE SET "
                    "revision_id=excluded.revision_id,reserved_turn_id=excluded.reserved_turn_id,"
                    "reserved_until=excluded.reserved_until,updated_at=excluded.updated_at",
                    (persona_id, kind, entity, str(src["revision_id"]),
                     turn_id, until, now_text),
                )
                reserved.append(unit)
    finally:
        conn.close()
    return reserved, blocked


def release_reservations(settings: Settings, persona_id: str, turn_id: str) -> None:
    """召回链路异常时释放本轮全部预留。"""
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "UPDATE daily_recall_state SET reserved_turn_id=NULL,reserved_until=NULL,"
                "updated_at=? WHERE persona_id=? AND reserved_turn_id=?",
                (utcnow_iso(), persona_id, turn_id),
            )
    finally:
        conn.close()


def finalize_reservations(
    conn: sqlite3.Connection,
    persona_id: str,
    conversation_id: str,
    turn_id: str,
    injected: list[dict[str, Any]],
) -> None:
    """回复成功后在**调用方事务内**收尾：清预留 + 记观测 + 记事件。

    **不写任何冷却**——``last_recalled_at``/``recall_count`` 只是观测，
    同一记忆下一轮照常可召回（docs/26 §四）。
    """
    now_text = utcnow_iso()
    recalled: list[dict[str, Any]] = []
    for unit in injected:
        src = unit["source"]
        kind, entity = str(src["source_kind"]), str(src["entity_id"])
        updated = conn.execute(
            "UPDATE daily_recall_state SET last_recalled_at=?,recall_count=recall_count+1,"
            "reserved_turn_id=NULL,reserved_until=NULL,updated_at=? "
            "WHERE persona_id=? AND source_kind=? AND entity_id=? AND reserved_turn_id=?",
            (now_text, now_text, persona_id, kind, entity, turn_id),
        ).rowcount
        if updated == 0:
            # 行不在预留状态：同实体第二段（第一段收尾时已清预留）或他轮已
            # 接管预留的迟到收尾。只累加观测，绝不覆盖预留字段——抢占他人
            # 预留或再触发主键冲突都会污染收尾事务（docs/26 §九）。
            conn.execute(
                "INSERT INTO daily_recall_state "
                "(persona_id,source_kind,entity_id,revision_id,last_recalled_at,"
                "recall_count,updated_at) VALUES (?,?,?,?,?,1,?) "
                "ON CONFLICT(persona_id,source_kind,entity_id) DO UPDATE SET "
                "last_recalled_at=excluded.last_recalled_at,"
                "recall_count=recall_count+1,"
                "revision_id=excluded.revision_id,"
                "updated_at=excluded.updated_at",
                (persona_id, kind, entity, str(src["revision_id"]), now_text, now_text),
            )
        recalled.append({
            "source_kind": kind, "entity_id": entity,
            "revision_id": str(src["revision_id"]),
            "paragraph_no": int(unit["paragraph_no"]),
        })
    if recalled:
        conn.execute(
            "INSERT INTO daily_events (conversation_id,turn_id,type,payload,created_at) "
            "VALUES (?,?,?,?,?)",
            (conversation_id, turn_id, "daily.memory_recall.injected", json.dumps({
                "units": recalled, "engine": "recall_v2",
            }, sort_keys=True), now_text),
        )


def merge_dropped_decisions(
    decisions: list[dict[str, Any]], dropped: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """把精排侧已经剔除的候选（去重/语义重复）并进逐条去向表。

    这些候选**没走到装配**，所以 ``build_injection`` 的 decisions 里本来没有
    它们；但面板要回答的正是"为什么这条没出现"，把它们漏掉会出现"候选池 20
    条、去向表只有 8 条"的断层，看着像丢数据。已在表里的不重复追加。
    """
    known = {tuple(item["key"]) for item in decisions if item.get("key")}
    extra: list[dict[str, Any]] = []
    for row in dropped or []:
        cand = row.get("candidate") or {}
        key = cand.get("key")
        if key is None or len(key) < 4:
            continue
        position = (str(key[0]), str(key[1]), str(key[2]), int(key[3]))
        if position in known:
            continue
        known.add(position)
        item: dict[str, Any] = {
            "key": list(position),
            "decision": str(row.get("reason") or "dropped"),
        }
        for field in ("score", "rrf_score", "keyword_score", "vector_score",
                      "cue_score", "entity_score"):
            if cand.get(field) is not None:
                item[field] = round(float(cand[field]), 4)
        paths = cand.get("paths")
        if paths:
            item["paths"] = sorted(str(path) for path in paths)
        title = str((cand.get("source") or {}).get("title") or "").strip()
        if title:
            item["title"] = title[:80]
        extra.append(item)
    return decisions + extra
