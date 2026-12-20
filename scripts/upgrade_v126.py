#!/usr/bin/env python3
"""Explicit v125 -> v126: Phase 1 atomic memory foundation, 7-domain system_key,
topic domain_id, atomic emotion-card links, and widened recall source_kind.

Stop writers and verify a consistent backup before upgrading a running instance.
Rebuilds daily_recall_index_jobs, daily_recall_passages, and daily_recall_state
to widen source_kind CHECK to ('batch', 'topic_digest', 'atomic_memory') while
preserving all existing rows, indexes, and foreign-key integrity.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sqlite3

SOURCE_VERSION = "125"
TARGET_VERSION = "126"

DISTILLATION_ADD_COLS: tuple[tuple[str, str], ...] = (
    ("output_kind", "TEXT NOT NULL DEFAULT 'legacy_t1' CHECK (output_kind IN ('legacy_t1', 'atomic'))"),
    ("staged_items_json", "TEXT CHECK (staged_items_json IS NULL OR json_valid(staged_items_json))"),
    ("snapshot_path", "TEXT"),
    ("snapshot_sha256", "TEXT CHECK (snapshot_sha256 IS NULL OR length(snapshot_sha256) = 64)"),
    ("atomic_count", "INTEGER CHECK (atomic_count IS NULL OR atomic_count >= 0)"),
    ("is_empty_ok", "INTEGER NOT NULL DEFAULT 0 CHECK (is_empty_ok IN (0, 1))"),
)

ATOMIC_TABLES_SQL: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS daily_atomic_memories (
        id                           TEXT PRIMARY KEY,
        batch_id                     TEXT REFERENCES daily_distillations (id) ON DELETE RESTRICT,
        item_ordinal                 INTEGER CHECK (item_ordinal IS NULL OR item_ordinal >= 0),
        persona_id                   TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
        conversation_id              TEXT REFERENCES daily_conversations (id) ON DELETE RESTRICT,
        status                       TEXT NOT NULL DEFAULT 'active'
                                     CHECK (status IN ('active', 'archived', 'deleted')),
        current_revision_id          TEXT,
        domain_id                    TEXT NOT NULL REFERENCES daily_domains (id) ON DELETE RESTRICT,
        spoken_at                    TEXT NOT NULL,
        unresolved                   INTEGER NOT NULL DEFAULT 0 CHECK (unresolved IN (0, 1)),
        topic_id                     TEXT REFERENCES daily_topics (id) ON DELETE RESTRICT,
        absorbed_in_revision         TEXT,
        triage_status                TEXT NOT NULL DEFAULT 'pending'
                                     CHECK (triage_status IN ('pending', 'assigned', 'standalone')),
        nightly_reviewed_revision_id TEXT,
        nightly_reviewed_at          TEXT,
        created_at                   TEXT NOT NULL,
        updated_at                   TEXT NOT NULL,
        UNIQUE (id, persona_id)
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS uq_daily_atomic_memories_batch_ordinal
        ON daily_atomic_memories (batch_id, item_ordinal)
        WHERE batch_id IS NOT NULL AND item_ordinal IS NOT NULL""",
    """CREATE INDEX IF NOT EXISTS idx_daily_atomic_memories_persona_status
        ON daily_atomic_memories (persona_id, status, spoken_at DESC, id DESC)""",
    """CREATE INDEX IF NOT EXISTS idx_daily_atomic_memories_triage
        ON daily_atomic_memories (persona_id, domain_id, triage_status, spoken_at ASC, id ASC)""",
    """CREATE INDEX IF NOT EXISTS idx_daily_atomic_memories_batch
        ON daily_atomic_memories (batch_id, item_ordinal)
        WHERE batch_id IS NOT NULL""",
    """CREATE TABLE IF NOT EXISTS daily_atomic_memory_revisions (
        id                    TEXT PRIMARY KEY,
        atomic_memory_id      TEXT NOT NULL,
        persona_id            TEXT NOT NULL,
        revision_no           INTEGER NOT NULL CHECK (revision_no >= 1),
        state                 TEXT NOT NULL CHECK (state IN ('current', 'superseded')),
        content               TEXT NOT NULL CHECK (length(trim(content)) > 0),
        content_sha256        TEXT NOT NULL CHECK (length(content_sha256) = 64),
        event_date            TEXT,
        event_date_precision  TEXT NOT NULL DEFAULT 'unknown'
                              CHECK (event_date_precision IN ('day', 'month', 'year', 'range', 'unknown')),
        event_date_end        TEXT,
        epistemic_status      TEXT NOT NULL DEFAULT 'reported'
                              CHECK (epistemic_status IN ('confirmed', 'reported', 'suggestion', 'speculation')),
        cues_json             TEXT NOT NULL DEFAULT '[]'
                              CHECK (json_valid(cues_json) AND json_type(cues_json) = 'array'),
        entities_json         TEXT NOT NULL DEFAULT '[]'
                              CHECK (json_valid(entities_json) AND json_type(entities_json) = 'array'),
        importance            REAL NOT NULL DEFAULT 0.5
                              CHECK (importance >= 0.0 AND importance <= 1.0),
        edit_origin           TEXT NOT NULL DEFAULT 'distill'
                              CHECK (edit_origin IN ('distill', 'human')),
        created_at            TEXT NOT NULL,
        UNIQUE (atomic_memory_id, revision_no),
        UNIQUE (atomic_memory_id, id),
        FOREIGN KEY (atomic_memory_id, persona_id)
            REFERENCES daily_atomic_memories (id, persona_id) ON DELETE RESTRICT
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS uq_daily_atomic_memory_current_revision
        ON daily_atomic_memory_revisions (atomic_memory_id) WHERE state = 'current'""",
    """CREATE INDEX IF NOT EXISTS idx_daily_atomic_memory_revisions_lookup
        ON daily_atomic_memory_revisions (atomic_memory_id, revision_no DESC)""",
    """CREATE TABLE IF NOT EXISTS daily_atomic_memory_sources (
        id                          INTEGER PRIMARY KEY AUTOINCREMENT,
        atomic_memory_id            TEXT NOT NULL,
        revision_id                 TEXT NOT NULL,
        persona_id                  TEXT NOT NULL,
        ordinal                     INTEGER NOT NULL CHECK (ordinal >= 0),
        source_user_message_id      TEXT REFERENCES daily_source_messages (id) ON DELETE RESTRICT,
        source_assistant_message_id TEXT REFERENCES daily_messages (id) ON DELETE RESTRICT,
        source_content_sha256       TEXT NOT NULL CHECK (length(source_content_sha256) = 64),
        created_at                  TEXT NOT NULL,
        CHECK ((source_user_message_id IS NOT NULL) + (source_assistant_message_id IS NOT NULL) = 1),
        UNIQUE (revision_id, ordinal),
        FOREIGN KEY (atomic_memory_id, revision_id)
            REFERENCES daily_atomic_memory_revisions (atomic_memory_id, id) ON DELETE RESTRICT,
        FOREIGN KEY (atomic_memory_id, persona_id)
            REFERENCES daily_atomic_memories (id, persona_id) ON DELETE RESTRICT
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS idx_daily_atomic_source_user_unique
        ON daily_atomic_memory_sources (revision_id, source_user_message_id)
        WHERE source_user_message_id IS NOT NULL""",
    """CREATE UNIQUE INDEX IF NOT EXISTS idx_daily_atomic_source_assistant_unique
        ON daily_atomic_memory_sources (revision_id, source_assistant_message_id)
        WHERE source_assistant_message_id IS NOT NULL""",
    """CREATE INDEX IF NOT EXISTS idx_daily_atomic_sources_user
        ON daily_atomic_memory_sources (source_user_message_id)
        WHERE source_user_message_id IS NOT NULL""",
    """CREATE INDEX IF NOT EXISTS idx_daily_atomic_sources_assistant
        ON daily_atomic_memory_sources (source_assistant_message_id)
        WHERE source_assistant_message_id IS NOT NULL""",
    """CREATE TABLE IF NOT EXISTS daily_atomic_memory_assets (
        id                 INTEGER PRIMARY KEY AUTOINCREMENT,
        atomic_memory_id   TEXT NOT NULL,
        revision_id        TEXT NOT NULL,
        persona_id         TEXT NOT NULL,
        asset_id           TEXT NOT NULL REFERENCES daily_assets (id) ON DELETE RESTRICT,
        asset_sha256       TEXT NOT NULL CHECK (length(asset_sha256) = 64),
        extraction_version TEXT NOT NULL DEFAULT '',
        created_at         TEXT NOT NULL,
        UNIQUE (revision_id, asset_id),
        FOREIGN KEY (atomic_memory_id, revision_id)
            REFERENCES daily_atomic_memory_revisions (atomic_memory_id, id) ON DELETE RESTRICT,
        FOREIGN KEY (atomic_memory_id, persona_id)
            REFERENCES daily_atomic_memories (id, persona_id) ON DELETE RESTRICT
    )""",
    """CREATE TABLE IF NOT EXISTS daily_atomic_memory_emotion_cards (
        persona_id       TEXT NOT NULL,
        atomic_memory_id TEXT NOT NULL,
        card_id          TEXT NOT NULL,
        created_at       TEXT NOT NULL,
        link_source      TEXT NOT NULL DEFAULT 'live_dialogue'
                         CHECK (link_source IN ('live_dialogue', 'daily_archive')),
        PRIMARY KEY (atomic_memory_id, card_id),
        FOREIGN KEY (atomic_memory_id, persona_id)
            REFERENCES daily_atomic_memories (id, persona_id) ON DELETE RESTRICT,
        FOREIGN KEY (card_id, persona_id)
            REFERENCES daily_emotion_cards (id, persona_id) ON DELETE RESTRICT
    )""",
    """CREATE INDEX IF NOT EXISTS idx_daily_atomic_emotion_cards_latest
        ON daily_atomic_memory_emotion_cards (atomic_memory_id, created_at DESC, card_id DESC)""",
    """CREATE INDEX IF NOT EXISTS idx_daily_emotion_cards_atomic
        ON daily_atomic_memory_emotion_cards (card_id, atomic_memory_id)""",
    """CREATE TRIGGER IF NOT EXISTS trg_daily_atomic_emotion_link_immutable_update
    BEFORE UPDATE ON daily_atomic_memory_emotion_cards
    BEGIN
        SELECT RAISE(ABORT, 'daily atomic memory emotion links are immutable');
    END""",
    """CREATE TRIGGER IF NOT EXISTS trg_daily_atomic_emotion_link_immutable_delete
    BEFORE DELETE ON daily_atomic_memory_emotion_cards
    BEGIN
        SELECT RAISE(ABORT, 'daily atomic memory emotion links are immutable');
    END""",
)

