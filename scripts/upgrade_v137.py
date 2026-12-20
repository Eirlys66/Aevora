#!/usr/bin/env python3
"""Explicit v136 -> v137: imported memory evidence, permanent nightly lock, revision actor.

Stop API/Worker, back up SQLite and memory files before migrating. Restore that
backup with v136 code to roll back; never discard imported evidence to downgrade.
"""
import argparse
from pathlib import Path
import sqlite3

SOURCE_VERSION = '136'
TARGET_VERSION = '137'
UPGRADE_SQL = """
CREATE TABLE IF NOT EXISTS daily_imported_topic_receipts (
    persona_id TEXT NOT NULL REFERENCES daily_personas(id) ON DELETE RESTRICT,
    idempotency_key TEXT NOT NULL,
    request_digest TEXT NOT NULL CHECK(length(request_digest)=64),
    topic_id TEXT NOT NULL UNIQUE REFERENCES daily_topics(id) ON DELETE RESTRICT,
    revision_id TEXT NOT NULL REFERENCES daily_topic_digest_revisions(id) ON DELETE RESTRICT,
    imported_at TEXT NOT NULL,
    PRIMARY KEY(persona_id,idempotency_key)
);
CREATE TABLE IF NOT EXISTS daily_topic_digest_file_sources (
    id TEXT PRIMARY KEY,
    digest_revision_id TEXT NOT NULL REFERENCES daily_topic_digest_revisions(id) ON DELETE RESTRICT,
    persona_id TEXT NOT NULL REFERENCES daily_personas(id) ON DELETE RESTRICT,
    file_path TEXT NOT NULL,
    sha256 TEXT NOT NULL CHECK(length(sha256)=64),
    snapshot_path TEXT NOT NULL,
    offset_chars INTEGER NOT NULL CHECK(offset_chars>=0),
    excerpt TEXT NOT NULL CHECK(length(excerpt) BETWEEN 1 AND 2000),
    source_time TEXT NOT NULL CHECK(length(source_time) BETWEEN 1 AND 80),
    source_label TEXT NOT NULL CHECK(length(source_label) BETWEEN 1 AND 100),
    carried_from_revision_id TEXT REFERENCES daily_topic_digest_revisions(id) ON DELETE RESTRICT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_daily_digest_file_sources_revision
    ON daily_topic_digest_file_sources(persona_id,digest_revision_id,id);
CREATE TRIGGER IF NOT EXISTS daily_imported_topic_keep_lock
BEFORE UPDATE OF nightly_locked ON daily_topics
WHEN OLD.nightly_locked=1 AND NEW.nightly_locked<>1
BEGIN
    SELECT RAISE(ABORT,'imported topic nightly lock is permanent');
END;
"""
ACTIVE_GUARDS = (
    ("jobs", "status IN ('leased','running')"),
    ("daily_turns", "status='pending'"),
    ("daily_turn_attempts", "status='running'"),
    ("daily_distillations", "status='running'"),
    ("daily_reflection_reviews", "status='running'"),
    ("daily_cognition_review_runs", "status IN ('running','synthesizing')"),
    ("daily_nightly_runs", "status IN ('planning','executing')"),
    ("daily_recall_index_jobs", "status IN ('leased','running')"),
    ("daily_chat_streams", "state NOT IN ('completed','failed','interrupted')"),
    ("daily_tool_executions", "status='running'"),
)

ACTOR_TABLES = ('daily_emotion_card_revisions', 'daily_self_awareness_revisions',
                'daily_core_memory_revisions', 'daily_topic_digest_revisions')
ACTOR_COLUMN = "edit_actor TEXT CHECK(edit_actor IS NULL OR edit_actor IN ('owner','assistant','nightly'))"


def _statements(sql):
    pending = ''
    for line in sql.splitlines(keepends=True):
        pending += line
        if sqlite3.complete_statement(pending):
            yield pending
            pending = ''
    if pending.strip():
        raise RuntimeError('迁移 SQL 不完整')


