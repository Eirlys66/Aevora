"""FTS5 关键词派生索引（Phase 3 §6.3 第 3 路）。

索引里存的是**预分词**结果，不是原始正文：jieba 词 + 中文 2-gram + 拉丁词。
用它取代旧的"每次请求把全部来源正文现场重拆再打分"
（``daily_recall_retrieval.keyword_hits``）。权威正文仍在
``daily_recall_passages.content``；FTS 是派生数据，坏了按任务重建。

两个设计取舍：

1. 用常规 FTS5 表（非 external content）并在表内带 UNINDEXED 元数据列。
   常规表本来就有 ``_content`` 影子表按行存全部列，元数据几乎不额外占空间，
   却省掉"命中后再回表"的一次连接与一次状态过滤。
2. 分数用 SQLite 自带 ``bm25()``：BM25 已含 IDF 权重，不再自建词频表。
   对外同时给原始 bm25（越小越好）和单调映射到 (0,1] 的 ``score``，
   供 RRF 之外的单路兜底判断使用；阈值默认仍不注入（未校准）。
"""
from __future__ import annotations

import json
import re
import sqlite3
from typing import Any, Iterable

from ..db import connect

#: 分词配方版本。分词规则一变就加一：查询侧按此列过滤，旧行自然失效，
#: 由 :func:`backfill_fts` 重建，不靠"记得清表"。
TOKENIZER_VERSION = "tok1"

#: 单次 MATCH 表达式最多使用的去重词条数：防止长句拼出上千个 OR 项。
MAX_QUERY_TERMS = 64

_CJK_RUN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
_LATIN_WORD = re.compile(r"[A-Za-z0-9_]+")
#: 中文虚词 2-gram：只压最没信息量的那一小撮，其余交给 bm25 的 IDF。
_CJK_STOP_BIGRAMS = frozenset({
    "的时", "了的", "我们", "你们", "他们", "这个", "那个", "就是", "还是",
    "因为", "所以", "但是", "然后", "一个", "没有", "什么", "可以", "已经",
})


def tokenize(text: str) -> list[str]:
    """正文/查询共用的分词：jieba 词 + 中文 2-gram + 小写拉丁词。

    两侧必须走同一个函数，否则索引与查询的词表对不上，命中率会无声下降。
    重复词保留（bm25 需要词频）。
    """
    if not text:
        return []
    tokens: list[str] = []
    for run in _CJK_RUN.findall(text):
        tokens.extend(word for word in _jieba_cut(run) if word.strip())
        for index in range(len(run) - 1):
            bigram = run[index:index + 2]
            if bigram not in _CJK_STOP_BIGRAMS:
                tokens.append(bigram)
    tokens.extend(word.lower() for word in _LATIN_WORD.findall(text))
    return tokens


def _jieba_cut(text: str) -> list[str]:
    try:
        import jieba
    except Exception:  # pragma: no cover - 依赖缺失时退化为纯 2-gram
        return []
    return list(jieba.cut(text, cut_all=False))


def tokenized(text: str) -> str:
    """FTS5 存储形态：空格分隔。unicode61 按空格切词，CJK 词保持完整。"""
    return " ".join(tokenize(text))


def match_expression(query: str, *, limit: int = MAX_QUERY_TERMS) -> str | None:
    """把查询拼成 FTS5 MATCH 表达式（OR 连接，去重、限量、转义）。"""
    terms: list[str] = []
    seen: set[str] = set()
    for token in tokenize(query):
        if token in seen:
            continue
        seen.add(token)
        terms.append(token)
        if len(terms) >= limit:
            break
    if not terms:
        return None
    return " OR ".join('"' + term.replace('"', '""') + '"' for term in terms)