RECALL_JOBS_V126_DDL = """CREATE TABLE daily_recall_index_jobs__v126 (
    id                 TEXT PRIMARY KEY,
    persona_id         TEXT NOT NULL,
    source_kind        TEXT NOT NULL CHECK (source_kind IN ('batch', 'topic_digest', 'atomic_memory')),
    entity_id          TEXT NOT NULL,
    target_revision_id TEXT NOT NULL,
    body_sha256        TEXT NOT NULL CHECK (length(body_sha256) = 64),
    parser_version     TEXT NOT NULL,
    embedding_model    TEXT NOT NULL DEFAULT '',
    generation         INTEGER NOT NULL CHECK (generation >= 1),
    status             TEXT NOT NULL DEFAULT 'pending'
                       CHECK (status IN ('pending', 'running', 'retry',
                                         'succeeded', 'superseded', 'failed')),
    attempts           INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_retry_at      TEXT,
    lease_token        TEXT,
    lease_until        TEXT,
    last_error         TEXT NOT NULL DEFAULT '',
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    started_at         TEXT,
    finished_at        TEXT,
    UNIQUE (source_kind, entity_id, target_revision_id, body_sha256,
            parser_version, embedding_model)
)"""

RECALL_PASSAGES_V126_DDL = """CREATE TABLE daily_recall_passages__v126 (
    id               TEXT PRIMARY KEY,
    persona_id       TEXT NOT NULL,
    source_kind      TEXT NOT NULL CHECK (source_kind IN ('batch', 'topic_digest', 'atomic_memory')),
    memory_id        TEXT,
    topic_id         TEXT,
    digest_id        TEXT,
    atomic_memory_id TEXT,
    entity_id        TEXT NOT NULL,
    revision_id      TEXT NOT NULL,
    paragraph_no     INTEGER NOT NULL CHECK (paragraph_no >= 1),
    char_start       INTEGER NOT NULL CHECK (char_start >= 0),
    char_end         INTEGER NOT NULL CHECK (char_end >= char_start),
    parser_version   TEXT NOT NULL,
    generation       INTEGER NOT NULL CHECK (generation >= 1),
    body_sha256      TEXT NOT NULL CHECK (length(body_sha256) = 64),
    passage_sha256   TEXT NOT NULL CHECK (length(passage_sha256) = 64),
    content          TEXT NOT NULL,
    state            TEXT NOT NULL DEFAULT 'active'
                     CHECK (state IN ('active', 'superseded')),
    created_at       TEXT NOT NULL,
    UNIQUE (revision_id, parser_version, generation, paragraph_no),
    CHECK ((source_kind = 'batch' AND memory_id IS NOT NULL
            AND topic_id IS NULL AND digest_id IS NULL AND atomic_memory_id IS NULL)
        OR (source_kind = 'topic_digest' AND topic_id IS NOT NULL
            AND digest_id IS NOT NULL AND memory_id IS NULL AND atomic_memory_id IS NULL)
        OR (source_kind = 'atomic_memory' AND atomic_memory_id IS NOT NULL
            AND memory_id IS NULL AND topic_id IS NULL AND digest_id IS NULL))
)"""

