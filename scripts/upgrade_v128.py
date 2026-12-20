#!/usr/bin/env python3
"""Explicit v127 -> v128: Phase 3 recall index base.

Adds three purely additive pieces:

1. ``daily_recall_fts`` — FTS5 virtual table holding **pre-tokenized** passage
   text (jieba + CJK 2-gram), replacing the per-request full-body re-split.
2. ``daily_recall_cue_embeddings`` — one vector per atomic-memory cue, used by
   the precise-recall cue nomination path.
3. ``daily_recall_passage_embeddings.recipe_version`` — vector recipe identity
   so a changed input recipe can be detected and rebuilt.

No existing rows are rewritten and the FTS index starts **empty**: it is派生
data, repopulated by the recall index jobs. A running instance therefore needs
an explicit FTS backfill after this migration before the v3 recall path is
enabled; vectors are unaffected.

Stop writers and verify a consistent backup before upgrading a running instance.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sqlite3

SOURCE_VERSION = "127"
TARGET_VERSION = "128"

V128_SQL: tuple[str, ...] = (
    # FTS5 只存分词结果；权威正文仍在 daily_recall_passages.content。
    """CREATE VIRTUAL TABLE IF NOT EXISTS daily_recall_fts USING fts5(
        passage_id        UNINDEXED,
        persona_id        UNINDEXED,
        source_kind       UNINDEXED,
        entity_id         UNINDEXED,
        revision_id       UNINDEXED,
        paragraph_no      UNINDEXED,
        parser_version    UNINDEXED,
        generation        UNINDEXED,
        tokenizer_version UNINDEXED,
        tokens,
        tokenize = 'unicode61 remove_diacritics 2'
    )""",
    """CREATE TABLE IF NOT EXISTS daily_recall_cue_embeddings (
        persona_id       TEXT NOT NULL,
        atomic_memory_id TEXT NOT NULL,
        revision_id      TEXT NOT NULL,
        cue_no           INTEGER NOT NULL CHECK (cue_no >= 1),
        cue_text_sha256  TEXT NOT NULL CHECK (length(cue_text_sha256) = 64),
        model            TEXT NOT NULL,
        dimensions       INTEGER NOT NULL CHECK (dimensions > 0),
        vector_json      TEXT NOT NULL CHECK (json_valid(vector_json)),
        recipe_version   TEXT NOT NULL DEFAULT 'r1',
        created_at       TEXT NOT NULL,
        PRIMARY KEY (atomic_memory_id, revision_id, cue_no, model)
    )""",
    """CREATE INDEX IF NOT EXISTS idx_daily_recall_cue_embeddings_revision
        ON daily_recall_cue_embeddings (persona_id, revision_id)""",
)


def _add_column_if_missing(conn: sqlite3.Connection, table: str, col: str, spec: str) -> None:
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    if col not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {spec}")


def _verify_v128(conn: sqlite3.Connection) -> None:
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table in ("daily_recall_fts", "daily_recall_cue_embeddings"):
        if table not in names:
            raise RuntimeError(f"v128 校验失败：缺少 {table}")

    embedding_cols = {r[1] for r in conn.execute(
        "PRAGMA table_info(daily_recall_passage_embeddings)")}
    if "recipe_version" not in embedding_cols:
        raise RuntimeError("v128 校验失败：段落向量表缺 recipe_version")

    cue_cols = {r[1] for r in conn.execute("PRAGMA table_info(daily_recall_cue_embeddings)")}
    missing = {"persona_id", "atomic_memory_id", "revision_id", "cue_no",
               "cue_text_sha256", "model", "dimensions", "vector_json",
               "recipe_version", "created_at"} - cue_cols
    if missing:
        raise RuntimeError(f"v128 校验失败：线索向量表缺列 {sorted(missing)}")

    # FTS5 未编译时建表会失败；这里再显式确认表真的可查询（而不是只留在
    # sqlite_master 里的坏壳），避免把问题推迟到第一次召回。
    try:
        conn.execute("SELECT count(*) FROM daily_recall_fts").fetchone()
    except sqlite3.Error as exc:  # pragma: no cover - 环境缺 FTS5 时才会走到
        raise RuntimeError("v128 校验失败：daily_recall_fts 不可查询（FTS5 未启用）") from exc

    # 既有向量必须已回填默认配方版本，否则后续重建判定会漏掉历史行。
    stale = conn.execute(
        "SELECT count(*) FROM daily_recall_passage_embeddings "
        "WHERE recipe_version IS NULL OR recipe_version=''"
    ).fetchone()[0]
    if stale:
        raise RuntimeError(f"v128 校验失败：{stale} 条段落向量缺 recipe_version")

    if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        raise RuntimeError("v128 校验失败：integrity_check 未通过")
    if conn.execute("PRAGMA foreign_key_check").fetchall():
        raise RuntimeError("v128 校验失败：外键检查未通过")


def upgrade(db_path: Path) -> None:
    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=rw", uri=True, isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if row is None or row[0] not in {SOURCE_VERSION, TARGET_VERSION}:
            raise RuntimeError("仅支持v127→v128，不允许跳版")

        # 有活动处理就拒绝迁移：建 FTS 虚表与补列都在写窗口里，正在跑的整理/
        # 检索任务会拿到半成品结构（交接文档写了"拒绝活动处理"，此前脚本并没有
        # 这条检查——审计 P2-5）。列表沿用 v125 那套，另加 Phase 2 夜间任务与
        # 召回索引任务。
        for table, condition in (
            ("jobs", "status IN ('leased','running')"),
            ("daily_turns", "status='pending'"),
            ("daily_turn_attempts", "status='running'"),
            ("daily_distillations", "status='running'"),
            ("daily_material_pool", "state='judging'"),
            ("daily_topic_synthesis_runs", "status IN ('running','synthesizing')"),
            ("daily_reflection_reviews", "status='running'"),
            ("daily_cognition_review_runs", "status='running'"),
            ("daily_nightly_runs", "status IN ('planning','executing')"),
            ("daily_recall_index_jobs", "status IN ('leased','running')"),
        ):
            try:
                busy = conn.execute(
                    f"SELECT 1 FROM {table} WHERE {condition} LIMIT 1").fetchone()
            except sqlite3.OperationalError:
                # 老库可能还没有这张表（例如从未跑过 Phase 2）；没有就不算忙。
                continue
            if busy:
                raise RuntimeError("存在活动处理，请结清并停服务后迁移：" + table)

        if row[0] == SOURCE_VERSION:
            for stmt in V128_SQL:
                conn.execute(stmt)
            _add_column_if_missing(
                conn, "daily_recall_passage_embeddings", "recipe_version",
                "TEXT NOT NULL DEFAULT 'r1'",
            )
            conn.execute(
                "UPDATE meta SET value=?, updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') "
                "WHERE key='schema_version'",
                (TARGET_VERSION,),
            )

        # 幂等补齐：已标 128 但缺列/缺表的库（例如中途失败后人工处理过）在这里收敛，
        # 不让"版本号对、结构不对"的库继续运行。
        for stmt in V128_SQL:
            conn.execute(stmt)
        _add_column_if_missing(
            conn, "daily_recall_passage_embeddings", "recipe_version",
            "TEXT NOT NULL DEFAULT 'r1'",
        )

        _verify_v128(conn)
        conn.execute("COMMIT")
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("db_path", type=Path)
    upgrade(parser.parse_args().db_path)
