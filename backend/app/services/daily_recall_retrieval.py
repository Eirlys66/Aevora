"""原子记忆／当前主题摘要的权威快照与四路提名。

快照只接收有效、非私密的原子当前修订，以及活跃主题的当前摘要；
卡片、认知、核心记忆、信件和T0不作为这些索引的来源。原子正文校验
内容哈希，摘要校验文件哈希及当前版本；失效来源丢弃并记录原因。

关键词、段落向量、Cue向量、实体／日期四路共用权威快照。关键词路可在
索引未完成或向量配置缺失时保守工作；向量候选须符合当前修订、正文哈希、
配方与模型身份。这里只提名，不做RRF、精排或上下文注入。

Embedding档案通过 /api/daily/model-profiles 管理，调用时解析当前配置；
缺档案或请求失败时记录vector_mode并保留关键词路径，不阻塞聊天。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import time
from typing import Any

from ..config import Settings
from ..db import connect
from ..model_profiles import get_chat_profile
from .daily_recall_shared import (_lexical_score, _request_embeddings, _tokens,
                           raw_cosine)
from .daily_recall_index import (EMBED_RECIPE_VERSION, PARSER_VERSION, _read_body,
                                 split_passages)
from . import daily_recall_diagnostics as diagnostics

log = logging.getLogger("aevora.daily.recall_retrieval")

SOURCE_DIGEST = "topic_digest"
SOURCE_ATOMIC = "atomic_memory"
SOURCE_COGNITION = "self_awareness"

#: 每路返回的候选上限（docs/26 §八：精排候选数 20）。
DEFAULT_TOP_K = 20


# ─────────────────────────────────────────────────────────────
# 双来源权威快照
# ─────────────────────────────────────────────────────────────


def load_snapshot(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    persona_id: str,
    exclude_atomic_ids: tuple[str, ...] | set[str] = (),
) -> dict[str, Any]:
    """装载双来源权威快照：读指针 → 读正文 → 验哈希。

    返回 ``{"sources": [...], "dropped": [...]}``。每条 source::

        {"source_kind", "entity_id", "memory_id"|"topic_id"+"digest_id",
         "revision_id", "title", "body", "body_sha256"}

    exclude_atomic_ids 排除本轮已经整组直注的原子记忆。
    本函数只读库，不开事务、不写任何表。
    """
    excluded_atomic = set(exclude_atomic_ids)
    sources: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []

    def _drop(kind: str, entity_id: str, reason: str) -> None:
        dropped.append({"source_kind": kind, "entity_id": entity_id, "reason": reason})
        log.info("召回快照丢弃来源 %s/%s：%s", kind, entity_id, reason)

    digest_rows = conn.execute(
        "SELECT d.id AS digest_id, d.topic_id, r.id AS revision_id, r.title, "
        "r.sha256, r.relative_path, r.state, r.created_at AS revised_at "
        "FROM daily_topics t "
        "JOIN daily_topic_digests d ON d.topic_id = t.id "
        "JOIN daily_topic_digest_revisions r ON r.id = d.current_revision_id "
        "WHERE t.persona_id=? AND t.status='active' AND d.status='ok' "
        "AND d.current_revision_id IS NOT NULL ORDER BY d.id",
        (persona_id,),
    ).fetchall()
    for row in digest_rows:
        digest_id = str(row["digest_id"])
        src = _verified_source(
            settings, row, source_kind=SOURCE_DIGEST, entity_id=digest_id,
            extra={
                "topic_id": str(row["topic_id"]), "digest_id": digest_id,
                # 摘要的版本时间：与原子记忆的 spoken_at 一起用于"谁更新"的裁决。
                "revised_at": str(row["revised_at"] or "") or None,
            },
        )
        if src is None:
            _drop(SOURCE_DIGEST, digest_id, "unverifiable")
            continue
        sources.append(src)

    atomic_rows = conn.execute(
        "SELECT m.id AS atomic_memory_id, m.domain_id, d.name AS domain_name, "
        "m.spoken_at, "
        "r.id AS revision_id, r.content, r.content_sha256, r.event_date, r.entities_json, r.state "
        "FROM daily_atomic_memories m "
        "JOIN daily_domains d ON d.id = m.domain_id "
        "JOIN daily_atomic_memory_revisions r ON r.id = m.current_revision_id "
        "WHERE m.persona_id=? AND m.status='active' AND COALESCE(d.system_key,'')<>'private' "
        "ORDER BY m.id",
        (persona_id,),
    ).fetchall()
    for row in atomic_rows:
        atomic_id = str(row["atomic_memory_id"])
        if atomic_id in excluded_atomic:
            _drop(SOURCE_ATOMIC, atomic_id, "excluded_latest_injected")
            continue
        if str(row["state"]) != "current":
            _drop(SOURCE_ATOMIC, atomic_id, "unverifiable")
            continue
        body = str(row["content"])
        body_sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
        if body_sha != str(row["content_sha256"]):
            _drop(SOURCE_ATOMIC, atomic_id, "unverifiable")
            continue
        ev_date = str(row["event_date"] or "").strip()
        dom_name = str(row["domain_name"])
        title = f"[{dom_name}] {ev_date}".strip() if ev_date else f"[{dom_name}]"
        sources.append({
            "source_kind": SOURCE_ATOMIC,
            "entity_id": atomic_id,
            "atomic_memory_id": atomic_id,
            "domain_id": str(row["domain_id"]),
            "domain_name": dom_name,
            "event_date": ev_date or None,
            "entities_json": row["entities_json"],
            # 说话时间：与摘要的 revised_at 一起用于"摘要 vs 原子记忆"的时间裁决。
            "spoken_at": str(row["spoken_at"] or "") or None,
            "revision_id": str(row["revision_id"]),
            "title": title,
            "body": body,
            "body_sha256": body_sha,
        })

    cognition_rows = conn.execute(
        "SELECT s.id AS self_awareness_id, s.updated_at, "
        "r.id AS revision_id, r.title, r.sha256, r.relative_path, r.state "
        "FROM daily_self_awareness s "
        "JOIN daily_self_awareness_revisions r ON r.id = s.current_revision_id "
        "WHERE s.persona_id=? AND s.status='active' "
        "AND NOT EXISTS ("
        "  SELECT 1 FROM daily_core_memory_t3_links l "
        "  JOIN daily_core_memories cm ON cm.id = l.core_memory_id "
        "  WHERE l.t3_id = s.id AND cm.status='active' AND cm.residency_state='resident'"
        ") ORDER BY s.id",
        (persona_id,),
    ).fetchall()
    for row in cognition_rows:
        t3_id = str(row["self_awareness_id"])
        src_obj = _verified_source(
            settings, row, source_kind=SOURCE_COGNITION, entity_id=t3_id,
            extra={"self_awareness_id": t3_id, "updated_at": str(row["updated_at"] or "") or None},
        )
        if src_obj is None:
            _drop(SOURCE_COGNITION, t3_id, "unverifiable")
            continue
        sources.append(src_obj)

    return {"sources": sources, "dropped": dropped}


def _verified_source(
    settings: Settings,
    row: sqlite3.Row,
    *,
    source_kind: str,
    entity_id: str,
    extra: dict[str, Any],
) -> dict[str, Any] | None:
    """版本指针与哈希双重核验；任一不过返回 None。"""
    if str(row["state"]) != "current":
        return None
    body = _read_body(settings, str(row["relative_path"]))
    if body is None:
        return None
    body_sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
    if body_sha != str(row["sha256"]):
        return None
    return {
        "source_kind": source_kind,
        "entity_id": entity_id,
        **extra,
        "revision_id": str(row["revision_id"]),
        "title": str(row["title"]),
        "body": body,
        "body_sha256": body_sha,
    }


# ─────────────────────────────────────────────────────────────
# 关键词路（始终读当前权威正文，不依赖索引表）
# ─────────────────────────────────────────────────────────────


def keyword_hits(
    query: str,
    sources: list[dict[str, Any]],
    *,
    top_k: int = DEFAULT_TOP_K,
) -> list[dict[str, Any]]:
    """关键词路：对每条来源的权威正文现场确定性拆段、词面打分、全来源合排。

    与索引侧同一拆段器（``split_passages``），现场拆段结果与索引产物
    必然一致；索引落后/重建期间本路照常可用（docs/26 §六）。
    返回按分数降序的候选（零分候选丢弃），每项::

        {"source": <src>, "paragraph_no", "content", "char_start", "score"}
    """
    query_tokens = _tokens(query)
    if not query_tokens or not sources:
        return []
    scored: list[dict[str, Any]] = []
    for src in sources:
        for para in split_passages(src["body"]):
            score = _lexical_score(query_tokens, src["title"], para["content"])
            if score <= 0.0:
                continue
            scored.append({
                "source": src,
                "paragraph_no": int(para["paragraph_no"]),
                "content": str(para["content"]),
                "char_start": int(para["char_start"]),
                "score": score,
            })
    scored.sort(key=lambda h: (-h["score"], h["source"]["entity_id"], h["paragraph_no"]))
    return scored[:top_k]


# ─────────────────────────────────────────────────────────────
# 向量路（读派生索引，并联查当前版本）
# ─────────────────────────────────────────────────────────────


def resolve_query_vector(settings: Settings, query: str) -> dict[str, Any]:
    """解析 embedding 档案并请求查询向量，供 v3 的两层共享（§6.1）。

    返回 ``{"vector": [...] | None, "model": str, "reason": str}``：

    - ``vector`` 为 ``None`` 时 ``reason`` 说明降级原因（``profile_missing``
      / ``embedding_failed``），调用方按 §九 走纯关键词路；
    - 一次请求同时供 ``[背景浮现]`` 与 ``[精准召回]`` 使用——v3 不再各自
      发一次查询向量请求。

    本函数不抛异常：配置缺失与网络故障都只降级。
    """
    try:
        profile = get_chat_profile(settings, "embedding")
        model = str(profile.get("model") or "")
    except Exception as exc:  # noqa: BLE001 —— 配置缺失/损坏按 §九 降级
        log.info("查询向量降级：embedding 档案不可用（%s）", exc)
        return {"vector": None, "model": "", "reason": "profile_missing"}
    if not model:
        return {"vector": None, "model": "", "reason": "profile_missing"}
    started = time.monotonic()
    try:
        vector = _request_embeddings(profile, [query])[0]
    except Exception as exc:  # noqa: BLE001 —— 瞬时故障降级，不阻塞聊天
        diagnostics.emit("embedding", status="failed", model=model,
                         elapsed_ms=round((time.monotonic() - started) * 1000),
                         **diagnostics.error_details(exc))
        log.warning("查询向量降级：请求失败（%s）", exc)
        return {"vector": None, "model": model, "reason": "embedding_failed"}
    return {"vector": vector, "model": model, "reason": "vector"}


def vector_hits(
    settings: Settings,
    conn: sqlite3.Connection,
    persona_id: str,
    sources: list[dict[str, Any]],
    query: str,
    *,
    top_k: int = DEFAULT_TOP_K,
    probe: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """向量路。返回 ``(hits, vector_mode)``。

    分数固定为原始余弦 ``[-1, 1]``。

    ``probe`` 是 ``resolve_query_vector`` 的结果：v3 传入即复用同一次查询
    向量（两层共享，§6.1）；不传则本函数自行解析档案并请求（v2 原路径）。

    ``vector_mode`` 取值：

    - ``"vector"``：正常产出（hits 可能为空列表——所有段落向量都被
      当前版本/模型过滤掉了，语义上等价于 no_vectors）；
    - ``"profile_missing"``：``embedding`` 档案未配置或不可读（配置性
      缺失，不是故障）；
    - ``"embedding_failed"``：档案在，但本次查询向量请求失败（瞬时故障）；
    - ``"no_vectors"``：来源没有任何匹配当前模型与当前版本的向量行
      （索引未建/落后/模型刚切换）。

    除 ``"vector"`` 外全部按 §九 降级为纯关键词路；调用方只看
    ``vector_mode`` 决定融合方式，不需要区分异常类型。
    """
    if not sources:
        return [], "vector"
    # 计时从进函数就起：共享模式（probe 非空）下没有"请求查询向量"这一步，
    # 但下面的落点扫描仍然要耗时；此前 started 只在自行请求的分支里赋值，
    # 共享模式走到末尾记录诊断时直接 NameError，被 retrieve() 的兜底吞成
    # embedding_failed —— 一条完全正常的向量路被静默判死（审计 P1-1）。
    started = time.monotonic()
    if probe is not None:
        model = str(probe.get("model") or "")
        query_vector = probe.get("vector")
        reason = str(probe.get("reason") or "")
        if not model:
            return [], "profile_missing"
        if query_vector is None:
            return [], (reason if reason in {"profile_missing", "embedding_failed"}
                        else "embedding_failed")
    else:
        try:
            profile = get_chat_profile(settings, "embedding")
            model = str(profile.get("model") or "")
        except Exception as exc:  # noqa: BLE001 —— 配置缺失/损坏按 §九 降级
            log.info("向量路降级：embedding 档案不可用（%s）", exc)
            return [], "profile_missing"
        if not model:
            return [], "profile_missing"

        try:
            query_vector = _request_embeddings(profile, [query])[0]
        except Exception as exc:  # noqa: BLE001 —— 瞬时故障降级，不阻塞聊天
            diagnostics.emit("embedding", status="failed", model=model,
                             elapsed_ms=round((time.monotonic() - started) * 1000),
                             **diagnostics.error_details(exc))
            log.warning("向量路降级：查询向量请求失败（%s）", exc)
            return [], "embedding_failed"

    # 派生索引 × 当前版本过滤：段落必须仍在快照里（revision 一致、
    # 正文哈希一致）且向量模型与当前配置一致。
    by_entity: dict[tuple[str, str], dict[str, Any]] = {
        (str(src["source_kind"]), str(src["entity_id"])): src for src in sources
    }
    rows = conn.execute(
        "SELECT p.source_kind, p.entity_id, p.revision_id, p.body_sha256, "
        "p.paragraph_no, p.content, e.dimensions, e.vector_json "
        "FROM daily_recall_passages p "
        "JOIN daily_recall_passage_embeddings e ON e.passage_id = p.id "
        # 按配方过滤：换配方（切分/输入拼装方式变了）后旧向量与新向量不可比，
        # 混用等于拿两种尺子量同一批段落。旧配方行由 requeue 重建覆盖。
        "WHERE p.persona_id=? AND p.state='active' AND e.model=? AND e.recipe_version=?",
        (persona_id, model, EMBED_RECIPE_VERSION),
    ).fetchall()
    hits: list[dict[str, Any]] = []
    matched_any = False
    checked = invalid = dimension_mismatches = 0
    for row in rows:
        src = by_entity.get((str(row["source_kind"]), str(row["entity_id"])))
        if src is None:
            continue  # 来源已换版/失效：旧代次向量被当前版本过滤
        if str(row["revision_id"]) != str(src["revision_id"]):
            continue
        if str(row["body_sha256"]) != str(src["body_sha256"]):
            continue
        matched_any = True
        checked += 1
        try:
            vector = [float(v) for v in json.loads(row["vector_json"])]
        except (ValueError, TypeError):
            invalid += 1
            continue
        if len(vector) != int(row["dimensions"]) or not vector:
            invalid += 1
            continue
        if len(query_vector) != len(vector):
            dimension_mismatches += 1
        score = raw_cosine(query_vector, vector)
        hits.append({
            "source": src,
            "paragraph_no": int(row["paragraph_no"]),
            "content": str(row["content"]),
            "score": score,
        })
    diagnostics.emit("embedding", status="ok", model=model, query_dimensions=len(query_vector),
                     examined_rows=len(rows), current_rows=checked, invalid_vectors=invalid,
                     dimension_mismatches=dimension_mismatches,
                     elapsed_ms=round((time.monotonic() - started) * 1000))
    if not hits and not matched_any:
        return [], "no_vectors"
    hits.sort(key=lambda h: (-h["score"], h["source"]["entity_id"], h["paragraph_no"]))
    return hits[:top_k], "vector"


# ─────────────────────────────────────────────────────────────
# 另外三路提名（§6.3 Step 2，仅 v3）：FTS 关键词、Cue 线索、实体/日期
# ─────────────────────────────────────────────────────────────


def _paragraph_index(sources: list[dict[str, Any]]) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """按来源拆一次段，供三路提名复用（不重复读盘、不重复拆）。"""
    index: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for src in sources:
        try:
            index[(str(src["source_kind"]), str(src["entity_id"]))] = split_passages(str(src["body"]))
        except Exception:  # noqa: BLE001 —— 拆段失败只影响该来源的提名
            log.warning("提名拆段失败；entity_id=%s", src.get("entity_id"))
    return index


def _hit_from(
    src: dict[str, Any],
    paragraphs: list[dict[str, Any]],
    paragraph_no: int,
    *,
    score: float,
) -> dict[str, Any] | None:
    para = next((p for p in paragraphs if int(p["paragraph_no"]) == int(paragraph_no)), None)
    if para is None:
        return None
    return {
        "source": src,
        "paragraph_no": int(para["paragraph_no"]),
        "content": str(para["content"]),
        "char_start": int(para["char_start"]),
        "score": score,
    }


def fts_hits(
    conn: sqlite3.Connection,
    persona_id: str,
    sources: list[dict[str, Any]],
    query: str,
    *,
    top_k: int = DEFAULT_TOP_K,
) -> list[dict[str, Any]]:
    """FTS5 关键词提名（替代现场拆全量正文）。

    只对**命中的来源**拆段取正文——索引负责"哪几段可能相关"，正文仍以
    当前权威内容为准（revision 必须与快照一致），所以索引滞后不会注入旧正文。
    FTS 没建/没回填时返回空列表，调用方退回现场词面打分。
    """
    from . import daily_recall_fts

    rows = daily_recall_fts.search(
        conn, persona_id=persona_id, query=query, limit=max(top_k * 3, top_k))
    if not rows:
        return []
    by_entity = {(str(s["source_kind"]), str(s["entity_id"])): s for s in sources}
    seen: set[tuple[str, str, str, int]] = set()
    picked: list[tuple[dict[str, Any], sqlite3.Row]] = []
    wanted: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        key = (str(row["source_kind"]), str(row["entity_id"]))
        src = by_entity.get(key)
        if src is None or str(src["revision_id"]) != str(row["revision_id"]):
            continue
        position = (row["source_kind"], row["entity_id"], row["revision_id"], row["paragraph_no"])
        if position in seen:
            continue
        seen.add(position)
        picked.append((src, row))
        wanted[key] = src
    if not picked:
        return []
    # 只拆这次真正命中的来源。原来对全部来源拆段，等于"用了索引还付了全量
    # 拆段的钱"，索引反而没换来任何开销下降（审计 P2-3）。
    index = _paragraph_index(list(wanted.values()))
    hits: list[dict[str, Any]] = []
    for src, row in picked:
        key = (str(row["source_kind"]), str(src["entity_id"]))
        hit = _hit_from(src, index.get(key) or [], int(row["paragraph_no"]),
                        score=float(row["score"]))
        if hit is None:
            continue
        hits.append(hit)
        if len(hits) >= top_k:
            break
    return hits


def cue_hits(
    conn: sqlite3.Connection,
    persona_id: str,
    sources: list[dict[str, Any]],
    query_vector: list[float] | None,
    model: str,
    *,
    min_cosine: float = 0.55,
    top_k: int = DEFAULT_TOP_K,
) -> list[dict[str, Any]]:
    """Cue 短线索向量提名（§6.3 Step 2 第 2 路）。

    每条线索独立提名，命中后回落到所属原子记忆——落点段取与线索词面最
    接近的一段（线索就是"这条记忆的钩子"，钩子对应的往往是同一段）。
    分数是**原始余弦**，与正文向量同一尺度。
    """
    if not query_vector or not model:
        return []
    atomic = {
        (str(s["entity_id"]), str(s["revision_id"])): s
        for s in sources if str(s["source_kind"]) == SOURCE_ATOMIC
    }
    if not atomic:
        return []
    best: dict[str, tuple[float, str, int]] = {}
    for row in conn.execute(
        # 与正文向量同一把尺子：换配方后旧线索向量与新查询向量不可比，
        # 混用会把"配方其实变了"伪装成"线索命中"（审计 P2-4）。
        "SELECT atomic_memory_id, revision_id, cue_no, dimensions, vector_json "
        "FROM daily_recall_cue_embeddings "
        "WHERE persona_id=? AND model=? AND recipe_version=?",
        (persona_id, model, EMBED_RECIPE_VERSION),
    ):
        key = (str(row["atomic_memory_id"]), str(row["revision_id"]))
        if key not in atomic:
            continue  # 已换版/失效/不在快照：旧线索向量不提名
        try:
            vector = [float(v) for v in json.loads(row["vector_json"])]
        except (TypeError, ValueError):
            continue
        if not vector or len(vector) != int(row["dimensions"]):
            continue
        score = raw_cosine(query_vector, vector)
        if score < min_cosine:
            continue
        previous = best.get(key[0])
        if previous is None or score > previous[0]:
            best[key[0]] = (score, key[1], int(row["cue_no"]))
    if not best:
        return []

    index = _paragraph_index([atomic[(aid, rev)] for aid, (_score, rev, _cue) in best.items()])
    cues: dict[str, list[str]] = {}
    for atomic_id, (_score, revision_id, _cue_no) in best.items():
        row = conn.execute(
            "SELECT cues_json FROM daily_atomic_memory_revisions WHERE id=?",
            (revision_id,),
        ).fetchone()
        try:
            cues[atomic_id] = [str(c) for c in json.loads(row["cues_json"] or "[]")] if row else []
        except (TypeError, ValueError):
            cues[atomic_id] = []

    hits: list[dict[str, Any]] = []
    for atomic_id, (score, revision_id, cue_no) in best.items():
        src = atomic[(atomic_id, revision_id)]
        paragraphs = index.get((SOURCE_ATOMIC, atomic_id)) or []
        cue_text = (cues.get(atomic_id) or [""] * cue_no)[cue_no - 1] if cues.get(atomic_id) else ""
        target_no = 1
        if cue_text and paragraphs:
            cue_tokens = _tokens(cue_text)
            target_no = max(
                paragraphs,
                key=lambda p: _lexical_score(cue_tokens, src["title"], str(p["content"])),
            )["paragraph_no"]
        hit = _hit_from(src, paragraphs, int(target_no), score=score)
        if hit is not None:
            hits.append(hit)
    hits.sort(key=lambda h: (-h["score"], h["source"]["entity_id"], h["paragraph_no"]))
    return hits[:top_k]


#: 查询里的年月表达：只认"2026年11月"与"2026-11"，不做自然语言日期解析。
_PERIOD_PATTERNS = (
    re.compile(r"(\d{4})\s*年\s*(\d{1,2})\s*月"),
    re.compile(r"(\d{4})-(\d{1,2})(?!\d)"),
)


def _query_periods(query: str) -> list[str]:
    periods: list[str] = []
    for pattern in _PERIOD_PATTERNS:
        for year, month in pattern.findall(query):
            periods.append(f"{year}-{int(month):02d}")
    return list(dict.fromkeys(periods))


def entity_hits(
    conn: sqlite3.Connection,
    persona_id: str,
    sources: list[dict[str, Any]],
    query: str,
    *,
    top_k: int = DEFAULT_TOP_K,
) -> list[dict[str, Any]]:
    """实体/日期过滤提名（§6.3 Step 2 第 4 路，**只提名不直接注入**）。

    - 实体：``entities_json`` 里的名字（≥2 字）在消息里字面出现即提名；
    - 日期：消息里出现「某年某月」（含 ``YYYY-MM``），且该记忆事件日期
      落在同一月内即提名；
    - 分数只用于分路名次（RRF 用名次，不用分数），由精排决定是否注入。
    """
    atomic = [s for s in sources if str(s["source_kind"]) == SOURCE_ATOMIC]
    if not atomic:
        return []
    lowered = query.lower()
    periods = _query_periods(query)
    index = _paragraph_index(atomic)
    hits: list[dict[str, Any]] = []
    for src in atomic:
        try:
            entities = [str(e) for e in json.loads(src.get("entities_json") or "[]")]
        except (TypeError, ValueError):
            entities = []
        matched = [e for e in entities if len(e) >= 2 and e.lower() in lowered]
        if matched:
            paragraphs = index.get((SOURCE_ATOMIC, str(src["entity_id"]))) or []
            tokens = _tokens(matched[0])
            target_no = 1
            if paragraphs:
                target_no = max(
                    paragraphs,
                    key=lambda p: _lexical_score(tokens, src["title"], str(p["content"])),
                )["paragraph_no"]
            hit = _hit_from(src, paragraphs, int(target_no), score=1.0)
            if hit is not None:
                hits.append(hit)
            continue
        event_date = str(src.get("event_date") or "")
        if periods and event_date and any(event_date.startswith(p) for p in periods):
            hit = _hit_from(src, index.get((SOURCE_ATOMIC, str(src["entity_id"]))) or [],
                            1, score=0.9)
            if hit is not None:
                hits.append(hit)
    hits.sort(key=lambda h: (-h["score"], h["source"]["entity_id"], h["paragraph_no"]))
    return hits[:top_k]


# ─────────────────────────────────────────────────────────────
# 顶层入口
# ─────────────────────────────────────────────────────────────


def retrieve(
    settings: Settings,
    *,
    persona_id: str,
    query: str,
    exclude_atomic_ids: tuple[str, ...] | set[str] = (),
    top_k: int = DEFAULT_TOP_K,
    probe: dict[str, Any] | None = None,
    sources: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """双来源检索顶层入口：快照 → 关键词路 ∥ 向量路。

    四路提名固定启用；probe 复用同一次查询向量。

    返回::

        {"sources", "dropped",
         "keyword": [...],            # 关键词路候选（名次即列表序）
         "vector": [...] | [],        # 向量路候选（vector_mode != vector 时为 []）
         "cue": [...],                # 仅 four_way：Cue 线索提名
         "entity": [...],             # 仅 four_way：实体/日期提名
         "vector_mode": "...",        # vector / profile_missing / embedding_failed / no_vectors
         "mode": "keyword+vector" | "keyword_only" | "keyword+vector+cue+entity",
         "cosine_scale": "raw"}

    内部主动查询可传 ``sources``（已核验的普通记忆快照）；不传时仍使用原有
    自动召回快照范围，不因模型工具扩展而改变旧调用方。
    融合（RRF）、精排与去重属 daily_recall_rank；本函数不做。
    任何一路失败都不抛出——按 docs/26 §九 降级，聊天不因召回中断。
    """
    conn = connect(settings.db_path)
    try:
        if sources is None:
            snapshot = load_snapshot(
                conn, settings, persona_id=persona_id,
                exclude_atomic_ids=exclude_atomic_ids,
            )
            sources = snapshot["sources"]
        else:
            # Internal explicit lookup supplies its own verified memory-only
            # snapshot. Automatic callers retain the default scope unchanged.
            snapshot = {"sources": sources, "dropped": []}
        keyword: list[dict[str, Any]] = []
        try:
            keyword = fts_hits(conn, persona_id, sources, query, top_k=top_k)
        except Exception as exc:  # noqa: BLE001
            log.warning("FTS 提名失败，退回现场词面打分（%s）", exc)
            keyword = []
        if not keyword:
            keyword = keyword_hits(query, sources, top_k=top_k)
        cue: list[dict[str, Any]] = []
        entity: list[dict[str, Any]] = []
        try:
            vector, vector_mode = vector_hits(
                settings, conn, persona_id, sources, query, top_k=top_k,
                probe=probe,
            )
        except Exception as exc:  # noqa: BLE001 —— 索引读取等意外故障也降级（§九）
            log.warning("向量路降级：意外异常（%s）", exc)
            vector, vector_mode = [], "embedding_failed"
        try:
            cue = cue_hits(
                conn, persona_id, sources,
                (probe or {}).get("vector"), str((probe or {}).get("model") or ""),
                min_cosine=float(getattr(settings, "recall_cue_min_cosine", 0.55)),
                top_k=top_k,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("Cue 提名失败（%s）", exc)
            cue = []
        try:
            entity = entity_hits(conn, persona_id, sources, query, top_k=top_k)
        except Exception as exc:  # noqa: BLE001
            log.warning("实体/日期提名失败（%s）", exc)
            entity = []
    finally:
        conn.close()
    diagnostics.emit("retrieval", vector_mode=vector_mode, source_count=len(sources),
                     keyword=diagnostics.candidates(keyword), vector=diagnostics.candidates(vector),
                     cue=diagnostics.candidates(cue), entity=diagnostics.candidates(entity),
                     dropped_sources=snapshot["dropped"][:40])
    active = [name for name, hits in (
        ("keyword", keyword), ("vector", vector), ("cue", cue), ("entity", entity)) if hits]
    mode = "+".join(active) or "keyword_only"
    return {
        "sources": sources,
        "dropped": snapshot["dropped"],
        "keyword": keyword,
        "vector": vector,
        "cue": cue,
        "entity": entity,
        "vector_mode": vector_mode,
        "mode": mode,
        "cosine_scale": "raw",
    }