RECALL_STATE_V126_DDL = """CREATE TABLE daily_recall_state__v126 (
    persona_id       TEXT NOT NULL,
    source_kind      TEXT NOT NULL CHECK (source_kind IN ('batch', 'topic_digest', 'atomic_memory')),
    entity_id        TEXT NOT NULL,
    revision_id      TEXT NOT NULL,
    reserved_turn_id TEXT,
    reserved_until   TEXT,
    last_recalled_at TEXT,
    recall_count     INTEGER NOT NULL DEFAULT 0 CHECK (recall_count >= 0),
    updated_at       TEXT NOT NULL,
    PRIMARY KEY (persona_id, source_kind, entity_id),
    CHECK (reserved_until IS NULL OR reserved_turn_id IS NOT NULL)
)"""


def _rebuild_recall_tables(conn: sqlite3.Connection) -> None:
    conn.execute(RECALL_JOBS_V126_DDL)
    conn.execute(
        "INSERT INTO daily_recall_index_jobs__v126 "
        "(id,persona_id,source_kind,entity_id,target_revision_id,body_sha256,"
        "parser_version,embedding_model,generation,status,attempts,next_retry_at,"
        "lease_token,lease_until,last_error,created_at,updated_at,started_at,finished_at) "
        "SELECT id,persona_id,source_kind,entity_id,target_revision_id,body_sha256,"
        "parser_version,embedding_model,generation,status,attempts,next_retry_at,"
        "lease_token,lease_until,last_error,created_at,updated_at,started_at,finished_at "
        "FROM daily_recall_index_jobs"
    )
    conn.execute("DROP TABLE daily_recall_index_jobs")
    conn.execute("ALTER TABLE daily_recall_index_jobs__v126 RENAME TO daily_recall_index_jobs")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_daily_recall_index_jobs_claim "
        "ON daily_recall_index_jobs (status, next_retry_at, created_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_daily_recall_index_jobs_entity "
        "ON daily_recall_index_jobs (persona_id, source_kind, entity_id)"
    )

    conn.execute(RECALL_PASSAGES_V126_DDL)
    conn.execute(
        "INSERT INTO daily_recall_passages__v126 "
        "(id,persona_id,source_kind,memory_id,topic_id,digest_id,atomic_memory_id,"
        "entity_id,revision_id,paragraph_no,char_start,char_end,parser_version,"
        "generation,body_sha256,passage_sha256,content,state,created_at) "
        "SELECT id,persona_id,source_kind,memory_id,topic_id,digest_id,NULL,"
        "entity_id,revision_id,paragraph_no,char_start,char_end,parser_version,"
        "generation,body_sha256,passage_sha256,content,state,created_at "
        "FROM daily_recall_passages"
    )
    conn.execute("DROP TABLE daily_recall_passages")
    conn.execute("ALTER TABLE daily_recall_passages__v126 RENAME TO daily_recall_passages")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_daily_recall_passages_entity "
        "ON daily_recall_passages (persona_id, source_kind, entity_id, state)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_daily_recall_passages_passage_sha "
        "ON daily_recall_passages (passage_sha256)"
    )

    conn.execute(RECALL_STATE_V126_DDL)
    conn.execute(
        "INSERT INTO daily_recall_state__v126 "
        "(persona_id,source_kind,entity_id,revision_id,reserved_turn_id,"
        "reserved_until,last_recalled_at,recall_count,updated_at) "
        "SELECT persona_id,source_kind,entity_id,revision_id,reserved_turn_id,"
        "reserved_until,last_recalled_at,recall_count,updated_at "
        "FROM daily_recall_state"
    )
    conn.execute("DROP TABLE daily_recall_state")
    conn.execute("ALTER TABLE daily_recall_state__v126 RENAME TO daily_recall_state")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_daily_recall_state_reservation "
        "ON daily_recall_state (persona_id, reserved_until) "
        "WHERE reserved_turn_id IS NOT NULL"
    )