def _validate(conn):
    for table in ACTOR_TABLES:
        if 'edit_actor' not in {r[1] for r in conn.execute(f'PRAGMA table_info({table})')}:
            raise RuntimeError('v137 修订操作者列缺失：' + table)
        declaration = conn.execute('SELECT sql FROM sqlite_schema WHERE name=?', (table,)).fetchone()[0]
        if ACTOR_COLUMN not in ' '.join(declaration.split()):
            raise RuntimeError('v137 修订操作者约束缺失：' + table)
    if 'nightly_locked' not in {r[1] for r in conn.execute('PRAGMA table_info(daily_topics)')}:
        raise RuntimeError('v137 夜间锁定列缺失')
    topic_sql = conn.execute("SELECT sql FROM sqlite_schema WHERE name='daily_topics'").fetchone()[0]
    if 'nightly_locked INTEGER NOT NULL DEFAULT 0 CHECK(nightly_locked IN (0,1))' not in ' '.join(topic_sql.split()):
        raise RuntimeError('v137 夜间锁定约束缺失')
    # Compare required declared objects, including their CHECKs and indexes.
    ref = sqlite3.connect(':memory:')
    try:
        ref.execute('CREATE TABLE daily_topics(id TEXT,nightly_locked INTEGER)')
        ref.executescript(UPGRADE_SQL)
        for name, sql in ref.execute("SELECT name,sql FROM sqlite_schema WHERE sql IS NOT NULL AND name!='daily_topics'"):
            actual = conn.execute('SELECT sql FROM sqlite_schema WHERE name=?', (name,)).fetchone()
            if not actual or ' '.join(actual[0].split()).replace('IF NOT EXISTS ', '') != ' '.join(sql.split()).replace('IF NOT EXISTS ', ''):
                raise RuntimeError('v137 结构不匹配：' + name)
    finally:
        ref.close()
    if conn.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or conn.execute('PRAGMA foreign_key_check').fetchall():
        raise RuntimeError('v137 完整性校验失败')


def upgrade(db_path):
    conn = sqlite3.connect(Path(db_path).resolve().as_uri() + '?mode=rw', uri=True, isolation_level=None)
    try:
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('BEGIN IMMEDIATE')
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if not row or row[0] not in {SOURCE_VERSION, TARGET_VERSION}:
            raise RuntimeError('仅支持 v136 -> v137，不允许跳版')
        if row[0] == SOURCE_VERSION:
            for table, condition in ACTIVE_GUARDS:
                if conn.execute(f'SELECT 1 FROM {table} WHERE {condition} LIMIT 1').fetchone():
                    raise RuntimeError('存在活动处理，请结清并停服务后迁移：' + table)
            conn.execute('ALTER TABLE daily_topics ADD COLUMN nightly_locked INTEGER NOT NULL DEFAULT 0 CHECK(nightly_locked IN (0,1))')
            for table in ACTOR_TABLES:
                conn.execute(f'ALTER TABLE {table} ADD COLUMN {ACTOR_COLUMN}')
            for statement in _statements(UPGRADE_SQL):
                conn.execute(statement)
            # Backfill only recorded roles / owner revision events. Other legacy
            # actors remain NULL (unrecorded), never guessed from origin.
            conn.execute("UPDATE daily_topic_digest_revisions SET edit_actor=CASE model_role WHEN 'owner' THEN 'owner' WHEN 'nightly_processing' THEN 'nightly' END")
            conn.execute("UPDATE daily_emotion_card_revisions SET edit_actor='owner' WHERE EXISTS (SELECT 1 FROM daily_memory_events e WHERE e.persona_id=daily_emotion_card_revisions.persona_id AND e.card_revision_id=daily_emotion_card_revisions.id AND json_extract(e.payload,'$.edit_actor')='owner')")
            conn.execute("UPDATE daily_self_awareness_revisions SET edit_actor='owner' WHERE EXISTS (SELECT 1 FROM daily_self_awareness_events e WHERE e.persona_id=daily_self_awareness_revisions.persona_id AND e.revision_id=daily_self_awareness_revisions.id AND json_extract(e.payload,'$.edit_actor')='owner')")
            conn.execute("UPDATE daily_core_memory_revisions SET edit_actor='owner' WHERE EXISTS (SELECT 1 FROM daily_core_memory_events e WHERE e.persona_id=daily_core_memory_revisions.persona_id AND json_extract(e.payload,'$.revision_id')=daily_core_memory_revisions.id AND json_extract(e.payload,'$.edit_actor')='owner')")
        _validate(conn)
        if row[0] == SOURCE_VERSION:
            conn.execute("UPDATE meta SET value='137',updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE key='schema_version'")
        conn.execute('COMMIT')
    except BaseException:
        if conn.in_transaction:
            conn.execute('ROLLBACK')
        raise
    finally:
        conn.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('db_path', type=Path)
    upgrade(parser.parse_args().db_path)
