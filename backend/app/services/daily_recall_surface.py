"""轻量常驻层：``[背景浮现]``（Phase 3 §6.2 + 召回质量优化 Phase 1 + 在线影子评测）。

与精准层（``daily_recall_retrieval`` 四路提名 + 精排）的分工：

- 常驻层只做**弱浮现**：当前话题弱相关的旧原子记忆（原始余弦 ≥ 0.65，
  2026-12-05 由实验初值 0.55 上调）最多 1 条，再用近 3 天高重要度补位；
- 宁缺毋滥：一条都不达标就带 0 条，绝不为了"有内容"下调门槛，也不因
  首位候选被质量门控拒绝而自动用更弱的次位候选凑数；
- Phase 1（V2 门控，默认关闭，通过 ``AEVORA_RECALL_SURFACE_FILTER_V2=true``
  显式开启；关闭时 100% 退回 V1 行为）；
- 在线影子评测（``AEVORA_RECALL_SURFACE_SHADOW_V2=true``，默认关闭）：
  - 当 V1 为实际生效策略时，复用同一批候选快照与向量分数执行纯内存 V2
    影子判断（包含弱关联、近期重要记忆、跨实体去重与预算检查），仅产出
    脱敏结构化对照记录，绝不修改实际上下文、Token 预算、可见键、召回
    计数、冷却、预留或人格状态；
  - 影子判断异常严格隔离，绝不中断聊天或影响 V1 输出；
  - 当 V2 本身已启用（``AEVORA_RECALL_SURFACE_FILTER_V2=true``）时自动跳过
    影子重复执行。
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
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
MAX_CANDIDATE_MEMORIES = 2000

#: V2 质量门控参数（单一真源：线上运行、影子评测与离线评测共用同一套常量与判定函数）。
V2_PASSAGE_SUPPORT_MIN = 0.55
V2_CUE_SUPPORT_MIN = 0.55
V2_CUE_MARGIN_MIN = 0.045
V2_RECENT_MIN_COSINE = 0.60
V2_RECENT_CUE_SUPPORT_MIN = 0.52
V2_TOP_SCORE_TOLERANCE = 1e-6
#: 诊断事件中最多记录的候选审查条数（控制体积，不含正文与向量）。
MAX_DIAGNOSTIC_CANDIDATES = 6
#: 影子评测协议版本。
SHADOW_EVAL_VERSION = "surface_shadow_v1"

_PREAMBLE = (
    "· 脑海里顺带浮现的旧印象（只作理解底色的参考，不必刻意主动提起）：\n"
)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _cutoff(days: int) -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=days)


def _parse_time(value: Any) -> datetime | None:
    """宽松解析 ``spoken_at``：设备/模型写入的时间格式不保证带时区。"""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _load_vectors(
    conn, persona_id: str, model: str,
) -> dict[tuple[str, str], dict[str, list[list[float]]]]:
    """按 (记忆, 修订) 分别收集派生向量：``{"cues": [...], "passages": [...]}``。

    不增加任何额外查询：与 V1 相同的两次 SELECT，只是不再把线索向量和段落
    正文向量混进同一个扁平列表，以便区分正文相关性与线索相关性。
    """
    vectors: dict[tuple[str, str], dict[str, list[list[float]]]] = {}

    def _add(
        bucket: str, entity_id: Any, revision_id: Any, dimensions: Any, vector_json: Any,
    ) -> None:
        try:
            vector = [float(v) for v in json.loads(vector_json)]
        except (TypeError, ValueError):
            return
        if not vector or len(vector) != int(dimensions):
            return
        key = (str(entity_id), str(revision_id))
        entry = vectors.setdefault(key, {"cues": [], "passages": []})
        entry[bucket].append(vector)

    for row in conn.execute(
        "SELECT atomic_memory_id, revision_id, dimensions, vector_json "
        "FROM daily_recall_cue_embeddings "
        "WHERE persona_id=? AND model=? AND recipe_version=?",
        (persona_id, model, EMBED_RECIPE_VERSION),
    ):
        _add("cues", row["atomic_memory_id"], row["revision_id"],
             row["dimensions"], row["vector_json"])

    for row in conn.execute(
        "SELECT p.entity_id, p.revision_id, e.dimensions, e.vector_json "
        "FROM daily_recall_passages p "
        "JOIN daily_recall_passage_embeddings e ON e.passage_id = p.id "
        "WHERE p.persona_id=? AND p.source_kind='atomic_memory' "
        "AND p.state='active' AND e.model=? AND e.recipe_version=?",
        (persona_id, model, EMBED_RECIPE_VERSION),
    ):
        _add("passages", row["entity_id"], row["revision_id"],
             row["dimensions"], row["vector_json"])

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


def _round_opt(value: float | None) -> float | None:
    return None if value is None else round(float(value), 4)


def compute_cue_margin(
    cue_score: float | None,
    top1_cue: float | None,
    top2_cue: float | None,
) -> float:
    """计算当前线索候选相对有效第二候选的领先差值。

    若不存在有效第二候选（``top2_cue is None``），不凭空把自身分数当作相对
    领先优势，返回 ``0.0``。
    """
    if cue_score is None or top1_cue is None or top2_cue is None:
        return 0.0
    if abs(float(cue_score) - float(top1_cue)) <= V2_TOP_SCORE_TOLERANCE:
        return max(0.0, float(cue_score) - float(top2_cue))
    return 0.0


def evaluate_v2_candidate(
    *,
    path: str,
    score: float | None,
    passage_score: float | None,
    cue_score: float | None,
    keyword_hit: bool,
    query_mode: str,
    min_cosine: float = 0.65,
    recent_min_cosine: float = 0.55,
    top1_cue: float | None = None,
    top2_cue: float | None = None,
    has_passage_vectors: bool | None = None,
) -> tuple[bool, str]:
    """V2 浮现质量门控单一真源（线上 ``build_surface``、影子评测与离线评测共用）。

    返回 ``(accepted, reason)``。
    """
    q_mode = str(query_mode or "current")
    has_k = bool(keyword_hit)

    if path == "recent_important":
        if score is None or float(score) < float(recent_min_cosine):
            return False, "recent_low_relevance"
        has_p_vec = (passage_score is not None) if has_passage_vectors is None else bool(has_passage_vectors)
        has_p_ok = passage_score is not None and float(passage_score) >= float(recent_min_cosine)
        has_c_sup = cue_score is not None and float(cue_score) >= V2_RECENT_CUE_SUPPORT_MIN

        if q_mode == "short":
            if (has_p_ok and has_c_sup) or (has_k and (has_p_ok or has_c_sup)):
                return True, "recent_short_dual_support"
            return False, "recent_short_missing_dual_support"

        if has_p_ok:
            return True, "recent_passage_supported"
        if cue_score is not None and float(cue_score) >= max(float(recent_min_cosine), V2_RECENT_MIN_COSINE):
            if has_k or not has_p_vec:
                return True, "recent_cue_supported"
            return False, "recent_cue_without_passage_support"
        return False, "recent_unsupported"

    # weak_topic
    has_p_sup = passage_score is not None and float(passage_score) >= V2_PASSAGE_SUPPORT_MIN
    has_c_sup = cue_score is not None and float(cue_score) >= V2_CUE_SUPPORT_MIN

    if q_mode == "short":
        if (has_p_sup and has_c_sup) or (has_k and (has_p_sup or has_c_sup)):
            return True, "short_dual_support"
        return False, "short_context_single_signal"

    if passage_score is not None and float(passage_score) >= float(min_cosine):
        return True, "strong_passage"

    if cue_score is not None and float(cue_score) >= float(min_cosine):
        if has_p_sup:
            return True, "cue_with_passage_support"
        if has_k:
            return True, "cue_with_lexical_support"
        cue_margin = compute_cue_margin(cue_score, top1_cue, top2_cue)
        if cue_margin >= V2_CUE_MARGIN_MIN:
            return True, "distinctive_cue_spike"
        return False, "cue_only_unsupported"

    return False, "below_v2_gate"


def _diag_candidate(
    item: dict[str, Any],
    *,
    path: str,
    decision: str,
    reason: str,
) -> dict[str, Any]:
    """精简候选诊断记录：只存 ID、分项分数与决策，绝不存正文或向量。"""
    return {
        "atomic_memory_id": item["atomic_memory_id"],
        "path": path,
        "raw_score": _round_opt(item.get("score")),
        "passage_score": _round_opt(item.get("passage_score")),
        "cue_score": _round_opt(item.get("cue_score")),
        "keyword_hit": bool(item.get("keyword_hit")),
        "decision": decision,
        "reason": reason,
    }


def _select_surface_plan(
    candidates: list[dict[str, Any]],
    *,
    use_v2: bool,
    min_cosine: float,
    recent_importance: float,
    recent_min_cosine: float,
    max_tokens: int,
    q_mode: str,
    top1_cue: float | None,
    top2_cue: float | None,
    excluded_body_fps: set[str],
) -> dict[str, Any]:
    """在已打分的候选快照上执行纯内存筛选、去重与预算装配（无任何 DB 或外部副作用）。"""
    dropped: list[dict[str, Any]] = []
    diag_candidates: list[dict[str, Any]] = []
    decisions_by_id: dict[str, dict[str, Any]] = {}

    weak_candidates = sorted(
        (item for item in candidates
         if item["score"] is not None and float(item["score"]) >= min_cosine),
        key=lambda item: (-float(item["score"]), item["atomic_memory_id"]),
    )[:MAX_TOPIC_ITEMS]

    weak: list[dict[str, Any]] = []
    rejected_weak_ids: set[str] = set()
    select_reasons: dict[str, str] = {}

    for item in weak_candidates:
        aid = item["atomic_memory_id"]
        if not use_v2:
            weak.append(item)
            select_reasons[aid] = "v1_weak_topic"
            decisions_by_id[aid] = {"source": "weak_topic", "decision": "selected", "reason": "v1_weak_topic"}
            if len(diag_candidates) < MAX_DIAGNOSTIC_CANDIDATES:
                diag_candidates.append(_diag_candidate(
                    item, path="weak_topic", decision="selected", reason="v1_weak_topic"))
            continue

        ok, reason = evaluate_v2_candidate(
            path="weak_topic",
            score=item.get("score"),
            passage_score=item.get("passage_score"),
            cue_score=item.get("cue_score"),
            keyword_hit=bool(item.get("keyword_hit")),
            query_mode=q_mode,
            min_cosine=min_cosine,
            recent_min_cosine=recent_min_cosine,
            top1_cue=top1_cue,
            top2_cue=top2_cue,
            has_passage_vectors=bool(item.get("has_passage_vectors")),
        )
        if ok:
            weak.append(item)
            select_reasons[aid] = reason
            decisions_by_id[aid] = {"source": "weak_topic", "decision": "selected", "reason": reason}
            if len(diag_candidates) < MAX_DIAGNOSTIC_CANDIDATES:
                diag_candidates.append(_diag_candidate(
                    item, path="weak_topic", decision="selected", reason=reason))
        else:
            rejected_weak_ids.add(aid)
            dropped.append({"atomic_memory_id": aid, "reason": reason})
            decisions_by_id[aid] = {"source": "weak_topic", "decision": "rejected", "reason": reason}
            if len(diag_candidates) < MAX_DIAGNOSTIC_CANDIDATES:
                diag_candidates.append(_diag_candidate(
                    item, path="weak_topic", decision="rejected", reason=reason))

    picked_ids = {item["atomic_memory_id"] for item in weak} | rejected_weak_ids
    recent_pool = []
    for item in candidates:
        aid = item["atomic_memory_id"]
        if aid in picked_ids:
            continue
        if float(item["importance"]) < recent_importance:
            continue
        if not item["is_recent_window"]:
            continue
        if item["score"] is None or float(item["score"]) < recent_min_cosine:
            dropped.append({"atomic_memory_id": aid, "reason": "recent_low_relevance"})
            decisions_by_id.setdefault(aid, {"source": "recent_important", "decision": "rejected", "reason": "recent_low_relevance"})
            if len(diag_candidates) < MAX_DIAGNOSTIC_CANDIDATES:
                diag_candidates.append(_diag_candidate(
                    item, path="recent_important", decision="rejected", reason="recent_low_relevance"))
            continue
        if use_v2:
            ok, reason = evaluate_v2_candidate(
                path="recent_important",
                score=item.get("score"),
                passage_score=item.get("passage_score"),
                cue_score=item.get("cue_score"),
                keyword_hit=bool(item.get("keyword_hit")),
                query_mode=q_mode,
                min_cosine=min_cosine,
                recent_min_cosine=recent_min_cosine,
                top1_cue=top1_cue,
                top2_cue=top2_cue,
                has_passage_vectors=bool(item.get("has_passage_vectors")),
            )
            if not ok:
                dropped.append({"atomic_memory_id": aid, "reason": reason})
                decisions_by_id.setdefault(aid, {"source": "recent_important", "decision": "rejected", "reason": reason})
                if len(diag_candidates) < MAX_DIAGNOSTIC_CANDIDATES:
                    diag_candidates.append(_diag_candidate(
                        item, path="recent_important", decision="rejected", reason=reason))
                continue
            select_reasons[aid] = reason
        else:
            select_reasons[aid] = "v1_recent_important"
        recent_pool.append(item)

    recent_pool.sort(
        key=lambda item: (-float(item["importance"]), item["spoken_at"], item["atomic_memory_id"]))
    recent = recent_pool[:MAX_RECENT_ITEMS]
    for item in recent:
        aid = item["atomic_memory_id"]
        r_sel = select_reasons.get(aid, "recent_important")
        decisions_by_id[aid] = {"source": "recent_important", "decision": "selected", "reason": r_sel}
        if len(diag_candidates) < MAX_DIAGNOSTIC_CANDIDATES:
            diag_candidates.append(_diag_candidate(
                item, path="recent_important", decision="selected", reason=r_sel))

    blocks: list[dict[str, Any]] = []
    surfaced: list[tuple[dict[str, Any], str]] = []
    seen_surface_fps: set[str] = set(excluded_body_fps)
    for item, reason in ([(item, "weak_topic") for item in weak]
                         + [(item, "recent_important") for item in recent]):
        aid = item["atomic_memory_id"]
        if len(blocks) >= MAX_SURFACE_ITEMS:
            dropped.append({"atomic_memory_id": aid, "reason": "over_items"})
            decisions_by_id[aid] = {"source": reason, "decision": "dropped", "reason": "over_items"}
            continue
        item_fp = atomic_dedup_key(
            str(item.get("content") or ""),
            domain_name=str(item.get("domain_name") or ""),
            event_date=str(item.get("event_date") or ""),
        )
        if item_fp and item_fp in seen_surface_fps:
            dropped.append({"atomic_memory_id": aid, "reason": "duplicate_body_across_entities"})
            decisions_by_id[aid] = {"source": reason, "decision": "dropped", "reason": "duplicate_body_across_entities"}
            continue
        block = _block(item, reason)
        trial = json.dumps(blocks + [block], ensure_ascii=False, separators=(",", ":"))
        if token_count.estimate_tokens(_PREAMBLE + trial) > max_tokens:
            dropped.append({"atomic_memory_id": aid, "reason": "over_budget"})
            decisions_by_id[aid] = {"source": reason, "decision": "dropped", "reason": "over_budget"}
            continue
        blocks.append(block)
        surfaced.append((item, reason))
        if item_fp:
            seen_surface_fps.add(item_fp)

    context = (_PREAMBLE + json.dumps(blocks, ensure_ascii=False, separators=(",", ":"))
               if blocks else "")
    mode_str = (
        "+".join(
            part for part, flag in (
                ("weak", any(reason == "weak_topic" for _i, reason in surfaced)),
                ("recent", any(reason == "recent_important" for _i, reason in surfaced)),
            ) if flag
        )
        if blocks else "empty"
    )
    surfaced_items = [
        {
            "atomic_memory_id": item["atomic_memory_id"],
            "revision_id": item["revision_id"],
            "surfaced_by": reason,
            "score": None if item["score"] is None else round(float(item["score"]), 3),
            "passage_score": _round_opt(item.get("passage_score")),
            "cue_score": _round_opt(item.get("cue_score")),
            "select_reason": select_reasons.get(item["atomic_memory_id"], reason),
            "tokens": token_count.estimate_tokens(item["content"]),
        }
        for item, reason in surfaced
    ]
    total_tokens = sum(int(it["tokens"]) for it in surfaced_items)
    return {
        "blocks": blocks,
        "surfaced": surfaced,
        "surfaced_items": surfaced_items,
        "dropped": dropped,
        "mode": mode_str,
        "context": context,
        "chars": len(context),
        "tokens": total_tokens,
        "diag_candidates": diag_candidates,
        "decisions_by_id": decisions_by_id,
    }


def _build_shadow_comparison(
    candidates: list[dict[str, Any]],
    v1_plan: dict[str, Any],
    *,
    min_cosine: float,
    recent_importance: float,
    recent_min_cosine: float,
    max_tokens: int,
    q_mode: str,
    top1_cue: float | None,
    top2_cue: float | None,
    excluded_body_fps: set[str],
    has_query_vector: bool,
) -> dict[str, Any]:
    """执行 V2 影子判断并与 V1 方案对照（严格无副作用，绝不抛出到调用方）。"""
    t0 = time.perf_counter()
    try:
        v2_plan = _select_surface_plan(
            candidates,
            use_v2=True,
            min_cosine=min_cosine,
            recent_importance=recent_importance,
            recent_min_cosine=recent_min_cosine,
            max_tokens=max_tokens,
            q_mode=q_mode,
            top1_cue=top1_cue,
            top2_cue=top2_cue,
            excluded_body_fps=excluded_body_fps,
        )
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

        v1_ids = [it["atomic_memory_id"] for it in v1_plan["surfaced_items"]]
        v2_ids = [it["atomic_memory_id"] for it in v2_plan["surfaced_items"]]
        if v1_ids == v2_ids:
            outcome = "both_empty" if not v1_ids else "same_selection"
        elif v1_ids and not v2_ids:
            outcome = "v1_only"
        elif v2_ids and not v1_ids:
            outcome = "v2_only"
        else:
            outcome = "different_selection"

        by_id = {c["atomic_memory_id"]: c for c in candidates}
        ordered_ids: list[str] = []
        for aid in (
            v1_ids
            + v2_ids
            + list(v1_plan["decisions_by_id"].keys())
            + list(v2_plan["decisions_by_id"].keys())
        ):
            if aid not in ordered_ids and aid in by_id:
                ordered_ids.append(aid)
            if len(ordered_ids) >= MAX_DIAGNOSTIC_CANDIDATES:
                break

        shadow_candidates = []
        for aid in ordered_ids:
            item = by_id[aid]
            d1 = v1_plan["decisions_by_id"].get(aid) or {"source": "none", "decision": "not_selected", "reason": "not_evaluated"}
            d2 = v2_plan["decisions_by_id"].get(aid) or {"source": "none", "decision": "not_selected", "reason": "not_evaluated"}
            c_sc = item.get("cue_score")
            shadow_candidates.append({
                "atomic_memory_id": aid,
                "revision_id": item["revision_id"],
                "source": d1["source"] if d1["source"] != "none" else d2["source"],
                "raw_score": _round_opt(item.get("score")),
                "passage_score": _round_opt(item.get("passage_score")),
                "cue_score": _round_opt(c_sc),
                "has_passage_vectors": bool(item.get("has_passage_vectors")),
                "has_cue_vectors": bool(item.get("has_cue_vectors")),
                "scores_available": has_query_vector,
                "keyword_hit": bool(item.get("keyword_hit")),
                "top1_cue": _round_opt(top1_cue),
                "top2_cue": _round_opt(top2_cue),
                "cue_margin": _round_opt(compute_cue_margin(c_sc, top1_cue, top2_cue)),
                "importance": round(float(item["importance"]), 3),
                "is_recent_window": bool(item["is_recent_window"]),
                "v1_decision": d1["decision"],
                "v1_reason": d1["reason"],
                "v2_decision": d2["decision"],
                "v2_reason": d2["reason"],
            })

        return {
            "status": "ok" if has_query_vector else "incomplete_no_query_vector",
            "eval_version": SHADOW_EVAL_VERSION,
            "algorithm_version": "v2",
            "active_strategy": "v1",
            "query_mode": q_mode,
            "evaluation_scope": "surface_selection_and_budget",
            "outcome": outcome,
            "v1_ids": v1_ids,
            "v2_ids": v2_ids,
            "v1_mode": v1_plan["mode"],
            "v2_mode": v2_plan["mode"],
            "v1_chars": v1_plan["chars"],
            "v2_chars": v2_plan["chars"],
            "v1_tokens": v1_plan["tokens"],
            "v2_tokens": v2_plan["tokens"],
            "token_delta": v2_plan["tokens"] - v1_plan["tokens"],
            "shadow_elapsed_ms": elapsed_ms,
            "candidates": shadow_candidates,
        }
    except Exception as exc:  # noqa: BLE001 —— 影子异常严格隔离，绝不影响 V1
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        log.warning("V2 背景浮现影子评测异常（已隔离，不影响 V1）：%s", type(exc).__name__)
        return {
            "status": "error",
            "eval_version": SHADOW_EVAL_VERSION,
            "algorithm_version": "v2",
            "active_strategy": "v1",
            "query_mode": q_mode,
            "evaluation_scope": "surface_selection_and_budget",
            "outcome": "shadow_error",
            "error": type(exc).__name__,
            "v1_ids": [it["atomic_memory_id"] for it in v1_plan["surfaced_items"]],
            "v2_ids": [],
            "v1_mode": v1_plan["mode"],
            "v2_mode": "error",
            "v1_chars": v1_plan["chars"],
            "v2_chars": 0,
            "v1_tokens": v1_plan["tokens"],
            "v2_tokens": 0,
            "token_delta": 0,
            "shadow_elapsed_ms": elapsed_ms,
            "candidates": [],
        }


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
    query_mode: str = "current",
    keyword_atomic_ids: set[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """装配 ``[背景浮现]``，并按配置可选执行零副作用 V2 影子对照。"""
    max_tokens = int(max_tokens if max_tokens is not None else
                     getattr(settings, "recall_surface_max_tokens", 1200))
    min_cosine = float(getattr(settings, "recall_surface_min_cosine", 0.65))
    recent_days = int(getattr(settings, "recall_surface_recent_days", 3))
    recent_importance = float(getattr(settings, "recall_surface_recent_importance", 0.9))
    recent_min_cosine = float(getattr(settings, "recall_surface_recent_min_cosine", 0.55))
    use_v2 = bool(getattr(settings, "recall_surface_filter_v2", False))
    shadow_v2 = bool(getattr(settings, "recall_surface_shadow_v2", False))
    q_mode = str(query_mode or "current")
    kw_ids = {str(item) for item in (keyword_atomic_ids or ())}
    excluded = {str(item) for item in (exclude_atomic_ids or ())}
    excluded_body_fps = {str(fp) for fp in (exclude_body_fingerprints or ()) if fp}
    visible_atomic = {
        str(quad[1]) for quad in (visible_keys or ()) if str(quad[0]) == "atomic_memory"
    }

    diag_meta: dict[str, Any] = {
        "query_mode": q_mode,
        "filter_version": "v2" if use_v2 else "v1",
        "fallback_used": not use_v2,
        "decision": "empty",
        "candidates": [],
    }
    result: dict[str, Any] = {
        "context": "",
        "surfaced": [],
        "keys": set(),
        "dropped": [],
        "mode": "empty",
        "diagnostics": diag_meta,
    }

    conn = connect(settings.db_path)
    try:
        rows = _candidate_rows(conn, persona_id)
        vectors = (_load_vectors(conn, persona_id, embedding_model)
                   if query_vector and embedding_model else {})
    except Exception:  # noqa: BLE001 —— 常驻层故障不阻断聊天
        log.exception("背景浮现读取失败；persona_id=%s", persona_id)
        diag_meta["decision"] = "error_fallback"
        diag_meta["fallback_used"] = True
        return result
    finally:
        conn.close()

    cutoff = _cutoff(recent_days)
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
            result["dropped"].append({"atomic_memory_id": atomic_id, "reason": "unverifiable"})
            continue
        revision_id = str(row["current_revision_id"])
        cue_score: float | None = None
        passage_score: float | None = None
        score: float | None = None
        has_cue_vectors = False
        has_passage_vectors = False
        if query_vector:
            entry = vectors.get((atomic_id, revision_id))
            if entry:
                if entry["cues"]:
                    has_cue_vectors = True
                    cue_score = max(raw_cosine(query_vector, v) for v in entry["cues"])
                if entry["passages"]:
                    has_passage_vectors = True
                    passage_score = max(raw_cosine(query_vector, v) for v in entry["passages"])
                parts = [s for s in (cue_score, passage_score) if s is not None]
                score = max(parts) if parts else None
        spoken = _parse_time(row["spoken_at"])
        candidates.append({
            "atomic_memory_id": atomic_id,
            "revision_id": revision_id,
            "content": content,
            "domain_name": str(row["domain_name"]),
            "event_date": row["event_date"],
            "spoken_at": str(row["spoken_at"] or ""),
            "importance": float(row["importance"]),
            "is_recent_window": (spoken is not None and spoken >= cutoff),
            "score": score,
            "cue_score": cue_score,
            "passage_score": passage_score,
            "has_cue_vectors": has_cue_vectors,
            "has_passage_vectors": has_passage_vectors,
            "keyword_hit": atomic_id in kw_ids,
        })

    cue_ranked = sorted(
        (float(item["cue_score"]) for item in candidates if item["cue_score"] is not None),
        reverse=True,
    )
    top1_cue = cue_ranked[0] if cue_ranked else None
    top2_cue = cue_ranked[1] if len(cue_ranked) > 1 else None

    active_plan = _select_surface_plan(
        candidates,
        use_v2=use_v2,
        min_cosine=min_cosine,
        recent_importance=recent_importance,
        recent_min_cosine=recent_min_cosine,
        max_tokens=max_tokens,
        q_mode=q_mode,
        top1_cue=top1_cue,
        top2_cue=top2_cue,
        excluded_body_fps=excluded_body_fps,
    )
    result["dropped"].extend(active_plan["dropped"])
    diag_meta["candidates"] = active_plan["diag_candidates"]

    if shadow_v2:
        if use_v2:
            result["shadow_v2"] = {
                "status": "skipped_v2_active",
                "eval_version": SHADOW_EVAL_VERSION,
                "algorithm_version": "v2",
                "active_strategy": "v2",
                "query_mode": q_mode,
                "evaluation_scope": "surface_selection_and_budget",
                "outcome": "skipped_v2_active",
                "shadow_elapsed_ms": 0.0,
            }
        else:
            result["shadow_v2"] = _build_shadow_comparison(
                candidates,
                active_plan,
                min_cosine=min_cosine,
                recent_importance=recent_importance,
                recent_min_cosine=recent_min_cosine,
                max_tokens=max_tokens,
                q_mode=q_mode,
                top1_cue=top1_cue,
                top2_cue=top2_cue,
                excluded_body_fps=excluded_body_fps,
                has_query_vector=bool(query_vector and embedding_model),
            )

    if not active_plan["blocks"]:
        diag_meta["decision"] = (
            "rejected" if any(c["decision"] == "rejected" for c in diag_meta["candidates"])
            else "empty"
        )
        return result

    keys: set[tuple[str, str, str, int]] = set()
    for item, _reason in active_plan["surfaced"]:
        for para in split_passages(item["content"]):
            keys.add(("atomic_memory", item["atomic_memory_id"], item["revision_id"],
                      int(para["paragraph_no"])))

    diag_meta["decision"] = f"surfaced:{active_plan['mode']}"
    result.update({
        "context": active_plan["context"],
        "_blocks": active_plan["blocks"],
        "surfaced": active_plan["surfaced_items"],
        "keys": keys,
        "mode": active_plan["mode"],
    })
    return result


def revalidate(
    settings: Settings, persona_id: str, surface: dict[str, Any], *,
    exclude_atomic_revisions: set[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """发送前的现况复核：逐条按当前库状态复核，掉队的剔除并重建上下文。"""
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