def _verify_v126(conn: sqlite3.Connection) -> None:
    dist_cols = {r[1] for r in conn.execute("PRAGMA table_info(daily_distillations)")}
    for col, _ in DISTILLATION_ADD_COLS:
        if col not in dist_cols:
            raise RuntimeError(f"v126结构不完整：daily_distillations 缺少 {col}")
    dom_cols = {r[1] for r in conn.execute("PRAGMA table_info(daily_domains)")}
    if "system_key" not in dom_cols:
        raise RuntimeError("v126结构不完整：daily_domains 缺少 system_key")
    topic_cols = {r[1] for r in conn.execute("PRAGMA table_info(daily_topics)")}
    if "domain_id" not in topic_cols:
        raise RuntimeError("v126结构不完整：daily_topics 缺少 domain_id")
    passage_cols = {r[1] for r in conn.execute("PRAGMA table_info(daily_recall_passages)")}
    if "atomic_memory_id" not in passage_cols:
        raise RuntimeError("v126结构不完整：daily_recall_passages 缺少 atomic_memory_id")
    for tbl in (
        "daily_atomic_memories",
        "daily_atomic_memory_revisions",
        "daily_atomic_memory_sources",
        "daily_atomic_memory_assets",
        "daily_atomic_memory_emotion_cards",
    ):
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tbl,)
        ).fetchone() is None:
            raise RuntimeError(f"v126结构不完整：缺少表 {tbl}")
    for tbl in ("daily_recall_index_jobs", "daily_recall_passages", "daily_recall_state"):
        ddl = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (tbl,)
        ).fetchone()
        if ddl is None or "'atomic_memory'" not in str(ddl[0]):
            raise RuntimeError(f"v126结构不完整：{tbl} 未扩展 atomic_memory")
    if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        raise RuntimeError("完整性检查失败")
    if conn.execute("PRAGMA foreign_key_check").fetchall():
        raise RuntimeError("外键检查失败")


