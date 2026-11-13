"""双来源检索：批次 T1 + 当前主题摘要的权威快照、关键词路与向量路。

docs/26 §六/§九/§十一.2。本模块只产出两路带名次的候选（供精排与 RRF
消费），不融合、不注入、不调用大模型（embedding 是外部小模型调用）。

来源边界（docs/26 §一）：

- 只收批次 T1（``memory_kind='batch'``、``status='active'``、current revision）
  与 active 主题的当前摘要（``digests.status='ok'``、current revision）；
- 材料、归属判定、覆盖结论、旧 event、心语卡/自我觉察/核心认知、T0
  一律不进快照；被摘要吸收的 T1 不受 disposition 影响，仍可召回；
- 每条来源读权威正文并校验 sha256；哈希不符/文件不可读/版本指针漂移的
  来源丢弃并记录原因，绝不注入旧正文。

两路检索（docs/26 §六）：

- 关键词路**始终读取当前权威正文**：对校验过的正文现场做确定性拆段
  （与索引侧同一拆段器，结果必然一致）再打分。完全不依赖索引表——
  索引落后、重建期间、向量配置缺失都不阻塞关键词路；
- 向量路读取派生索引并**并联查当前版本**：段落必须属于来源当前
  revision、``body_sha256`` 与权威正文一致、embedding 模型与当前配置
  一致，三者任一不满足即不产出向量候选（旧代次向量被当前版本过滤）。

向量模型配置接口（与索引侧同一入口，不另起炉灶）：

- 模型角色 ``embedding``；``GET /api/model-profiles`` 查看、
  ``PUT /api/model-profiles/embedding`` 配置（provider/base_url/model/api_key）；
- 服务端读取走 ``get_chat_profile(settings, "embedding")``，检索侧
  **调用时解析**、不缓存模型名——换模型即时生效，旧模型向量因模型
  过滤自动失效，等新代次索引接管；
- 档案缺失/请求失败按 §九 降级为纯关键词路（``vector_mode`` 记原因），
  不阻塞聊天。
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from typing import Any

from ..config import Settings
from ..db import connect
from ..model_profiles import get_chat_profile
from .daily_recall import _cosine, _lexical_score, _request_embeddings, _tokens
from .daily_recall_index import PARSER_VERSION, _read_body, split_passages

log = logging.getLogger("aevora.daily.recall_retrieval")

SOURCE_BATCH = "batch"
SOURCE_DIGEST = "topic_digest"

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
    exclude_memory_ids: tuple[str, ...] | set[str] = (),
) -> dict[str, Any]:
    """装载双来源权威快照：读指针 → 读正文 → 验哈希。

    返回 ``{"sources": [...], "dropped": [...]}``。每条 source::

        {"source_kind", "entity_id", "memory_id"|"topic_id"+"digest_id",
         "revision_id", "title", "body", "body_sha256"}

    exclude_memory_ids 只作用于批次 T1（最新直注 T1 当轮排除）。
    本函数只读库，不开事务、不写任何表。
    """
    excluded = set(exclude_memory_ids)
    sources: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []

    def _drop(kind: str, entity_id: str, reason: str) -> None:
        dropped.append({"source_kind": kind, "entity_id": entity_id, "reason": reason})
        log.info("召回快照丢弃来源 %s/%s：%s", kind, entity_id, reason)

    batch_rows = conn.execute(
        "SELECT m.id AS memory_id, r.id AS revision_id, r.title, r.sha256, "
        "r.relative_path, r.state "
        "FROM daily_memories m JOIN daily_memory_revisions r "
        "ON r.id = m.current_revision_id "
        "WHERE m.persona_id=? AND m.memory_kind='batch' AND m.status='active' "
        "ORDER BY m.id",
        (persona_id,),
    ).fetchall()
    for row in batch_rows:
        memory_id = str(row["memory_id"])
        if memory_id in excluded:
            _drop(SOURCE_BATCH, memory_id, "excluded_latest_injected")
            continue
        src = _verified_source(
            settings, row, source_kind=SOURCE_BATCH, entity_id=memory_id,
            extra={"memory_id": memory_id},
        )
        if src is None:
            _drop(SOURCE_BATCH, memory_id, "unverifiable")
            continue
        sources.append(src)

    digest_rows = conn.execute(
        "SELECT d.id AS digest_id, d.topic_id, r.id AS revision_id, r.title, "
        "r.sha256, r.relative_path, r.state "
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
            extra={"topic_id": str(row["topic_id"]), "digest_id": digest_id},
        )
        if src is None:
            _drop(SOURCE_DIGEST, digest_id, "unverifiable")
            continue
        sources.append(src)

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


def vector_hits(
    settings: Settings,
    conn: sqlite3.Connection,
    persona_id: str,
    sources: list[dict[str, Any]],
    query: str,
    *,
    top_k: int = DEFAULT_TOP_K,
) -> tuple[list[dict[str, Any]], str]:
    """向量路。返回 ``(hits, vector_mode)``。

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
        "WHERE p.persona_id=? AND p.state='active' AND e.model=?",
        (persona_id, model),
    ).fetchall()
    hits: list[dict[str, Any]] = []
    matched_any = False
    for row in rows:
        src = by_entity.get((str(row["source_kind"]), str(row["entity_id"])))
        if src is None:
            continue  # 来源已换版/失效：旧代次向量被当前版本过滤
        if str(row["revision_id"]) != str(src["revision_id"]):
            continue
        if str(row["body_sha256"]) != str(src["body_sha256"]):
            continue
        matched_any = True
        try:
            vector = [float(v) for v in json.loads(row["vector_json"])]
        except (ValueError, TypeError):
            continue
        if len(vector) != int(row["dimensions"]) or not vector:
            continue
        score = _cosine(query_vector, vector)
        hits.append({
            "source": src,
            "paragraph_no": int(row["paragraph_no"]),
            "content": str(row["content"]),
            "score": score,
        })
    if not hits and not matched_any:
        return [], "no_vectors"
    hits.sort(key=lambda h: (-h["score"], h["source"]["entity_id"], h["paragraph_no"]))
    return hits[:top_k], "vector"


