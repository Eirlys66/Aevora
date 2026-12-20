#!/usr/bin/env python3
"""Explicit v126 -> v127: Phase 2 nightly consolidation tables, atomic topic
dispositions/sources, cross-domain topic links, and daily_topics extensions.

Adds five new tables (daily_nightly_runs, daily_nightly_plan_items,
daily_topic_digest_atomic_sources, daily_atomic_topic_dispositions,
daily_topic_links) and three new columns on daily_topics (aliases_json,
scope_desc, topic_embedding). Purely additive — no existing rows are rewritten.

Stop writers and verify a consistent backup before upgrading a running instance.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sqlite3

SOURCE_VERSION = "126"
TARGET_VERSION = "127"

TOPICS_ADD_COLS: tuple[tuple[str, str], ...] = (
    ("aliases_json", "TEXT NOT NULL DEFAULT '[]' CHECK (aliases_json IS NULL OR json_valid(aliases_json))"),
    ("scope_desc", "TEXT CHECK (scope_desc IS NULL OR length(scope_desc) <= 40)"),
    ("topic_embedding", "TEXT"),
)

P2_TABLES_SQL: tuple[str, ...] = (
    # ------------------------------------------------------------------
    # 夜间巩固运行表：一次 05:00 运行一个 persona 一条记录。
    # ------------------------------------------------------------------
    """CREATE TABLE IF NOT EXISTS daily_nightly_runs (
        id                     TEXT PRIMARY KEY,
        persona_id             TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
        run_date               TEXT NOT NULL,
        status                 TEXT NOT NULL DEFAULT 'planning'
                               CHECK (status IN ('planning', 'executing', 'completed',
                                                 'failed', 'skipped')),
        lease_token            TEXT,
        lease_until            TEXT,
        reviewed_domains_json  TEXT NOT NULL DEFAULT '[]'
                               CHECK (json_valid(reviewed_domains_json)
                                      AND json_type(reviewed_domains_json) = 'array'),
        inspected_snapshot_json TEXT NOT NULL DEFAULT '{}'
                               CHECK (json_valid(inspected_snapshot_json)
                                      AND json_type(inspected_snapshot_json) = 'object'),
        last_rotated_domain_id TEXT,
        step_count             INTEGER NOT NULL DEFAULT 0 CHECK (step_count >= 0),
        note                   TEXT,
        started_at             TEXT,
        finished_at            TEXT,
        created_at             TEXT NOT NULL,
        updated_at             TEXT NOT NULL,
        UNIQUE (persona_id, run_date)
    )""",
    """CREATE INDEX IF NOT EXISTS idx_daily_nightly_runs_persona_date
        ON daily_nightly_runs (persona_id, run_date DESC)""",

    # ------------------------------------------------------------------
    # 夜间计划单：一次运行内对一个域的一条处置计划。
    # ------------------------------------------------------------------
    """CREATE TABLE IF NOT EXISTS daily_nightly_plan_items (
        id                      TEXT PRIMARY KEY,
        run_id                  TEXT NOT NULL REFERENCES daily_nightly_runs (id) ON DELETE RESTRICT,
        persona_id              TEXT NOT NULL,
        domain_id               TEXT NOT NULL REFERENCES daily_domains (id) ON DELETE RESTRICT,
        action                  TEXT NOT NULL
                                CHECK (action IN ('assign_existing', 'create_topic')),
        target_topic_id         TEXT NOT NULL,
        proposed_title          TEXT,
        proposed_scope_desc     TEXT CHECK (proposed_scope_desc IS NULL
                                            OR length(proposed_scope_desc) <= 40),
        proposal_sha256         TEXT CHECK (proposal_sha256 IS NULL
                                            OR length(proposal_sha256) = 64),
        topic_embedding         TEXT,
        atomic_refs_json        TEXT NOT NULL DEFAULT '[]'
                                CHECK (json_valid(atomic_refs_json)
                                       AND json_type(atomic_refs_json) = 'array'),
        base_digest_revision_id TEXT,
        merged_into_item_id     TEXT,
        status                  TEXT NOT NULL DEFAULT 'planned'
                                CHECK (status IN ('planned', 'running', 'artifact_ready',
                                                  'succeeded', 'no_change', 'failed',
                                                  'merged', 'invalidated')),
        lease_token             TEXT,
        lease_until             TEXT,
        staged_artifact_json    TEXT CHECK (staged_artifact_json IS NULL
                                            OR json_valid(staged_artifact_json)),
        result_topic_id         TEXT,
        result_digest_revision_id TEXT,
        attempts                INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
        error_code              TEXT,
        error_detail            TEXT,
        created_at              TEXT NOT NULL,
        updated_at              TEXT NOT NULL,
        UNIQUE (run_id, domain_id, id)
    )""",
    """CREATE INDEX IF NOT EXISTS idx_daily_nightly_plan_items_run
        ON daily_nightly_plan_items (run_id, status)""",
    """CREATE INDEX IF NOT EXISTS idx_daily_nightly_plan_items_domain
        ON daily_nightly_plan_items (persona_id, domain_id, status)""",

    # ------------------------------------------------------------------
    # 主题摘要—原子记忆来源表（独立于旧的段落级 daily_topic_digest_sources）。
    # ------------------------------------------------------------------
    """CREATE TABLE IF NOT EXISTS daily_topic_digest_atomic_sources (
        id                       TEXT PRIMARY KEY,
        digest_revision_id       TEXT NOT NULL
                                 REFERENCES daily_topic_digest_revisions (id) ON DELETE RESTRICT,
        persona_id               TEXT NOT NULL,
        topic_id                 TEXT NOT NULL,
        atomic_memory_id         TEXT NOT NULL,
        atomic_revision_id       TEXT NOT NULL,
        disposition              TEXT NOT NULL
                                 CHECK (disposition IN ('cited', 'covered')),
        carried_from_revision_id TEXT
                                 REFERENCES daily_topic_digest_revisions (id) ON DELETE RESTRICT,
        coverage_basis           TEXT,
        created_at               TEXT NOT NULL,
        UNIQUE (digest_revision_id, atomic_memory_id, atomic_revision_id)
    )""",
    """CREATE INDEX IF NOT EXISTS idx_daily_topic_digest_atomic_sources_topic
        ON daily_topic_digest_atomic_sources (topic_id, digest_revision_id)""",
    """CREATE INDEX IF NOT EXISTS idx_daily_topic_digest_atomic_sources_atomic
        ON daily_topic_digest_atomic_sources (atomic_memory_id, atomic_revision_id)""",

    # ------------------------------------------------------------------
    # 原子记忆主题处置留痕表：精确区分 covered / absorbed / considered。
    # ------------------------------------------------------------------
    """CREATE TABLE IF NOT EXISTS daily_atomic_topic_dispositions (
        id                     TEXT PRIMARY KEY,
        persona_id             TEXT NOT NULL,
        atomic_memory_id       TEXT NOT NULL,
        atomic_revision_id     TEXT NOT NULL,
        topic_id               TEXT NOT NULL,
        run_id                 TEXT,
        plan_item_id           TEXT,
        outcome                TEXT NOT NULL
                               CHECK (outcome IN ('covered', 'absorbed', 'considered')),
        digest_revision_id     TEXT
                               REFERENCES daily_topic_digest_revisions (id) ON DELETE RESTRICT,
        coverage_basis         TEXT,
        created_at             TEXT NOT NULL
    )""",
    """CREATE INDEX IF NOT EXISTS idx_daily_atomic_topic_dispositions_atomic
        ON daily_atomic_topic_dispositions (atomic_memory_id, atomic_revision_id, created_at DESC)""",
    """CREATE INDEX IF NOT EXISTS idx_daily_atomic_topic_dispositions_topic
        ON daily_atomic_topic_dispositions (topic_id, created_at DESC)""",

    # ------------------------------------------------------------------
    # 主题跨域连线表（仅表结构 + API，暂不做后台自动连线）。
    # ------------------------------------------------------------------
    """CREATE TABLE IF NOT EXISTS daily_topic_links (
        id               TEXT PRIMARY KEY,
        persona_id       TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
        source_topic_id  TEXT NOT NULL REFERENCES daily_topics (id) ON DELETE RESTRICT,
        target_topic_id  TEXT NOT NULL REFERENCES daily_topics (id) ON DELETE RESTRICT,
        relation_note    TEXT,
        created_by       TEXT NOT NULL DEFAULT 'model'
                         CHECK (created_by IN ('model', 'human')),
        status           TEXT NOT NULL DEFAULT 'active'
                         CHECK (status IN ('active', 'removed')),
        created_at       TEXT NOT NULL,
        CHECK (source_topic_id != target_topic_id),
        UNIQUE (persona_id, source_topic_id, target_topic_id)
    )""",
    """CREATE INDEX IF NOT EXISTS idx_daily_topic_links_source
        ON daily_topic_links (source_topic_id, status)""",
    """CREATE INDEX IF NOT EXISTS idx_daily_topic_links_target
        ON daily_topic_links (target_topic_id, status)""",
)


def _verify_v127(conn: sqlite3.Connection) -> None:
    topic_cols = {r[1] for r in conn.execute("PRAGMA table_info(daily_topics)")}
    for col in ("aliases_json", "scope_desc", "topic_embedding"):
        if col not in topic_cols:
            raise RuntimeError(f"v127结构不完整：daily_topics 缺少 {col}")
    # 计划单与运行表在后来的修订中追加了列，必须逐一核对。
    plan_cols = {r[1] for r in conn.execute("PRAGMA table_info(daily_nightly_plan_items)")}
    if "topic_embedding" not in plan_cols:
        raise RuntimeError("v127结构不完整：daily_nightly_plan_items 缺少 topic_embedding")
    run_cols = {r[1] for r in conn.execute("PRAGMA table_info(daily_nightly_runs)")}
    if "inspected_snapshot_json" not in run_cols:
        raise RuntimeError("v127结构不完整：daily_nightly_runs 缺少 inspected_snapshot_json")
    for tbl in (
        "daily_nightly_runs",
        "daily_nightly_plan_items",
        "daily_topic_digest_atomic_sources",
        "daily_atomic_topic_dispositions",
        "daily_topic_links",
    ):
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tbl,)
        ).fetchone() is None:
            raise RuntimeError(f"v127结构不完整：缺少表 {tbl}")
    if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        raise RuntimeError("完整性检查失败")
    if conn.execute("PRAGMA foreign_key_check").fetchall():
        raise RuntimeError("外键检查失败")


def _add_column_if_missing(conn: sqlite3.Connection, table: str, col: str, spec: str) -> None:
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    if col not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {spec}")


def upgrade(db_path: Path) -> None:
    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=rw", uri=True, isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if row is None or row[0] not in {SOURCE_VERSION, TARGET_VERSION}:
            raise RuntimeError("仅支持v126→v127，不允许跳版")

        if row[0] == SOURCE_VERSION:
            existing_topics = {r[1] for r in conn.execute("PRAGMA table_info(daily_topics)")}
            for col, spec in TOPICS_ADD_COLS:
                if col not in existing_topics:
                    conn.execute(f"ALTER TABLE daily_topics ADD COLUMN {col} {spec}")

            for stmt in P2_TABLES_SQL:
                conn.execute(stmt)

            conn.execute(
                "UPDATE meta SET value=?, updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') "
                "WHERE key='schema_version'",
                (TARGET_VERSION,),
            )

        # 幂等补列：已迁移到 v127 的旧库可能缺少后续追加的列（topic_embedding /
        # inspected_snapshot_json），在此统一补齐，避免"沿用 127 却接受缺列库"。
        _add_column_if_missing(conn, "daily_nightly_plan_items", "topic_embedding", "TEXT")
        _add_column_if_missing(
            conn, "daily_nightly_runs", "inspected_snapshot_json",
            "TEXT NOT NULL DEFAULT '{}'",
        )

        _verify_v127(conn)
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