def upgrade(db_path: Path) -> None:
    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=rw", uri=True, isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if row is None or row[0] not in {SOURCE_VERSION, TARGET_VERSION}:
            raise RuntimeError("仅支持v125→v126，不允许跳版")
        for table, condition in (
            ("jobs", "status IN ('leased','running')"),
            ("daily_turns", "status='pending'"),
            ("daily_turn_attempts", "status='running'"),
            ("daily_distillations", "status='running'"),
            ("daily_material_pool", "state='judging'"),
            ("daily_topic_synthesis_runs", "status IN ('running','synthesizing')"),
            ("daily_recall_index_jobs", "status='running'"),
            ("daily_reflection_reviews", "status='running'"),
            ("daily_cognition_review_runs", "status='running'"),
        ):
            if conn.execute(f"SELECT 1 FROM {table} WHERE {condition} LIMIT 1").fetchone():
                raise RuntimeError("存在活动处理，请结清并停服务后迁移：" + table)

        if row[0] == SOURCE_VERSION:
            existing_dist = {r[1] for r in conn.execute("PRAGMA table_info(daily_distillations)")}
            for col, spec in DISTILLATION_ADD_COLS:
                if col not in existing_dist:
                    conn.execute(f"ALTER TABLE daily_distillations ADD COLUMN {col} {spec}")

            existing_dom = {r[1] for r in conn.execute("PRAGMA table_info(daily_domains)")}
            if "system_key" not in existing_dom:
                conn.execute("ALTER TABLE daily_domains ADD COLUMN system_key TEXT")
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_daily_domains_system_key "
                "ON daily_domains (persona_id, system_key) WHERE system_key IS NOT NULL"
            )

            existing_topics = {r[1] for r in conn.execute("PRAGMA table_info(daily_topics)")}
            if "domain_id" not in existing_topics:
                conn.execute(
                    "ALTER TABLE daily_topics ADD COLUMN domain_id TEXT "
                    "REFERENCES daily_domains (id) ON DELETE RESTRICT"
                )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_daily_topics_persona_domain "
                "ON daily_topics (persona_id, domain_id, status)"
            )

            for stmt in ATOMIC_TABLES_SQL:
                conn.execute(stmt)

            _rebuild_recall_tables(conn)

            conn.execute(
                "UPDATE meta SET value=?, updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') "
                "WHERE key='schema_version'",
                (TARGET_VERSION,),
            )

        _verify_v126(conn)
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