def replace_revision(conn: sqlite3.Connection, rows: Iterable[dict[str, Any]]) -> int:
    """用给定行整体替换一个修订的 FTS 行（先删后插，幂等）。"""
    rows = list(rows)
    if not rows:
        return 0
    revision_ids = {str(row["revision_id"]) for row in rows}
    for revision_id in revision_ids:
        conn.execute("DELETE FROM daily_recall_fts WHERE revision_id=?", (revision_id,))
    written = 0
    for row in rows:
        conn.execute(
            "INSERT INTO daily_recall_fts "
            "(passage_id,persona_id,source_kind,entity_id,revision_id,paragraph_no,"
            " parser_version,generation,tokenizer_version,tokens) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                str(row["passage_id"]), str(row["persona_id"]), str(row["source_kind"]),
                str(row["entity_id"]), str(row["revision_id"]), int(row["paragraph_no"]),
                str(row["parser_version"]), int(row["generation"]),
                TOKENIZER_VERSION, str(row["tokens"]),
            ),
        )
        written += 1
    return written


def upsert_passages(conn: sqlite3.Connection, rows: Iterable[dict[str, Any]]) -> int:
    """按**段落**补写，不动同修订的其他段落（分批回填专用）。

    与 ``replace_revision`` 的区别就是那个"整份先删"：回填是分批取"缺行"的，
    一批可能只含某修订的两段，按整份删就是把这批删掉的写完、把不在批里的删没，
    下一批再把它们当缺失补回来——两批互相覆盖，永远补不齐（审计 P2-1）。
    """
    written = 0
    for row in rows:
        conn.execute("DELETE FROM daily_recall_fts WHERE passage_id=?",
                     (str(row["passage_id"]),))
        conn.execute(
            "INSERT INTO daily_recall_fts "
            "(passage_id,persona_id,source_kind,entity_id,revision_id,paragraph_no,"
            " parser_version,generation,tokenizer_version,tokens) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                str(row["passage_id"]), str(row["persona_id"]), str(row["source_kind"]),
                str(row["entity_id"]), str(row["revision_id"]), int(row["paragraph_no"]),
                str(row["parser_version"]), int(row["generation"]),
                TOKENIZER_VERSION, str(row["tokens"]),
            ),
        )
        written += 1
    return written


def delete_generations_before(
    conn: sqlite3.Connection, *, source_kind: str, entity_id: str, generation: int,
) -> int:
    """删掉同一实体旧代次的 FTS 行（与段落 superseded 同步）。"""
    return conn.execute(
        "DELETE FROM daily_recall_fts WHERE source_kind=? AND entity_id=? AND generation<?",
        (source_kind, entity_id, generation),
    ).rowcount


def delete_entity(conn: sqlite3.Connection, *, source_kind: str, entity_id: str) -> int:
    """实体被软删除时清掉它的全部 FTS 行。"""
    return conn.execute(
        "DELETE FROM daily_recall_fts WHERE source_kind=? AND entity_id=?",
        (source_kind, entity_id),
    ).rowcount


