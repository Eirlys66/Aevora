"""轻量常驻层：``[背景浮现]``（Phase 3 §6.2）。

与精准层（``daily_recall_retrieval`` 四路提名 + 精排）的分工：

- 常驻层只做**弱浮现**：当前话题弱相关的旧原子记忆（原始余弦 ≥ 0.65，
  2026-12-05 由实验初值 0.55 上调）最多 3 条，再用近 3 天高重要度补 1~2 条；
- 宁缺毋滥：一条都不达标就带 0 条，绝不为了"有内容"下调门槛；
- 排除 ``visible_keys`` 与 ``private`` 域；``surfaced_ids`` 只记**实际装进
  上下文**的条目——预算装不下的不算浮现（§6.2）。

分数口径：全部走 ``raw_cosine``（``[-1, 1]``），与精排的 0–1 分数各自独立
校准，互不换算（§6.1）。线索向量优先，没有线索向量时回落到该记忆当前
修订的段落正文向量；两者都缺只是这一条不参与弱浮现，不影响其他条目。
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from ..config import Settings
from ..db import connect
from . import token_count
from .daily_recall_shared import atomic_dedup_key, raw_cosine
from .daily_recall_index import EMBED_RECIPE_VERSION, split_passages

log = logging.getLogger("aevora.daily.recall_surface")

#: 整块上限（条）：按当前配置收紧为最多 1 条（优先话题弱相关，否则近 3 天高重要度补位）。
MAX_SURFACE_ITEMS = 1
#: 弱浮现单类上限。
MAX_TOPIC_ITEMS = 1
#: 高重要度补充上限。
MAX_RECENT_ITEMS = 1
#: 参与弱浮现的候选上限（按说话时间倒序取）。
#: 弱浮现要对全池算余弦，向量 JSON 逐条解析是 O(pool)；个人记忆量级远低于
#: 这个上限，只有异常膨胀时才会截断——那时最早的一批不再参与浮现，但仍可
#: 被精准层召回，所以是"少浮现"而不是"丢记忆"。
MAX_CANDIDATE_MEMORIES = 2000

_PREAMBLE = (
    "· 脑海里顺带浮现的旧印象（只作理解底色的参考，不必刻意主动提起）：\n"
)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _cutoff(days: int) -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=days)


def _parse_time(value: Any) -> datetime | None:
    """宽松解析 ``spoken_at``：设备/模型写入的时间格式不保证带时区。

    解析不出来就返回 ``None``——该条不参与"近 N 天高重要度"补充（弱浮现
    仍可命中），不因为一个脏时间戳把整块浮现废掉。
    """
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _load_vectors(conn, persona_id: str, model: str) -> dict[tuple[str, str], list[list[float]]]:
    """按 (记忆, 修订) 收集可用的派生向量：线索向量 + 当前段落正文向量。"""
    vectors: dict[tuple[str, str], list[list[float]]] = {}

    def _add(entity_id: Any, revision_id: Any, dimensions: Any, vector_json: Any) -> None:
        try:
            vector = [float(v) for v in json.loads(vector_json)]
        except (TypeError, ValueError):
            return
        if not vector or len(vector) != int(dimensions):
            return
        key = (str(entity_id), str(revision_id))
        vectors.setdefault(key, []).append(vector)

    for row in conn.execute(
        # 配方过滤：浮现也要用与查询向量同一把尺子量，否则切配方后旧向量
        # 会继续命中并进上下文（审计 P2-4）。
        "SELECT atomic_memory_id, revision_id, dimensions, vector_json "
        "FROM daily_recall_cue_embeddings "
        "WHERE persona_id=? AND model=? AND recipe_version=?",
        (persona_id, model, EMBED_RECIPE_VERSION),
    ):
        _add(row["atomic_memory_id"], row["revision_id"], row["dimensions"], row["vector_json"])

    for row in conn.execute(
        "SELECT p.entity_id, p.revision_id, e.dimensions, e.vector_json "
        "FROM daily_recall_passages p "
        "JOIN daily_recall_passage_embeddings e ON e.passage_id = p.id "
        "WHERE p.persona_id=? AND p.source_kind='atomic_memory' "
        "AND p.state='active' AND e.model=? AND e.recipe_version=?",
        (persona_id, model, EMBED_RECIPE_VERSION),
    ):
        _add(row["entity_id"], row["revision_id"], row["dimensions"], row["vector_json"])

    return vectors


def _candidate_rows(conn, persona_id: str) -> list[Any]:
    return conn.execute(
        "SELECT m.id AS atomic_memory_id, m.current_revision_id, m.spoken_at, "
        "r.content, r.content_sha256, r.event_date, r.importance, "
        "d.name AS domain_name "
        "FROM daily_atomic_memories m "
        "JOIN daily_domains d ON d.id = m.domain_id "
        "JOIN daily_atomic_memory_revisions r ON r.id = m.current_revision_id "
        "WHERE m.persona_id=? AND m.status='active' AND r.state='current' "
        "AND COALESCE(d.system_key,'')<>'private' "
        "ORDER BY m.spoken_at DESC, m.id DESC LIMIT ?",
        (persona_id, MAX_CANDIDATE_MEMORIES),
    ).fetchall()


def _block(item: dict[str, Any], reason: str) -> dict[str, Any]:
    block: dict[str, Any] = {
        "source_kind": "atomic_memory",
        "atomic_memory_id": item["atomic_memory_id"],
        "revision_id": item["revision_id"],
        "domain_name": item["domain_name"],
        "content": item["content"],
        "importance": round(float(item["importance"]), 3),
        "surfaced_by": reason,
    }
    if item.get("event_date"):
        block["event_date"] = item["event_date"]
    if item.get("score") is not None:
        block["relevance_score"] = round(float(item["score"]), 3)
    return block


def build_surface(
    settings: Settings,
    persona_id: str,
    *,
    query_vector: list[float] | None = None,
    embedding_model: str = "",
    visible_keys: set[tuple[str, str, str, int]] | None = None,
    exclude_atomic_ids: tuple[str, ...] | set[str] | None = None,
    exclude_body_fingerprints: set[str] | None = None,
    max_tokens: int | None = None,
) -> dict[str, Any]:
    """装配 ``[背景浮现]``。返回::

        {"context": str,            # 空串 = 本轮不浮现
         "surfaced": [...],         # 实际装入上下文的条目（含分数与理由）
         "keys": set(...),          # 这些条目当前修订的**全部**段落键
         "dropped": [...],          # 被排除/超预算的条目及原因
         "mode": "empty" | "weak" | "recent" | "weak+recent"}

    本函数不抛异常到调用方之外：任何读取失败都按"本轮不浮现"处理——常驻
    层是背景底色，坏了不能挡住聊天（与 §九 同一口径）。
    """
    max_tokens = int(max_tokens if max_tokens is not None else
                     getattr(settings, "recall_surface_max_tokens", 1200))
    min_cosine = float(getattr(settings, "recall_surface_min_cosine", 0.65))
    recent_days = int(getattr(settings, "recall_surface_recent_days", 3))
    recent_importance = float(getattr(settings, "recall_surface_recent_importance", 0.9))
    recent_min_cosine = float(getattr(settings, "recall_surface_recent_min_cosine", 0.55))
    excluded = {str(item) for item in (exclude_atomic_ids or ())}
    excluded_body_fps = {str(fp) for fp in (exclude_body_fingerprints or ()) if fp}
    visible_atomic = {
        str(quad[1]) for quad in (visible_keys or ()) if str(quad[0]) == "atomic_memory"
    }

    result: dict[str, Any] = {
        "context": "", "surfaced": [], "keys": set(), "dropped": [], "mode": "empty",
    }

    conn = connect(settings.db_path)
    try:
        rows = _candidate_rows(conn, persona_id)
        vectors = (_load_vectors(conn, persona_id, embedding_model)
                   if query_vector and embedding_model else {})
    except Exception:  # noqa: BLE001 —— 常驻层故障不阻断聊天
        log.exception("背景浮现读取失败；persona_id=%s", persona_id)
        return result
    finally:
        conn.close()

    candidates: list[dict[str, Any]] = []
    for row in rows:
        atomic_id = str(row["atomic_memory_id"])
        content = str(row["content"])
        if atomic_id in excluded:
            result["dropped"].append({"atomic_memory_id": atomic_id, "reason": "already_injected"})
            continue
        if atomic_id in visible_atomic:
            result["dropped"].append({"atomic_memory_id": atomic_id, "reason": "already_visible"})
            continue
        body_fp = atomic_dedup_key(
            content,
            domain_name=str(row["domain_name"] or ""),
            event_date=str(row["event_date"] or ""),
        )
        if body_fp and body_fp in excluded_body_fps:
            result["dropped"].append({
                "atomic_memory_id": atomic_id, "reason": "duplicate_body_across_entities"})
            continue
        if _sha256_text(content) != str(row["content_sha256"]):
            # 正文与哈希不符：不注入无法核验的内容（与精准层同一铁律）。
            result["dropped"].append({"atomic_memory_id": atomic_id, "reason": "unverifiable"})
            continue
        revision_id = str(row["current_revision_id"])
        score = None
        if query_vector:
            best = max((raw_cosine(query_vector, v)
                        for v in vectors.get((atomic_id, revision_id), [])), default=None)
            score = best
        candidates.append({
            "atomic_memory_id": atomic_id,
            "revision_id": revision_id,
            "content": content,
            "domain_name": str(row["domain_name"]),
            "event_date": row["event_date"],
            "spoken_at": str(row["spoken_at"] or ""),
            "importance": float(row["importance"]),
            "score": score,
        })

    weak = sorted(
        (item for item in candidates
         if item["score"] is not None and float(item["score"]) >= min_cosine),
        key=lambda item: (-float(item["score"]), item["atomic_memory_id"]),
    )[:MAX_TOPIC_ITEMS]

    picked_ids = {item["atomic_memory_id"] for item in weak}
    cutoff = _cutoff(recent_days)
    recent_pool = []
    for item in candidates:
        if item["atomic_memory_id"] in picked_ids:
            continue
        if float(item["importance"]) < recent_importance:
            continue
        spoken = _parse_time(item["spoken_at"])
        if spoken is None or spoken < cutoff:
            continue
        if item["score"] is None or float(item["score"]) < recent_min_cosine:
            result["dropped"].append({
                "atomic_memory_id": item["atomic_memory_id"],
                "reason": "recent_low_relevance",
            })
            continue
        recent_pool.append(item)
    recent_pool.sort(
        key=lambda item: (-float(item["importance"]), item["spoken_at"], item["atomic_memory_id"]))
    recent = recent_pool[:MAX_RECENT_ITEMS]

    blocks: list[dict[str, Any]] = []
    surfaced: list[tuple[dict[str, Any], str]] = []
    seen_surface_fps: set[str] = set(excluded_body_fps)
    for item, reason in ([(item, "weak_topic") for item in weak]
                         + [(item, "recent_important") for item in recent]):
        if len(blocks) >= MAX_SURFACE_ITEMS:
            result["dropped"].append({
                "atomic_memory_id": item["atomic_memory_id"], "reason": "over_items"})
            continue
        item_fp = atomic_dedup_key(
            str(item.get("content") or ""),
            domain_name=str(item.get("domain_name") or ""),
            event_date=str(item.get("event_date") or ""),
        )
        if item_fp and item_fp in seen_surface_fps:
            result["dropped"].append({
                "atomic_memory_id": item["atomic_memory_id"],
                "reason": "duplicate_body_across_entities",
            })
            continue
        block = _block(item, reason)
        trial = json.dumps(blocks + [block], ensure_ascii=False, separators=(",", ":"))
        if token_count.estimate_tokens(_PREAMBLE + trial) > max_tokens:
            # 装不下就跳过这一条试下一条（不截断），已装下的照常保留。
            result["dropped"].append({
                "atomic_memory_id": item["atomic_memory_id"], "reason": "over_budget"})
            continue
        blocks.append(block)
        surfaced.append((item, reason))
        if item_fp:
            seen_surface_fps.add(item_fp)

    if not blocks:
        return result

    keys: set[tuple[str, str, str, int]] = set()
    for item, _reason in surfaced:
        for para in split_passages(item["content"]):
            keys.add(("atomic_memory", item["atomic_memory_id"], item["revision_id"],
                      int(para["paragraph_no"])))

    result.update({
        "context": _PREAMBLE + json.dumps(blocks, ensure_ascii=False, separators=(",", ":")),
        # 原始块留着给 revalidate() 复核后重建上下文用（它不是对外契约，
        # 面板与事件只读 surfaced / dropped / keys）。
        "_blocks": blocks,
        "surfaced": [
            {"atomic_memory_id": item["atomic_memory_id"],
             "revision_id": item["revision_id"],
             "surfaced_by": reason,
             "score": None if item["score"] is None else round(float(item["score"]), 3),
             "tokens": token_count.estimate_tokens(item["content"])}
            for item, reason in surfaced
        ],
        "keys": keys,
        "mode": "+".join(
            part for part, flag in (
                ("weak", any(reason == "weak_topic" for _i, reason in surfaced)),
                ("recent", any(reason == "recent_important" for _i, reason in surfaced)),
            ) if flag
        ),
    })
    return result


def revalidate(
    settings: Settings, persona_id: str, surface: dict[str, Any], *,
    exclude_atomic_revisions: set[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """发送前的现况复核：浮现是"先装好、再等模型调用返回"的。

    装配到出站之间隔着路由与精排两次模型调用（几秒到几十秒）。这段时间里记忆
    可能被归档、换版或移进私密域——**移进私密域尤其不能靠"刚查过是公开的"
    放行**，那正是私密域隔离要防的窗口（审计 P1-3）。逐条按当前库状态复核，
    掉队的从块里剔除并重建上下文；全部掉队就返回空上下文（等价本轮不浮现）。

    没有 ``_blocks``（外部构造的 surface 或旧形状）时原样返回，不做猜测。
    """
    blocks = list(surface.get("_blocks") or [])
    surfaced = list(surface.get("surfaced") or [])
    if not blocks or not surfaced or len(blocks) != len(surfaced):
        return surface
    dropped = list(surface.get("dropped") or [])
    kept_blocks: list[dict[str, Any]] = []
    kept_items: list[dict[str, Any]] = []
    conn = connect(settings.db_path)
    try:
        for block, item in zip(blocks, surfaced):
            atomic_id = str(item.get("atomic_memory_id") or "")
            rev_id = str(item.get("revision_id") or "")
            if exclude_atomic_revisions and (atomic_id, rev_id) in exclude_atomic_revisions:
                dropped.append({"atomic_memory_id": atomic_id, "reason": "covered_by_topic_digest"})
                continue
            try:
                row = conn.execute(
                    "SELECT m.status, m.current_revision_id, "
                    "COALESCE(d.system_key,'') AS system_key "
                    "FROM daily_atomic_memories m JOIN daily_domains d ON d.id = m.domain_id "
                    "WHERE m.id=? AND m.persona_id=?",
                    (atomic_id, persona_id),
                ).fetchone()
            except Exception:  # noqa: BLE001 —— 复核不了就不发，宁缺勿错
                row = None
                reason = "read_failed"
            else:
                reason = None
                if row is None:
                    reason = "vanished"
                elif str(row["system_key"]) == "private":
                    reason = "private"
                elif str(row["status"]) != "active":
                    reason = "not_active"
                elif str(row["current_revision_id"] or "") != str(item.get("revision_id") or ""):
                    reason = "stale_revision"
            if reason:
                dropped.append({"atomic_memory_id": atomic_id, "reason": reason})
                continue
            kept_blocks.append(block)
            kept_items.append(item)
    finally:
        conn.close()
    if len(kept_items) == len(surfaced):
        return surface
    keys: set[tuple[str, str, str, int]] = set()
    for block in kept_blocks:
        for para in split_passages(str(block["content"])):
            keys.add(("atomic_memory", str(block["atomic_memory_id"]),
                      str(block["revision_id"]), int(para["paragraph_no"])))
    context = (_PREAMBLE + json.dumps(kept_blocks, ensure_ascii=False, separators=(",", ":"))
               if kept_blocks else "")
    return {
        **surface,
        "_blocks": kept_blocks,
        "surfaced": kept_items,
        "keys": keys,
        "context": context,
        "dropped": dropped,
        "mode": str(surface.get("mode") or "empty") if kept_blocks else "empty",
    }