# ─────────────────────────────────────────────────────────────
# 顶层入口
# ─────────────────────────────────────────────────────────────


def retrieve(
    settings: Settings,
    *,
    persona_id: str,
    query: str,
    exclude_memory_ids: tuple[str, ...] | set[str] = (),
    top_k: int = DEFAULT_TOP_K,
) -> dict[str, Any]:
    """双来源检索顶层入口：快照 → 关键词路 ∥ 向量路。

    返回::

        {"sources", "dropped",
         "keyword": [...],            # 关键词路候选（名次即列表序）
         "vector": [...] | [],        # 向量路候选（vector_mode != vector 时为 []）
         "vector_mode": "...",        # vector / profile_missing / embedding_failed / no_vectors
         "mode": "keyword+vector" | "keyword_only"}

    融合（RRF）、精排与去重属 daily_recall_rank；本函数不做。
    任何一路失败都不抛出——按 docs/26 §九 降级，聊天不因召回中断。
    """
    conn = connect(settings.db_path)
    try:
        snapshot = load_snapshot(
            conn, settings, persona_id=persona_id,
            exclude_memory_ids=exclude_memory_ids,
        )
        sources = snapshot["sources"]
        keyword = keyword_hits(query, sources, top_k=top_k)
        try:
            vector, vector_mode = vector_hits(
                settings, conn, persona_id, sources, query, top_k=top_k,
            )
        except Exception as exc:  # noqa: BLE001 —— 索引读取等意外故障也降级（§九）
            log.warning("向量路降级：意外异常（%s）", exc)
            vector, vector_mode = [], "embedding_failed"
    finally:
        conn.close()
    return {
        "sources": sources,
        "dropped": snapshot["dropped"],
        "keyword": keyword,
        "vector": vector,
        "vector_mode": vector_mode,
        "mode": "keyword+vector" if vector_mode == "vector" else "keyword_only",
    }
