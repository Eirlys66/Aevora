#!/usr/bin/env python3
"""Explicit v139 -> v140 shared user profile. Stop writers and back up before use.

Rollback restores the consistent v139 backup and matching code. No live downgrade
or deletion of shared facts/jobs is attempted. Published migrations are unchanged.
"""
import argparse
from pathlib import Path
import sqlite3

SOURCE_VERSION = '139'
TARGET_VERSION = '140'
DDL = """
-- Global recent user facts, separate from persona worldbooks and memory.
CREATE TABLE IF NOT EXISTS daily_user_profile_document (
    id INTEGER PRIMARY KEY CHECK(id=1),
    payload TEXT NOT NULL DEFAULT '{"entries":{},"current_state":null}',
    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>0),
    epoch INTEGER NOT NULL DEFAULT 1 CHECK(epoch>0),
    enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0,1)),
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS daily_user_profile_jobs (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    job_key TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL CHECK(kind IN ('message','digest','initialize')),
    source_id TEXT,
    batch_id TEXT REFERENCES daily_distillations(id) ON DELETE RESTRICT,
    initialization_id TEXT,
    epoch INTEGER NOT NULL CHECK(epoch>0),
    payload TEXT NOT NULL,
    result_json TEXT,
    status TEXT NOT NULL DEFAULT 'queued' CHECK(status IN ('queued','running','waiting','done','failed','skipped')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts>=0),
    lease_token TEXT,
    lease_until TEXT,
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_user_profile_jobs_queue ON daily_user_profile_jobs(status,seq);
CREATE INDEX IF NOT EXISTS idx_user_profile_jobs_batch ON daily_user_profile_jobs(batch_id);
CREATE INDEX IF NOT EXISTS idx_user_profile_jobs_initialization ON daily_user_profile_jobs(initialization_id,seq);
"""


def _validate(conn):
    expected = sqlite3.connect(':memory:')
    try:
        expected.executescript(DDL)
        for name, kind, sql in expected.execute("SELECT name,type,sql FROM sqlite_master WHERE sql IS NOT NULL"):
            actual = conn.execute('SELECT type,sql FROM sqlite_master WHERE name=?', (name,)).fetchone()
            normalize = lambda text: ' '.join(text.replace('IF NOT EXISTS ', '').split()).casefold()
            if actual is None or actual[0] != kind or normalize(actual[1]) != normalize(sql):
                raise RuntimeError('v140 结构校验失败：' + name)
        if conn.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or conn.execute('PRAGMA foreign_key_check').fetchall():
            raise RuntimeError('v140 完整性校验失败')
    finally:
        expected.close()


def _guard(conn):
    checks = (
        ('jobs', "status IN ('leased','running')"),
        ('daily_turns', "status='pending'"),
        ('daily_turn_attempts', "status='running'"),
        ('daily_distillations', "status='running'"),
        ('daily_reflection_reviews', "status='running'"),
        ('daily_cognition_review_runs', "status IN ('running','planned','applied')"),
        ('daily_nightly_runs', "status IN ('planning','executing')"),
        ('daily_recall_index_jobs', "status IN ('leased','running')"),
        ('daily_chat_streams', "state NOT IN ('completed','failed','interrupted')"),
        ('daily_tool_executions', "status='running'"),
    )
    for table, where in checks:
        if conn.execute(f'SELECT 1 FROM {table} WHERE {where} LIMIT 1').fetchone():
            raise RuntimeError('存在活动回合或作业；请先停写并结清活动处理，再显式迁移')



def upgrade(db_path):
    ddl = DDL
    conn = sqlite3.connect(Path(db_path).resolve().as_uri() + '?mode=rw', uri=True, isolation_level=None)
    try:
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('BEGIN IMMEDIATE')
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if not row or row[0] not in {SOURCE_VERSION,TARGET_VERSION}:
            raise RuntimeError('仅支持 v139 -> v140，不允许跳版')
        if row[0] == SOURCE_VERSION:
            _guard(conn)
            # execute, not executescript: never commit the caller's transaction.
            for statement in ddl.split(';'):
                if statement.strip():
                    conn.execute(statement)
        _validate(conn)
        if row[0] == SOURCE_VERSION:
            conn.execute("UPDATE meta SET value='140',updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE key='schema_version'")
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