def search(
    conn: sqlite3.Connection,
    *,
    persona_id: str,
    query: str,
    limit: int = 40,
    source_kinds: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """FTS5 关键词提名。返回按相关度降序的候选（不含正文）。"""
    expression = match_expression(query)
    if expression is None:
        return []
    sql = (
        "SELECT passage_id, revision_id, source_kind, entity_id, paragraph_no, "
        "bm25(daily_recall_fts) AS rank FROM daily_recall_fts "
        "WHERE daily_recall_fts MATCH ? AND persona_id=? AND tokenizer_version=? "
        # 权威状态以段落表为准：FTS 行即使暂时领先（索引清理滞后），
        # 也不能把已 superseded 的段落当成候选。
        "AND EXISTS (SELECT 1 FROM daily_recall_passages p "
        "            WHERE p.id=daily_recall_fts.passage_id AND p.state='active')"
    )
    params: list[Any] = [expression, persona_id, TOKENIZER_VERSION]
    kinds = [str(kind) for kind in (source_kinds or [])]
    if kinds:
        sql += " AND source_kind IN (" + ",".join("?" * len(kinds)) + ")"
        params.extend(kinds)
    sql += " ORDER BY rank LIMIT ?"
    params.append(int(limit))
    try:
        rows = conn.execute(sql, params).fetchall()
    except sqlite3.Error:
        # FTS 只是提速手段：索引缺失/损坏时上层退回现场打分，不阻断聊天。
        return []
    results: list[dict[str, Any]] = []
    for row in rows:
        rank = float(row["rank"] or 0.0)
        # bm25 在 SQLite 里是负值、越负越相关。映射成 [0,1) 的**随相关度
        # 递增**的分：q/(1+q)。此前写成 1/(1+q) 是反的——那样越相关的候选
        # 分数越低，一旦拿它做单路兜底门槛就会把好候选挡在门外。
        quality = max(0.0, -rank)
        results.append({
            "passage_id": str(row["passage_id"]),
            "revision_id": str(row["revision_id"]),
            "source_kind": str(row["source_kind"]),
            "entity_id": str(row["entity_id"]),
            "paragraph_no": int(row["paragraph_no"]),
            "bm25": rank,
            "score": quality / (1.0 + quality),
        })
    return results


def count(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT count(*) FROM daily_recall_fts").fetchone()[0])


def missing_active_passages(conn: sqlite3.Connection, *, limit: int = 500) -> list[sqlite3.Row]:
    """active 段落里还没有当前分词版本 FTS 行的那些（回填用）。

    私密域的原子记忆不建普通索引：FTS 是可检索存储，把私密正文写进去等于
    给它留了一条平时不查、但确实存在的读取通道（审计 P1-3）。
    """
    return conn.execute(
        "SELECT p.id, p.persona_id, p.source_kind, p.entity_id, p.revision_id, "
        "p.paragraph_no, p.parser_version, p.generation, p.content "
        "FROM daily_recall_passages p "
        "WHERE p.state='active' AND p.source_kind IN ('atomic_memory','topic_digest','self_awareness') AND NOT ("
        "  p.source_kind='atomic_memory' AND EXISTS ("
        "    SELECT 1 FROM daily_atomic_memories m JOIN daily_domains d ON d.id=m.domain_id "
        "    WHERE m.id=p.entity_id AND COALESCE(d.system_key,'')='private')"
        ") AND NOT EXISTS ("
        "  SELECT 1 FROM daily_recall_fts f "
        "  WHERE f.passage_id=p.id AND f.tokenizer_version=?"
        ") ORDER BY p.created_at LIMIT ?",
        (TOKENIZER_VERSION, limit),
    ).fetchall()


def backfill_fts(settings, *, batch: int = 500, max_batches: int = 1000) -> dict[str, int]:
    """把 active 段落补进 FTS（v127→v128 升级后 FTS 为空，必须跑一次）。

    幂等：只补缺行，不重算已有行；分词版本变了也会因为过滤条件重新补。
    """
    written = 0
    batches = 0
    while batches < max_batches:
        conn = connect(settings.db_path)
        try:
            rows = missing_active_passages(conn, limit=batch)
            if not rows:
                break
            with conn:
                written += upsert_passages(conn, [
                    {
                        "passage_id": row["id"],
                        "persona_id": row["persona_id"],
                        "source_kind": row["source_kind"],
                        "entity_id": row["entity_id"],
                        "revision_id": row["revision_id"],
                        "paragraph_no": row["paragraph_no"],
                        "parser_version": row["parser_version"],
                        "generation": row["generation"],
                        "tokens": tokenized(str(row["content"])),
                    }
                    for row in rows
                ])
        finally:
            conn.close()
        batches += 1
        if len(rows) < batch:
            break
    return {"batches": batches, "passages": written}


def backfill_cues(settings, *, batch: int = 50, max_batches: int = 200) -> dict[str, int]:
    """补 Cue 向量：当前修订的 cues_json 有内容但库里没有当前模型向量的修订。

    需要 embedding 档案；档案缺失时返回 ``{"cues": 0, "skipped": 1}``，
    不抛错——与索引任务"配置性缺失只跳过向量"一致。
    """
    from . import daily_recall_index as index

    try:
        from ..model_profiles import get_chat_profile

        profile = get_chat_profile(settings, "embedding")
    except Exception:  # noqa: BLE001 —— 配置缺失只跳过，不阻断
        return {"cues": 0, "revisions": 0, "skipped": 1}
    model = str(profile.get("model") or "")
    if not model:
        return {"cues": 0, "revisions": 0, "skipped": 1}

    written = 0
    revisions = 0
    for _ in range(max_batches):
        conn = connect(settings.db_path)
        try:
            rows = conn.execute(
                "SELECT m.id AS atomic_memory_id, m.persona_id, r.id AS revision_id, "
                "r.cues_json FROM daily_atomic_memories m "
                "JOIN daily_domains d ON d.id=m.domain_id "
                "JOIN daily_atomic_memory_revisions r ON r.id=m.current_revision_id "
                "WHERE m.status='active' AND r.state='current' AND r.cues_json<>'[]' "
                # 私密域线索不外发：回填会把 cue 文本送进普通 Embedding 服务，
                # 再把向量写进普通线索索引——那等于"私密内容出过一次网、还留了
                # 一份可检索副本"（审计 P1-3）。
                "AND COALESCE(d.system_key,'')<>'private' "
                "AND NOT EXISTS ("
                "  SELECT 1 FROM daily_recall_cue_embeddings c "
                "  WHERE c.atomic_memory_id=m.id AND c.revision_id=r.id AND c.model=?"
                ") ORDER BY r.created_at LIMIT ?",
                (model, batch),
            ).fetchall()
            if not rows:
                break
            pending: list[tuple[dict[str, Any], list[str]]] = []
            for row in rows:
                cues = parse_cues(row["cues_json"])
                if cues:
                    pending.append((dict(row), cues))
            if not pending:
                break
            texts = [cue for _, cues in pending for cue in cues]
            vectors = index._request_embeddings(profile, texts)
            cursor = 0
            with conn:
                for row, cues in pending:
                    conn.execute(
                        "DELETE FROM daily_recall_cue_embeddings "
                        "WHERE atomic_memory_id=? AND model=?",
                        (row["atomic_memory_id"], model),
                    )
                    for cue_no, cue in enumerate(cues, 1):
                        conn.execute(
                            "INSERT INTO daily_recall_cue_embeddings "
                            "(persona_id,atomic_memory_id,revision_id,cue_no,cue_text_sha256,"
                            " model,dimensions,vector_json,recipe_version,created_at) "
                            "VALUES (?,?,?,?,?,?,?,?,?,strftime('%Y-%m-%dT%H:%M:%SZ','now'))",
                            (
                                row["persona_id"], row["atomic_memory_id"], row["revision_id"],
                                cue_no, _sha256(cue), model, len(vectors[cursor]),
                                json.dumps(vectors[cursor], ensure_ascii=False),
                                index.EMBED_RECIPE_VERSION,
                            ),
                        )
                        cursor += 1
                        written += 1
                    revisions += 1
        finally:
            conn.close()
        if len(rows) < batch:
            break
    return {"cues": written, "revisions": revisions, "skipped": 0}


def parse_cues(raw: Any) -> list[str]:
    """解析 cues_json：只接受字符串数组，去空、去重、最多 4 条。"""
    if not raw:
        return []
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return []
    if not isinstance(value, (list, tuple)):
        return []
    cues: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            continue
        cue = item.strip()
        if not cue or cue in seen:
            continue
        seen.add(cue)
        cues.append(cue)
        if len(cues) >= 4:
            break
    return cues


def _sha256(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode("utf-8")).hexdigest()
