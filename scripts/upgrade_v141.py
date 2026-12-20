#!/usr/bin/env python3
"""Explicit v140 -> v141 weekly topic review receipts. Stop writers and back up before use.

Rollback restores the consistent v140 backup and matching code. No live downgrade
or deletion of review receipts is attempted. Published migrations are unchanged.
"""
import argparse
from pathlib import Path
import sqlite3

SOURCE_VERSION = '140'
TARGET_VERSION = '141'
DDL = """
CREATE TABLE IF NOT EXISTS daily_topic_reviews (
    id TEXT PRIMARY KEY,
    persona_id TEXT NOT NULL REFERENCES daily_personas(id) ON DELETE RESTRICT,
    review_date TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('running','completed','partial','failed')),
    results_json TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(results_json)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(persona_id, review_date)
);
"""


def _validate(conn):
    expected = sqlite3.connect(':memory:')
    try:
        expected.executescript(DDL)
        for name, kind, sql in expected.execute("SELECT name,type,sql FROM sqlite_master WHERE sql IS NOT NULL"):
            actual = conn.execute('SELECT type,sql FROM sqlite_master WHERE name=?', (name,)).fetchone()
            normalize = lambda text: ' '.join(text.replace('IF NOT EXISTS ', '').split()).casefold()
            if actual is None or actual[0] != kind or normalize(actual[1]) != normalize(sql):
                raise RuntimeError('v141 结构校验失败：' + name)
        if conn.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or conn.execute('PRAGMA foreign_key_check').fetchall():
            raise RuntimeError('v141 完整性校验失败')
    finally:
        expected.close()


def _guard(conn):
    checks = (
        ('daily_user_profile_jobs', "status='running'"),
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
            raise RuntimeError('仅支持 v140 -> v141，不允许跳版')
        if row[0] == SOURCE_VERSION:
            _guard(conn)
            # execute, not executescript: never commit the caller's transaction.
            for statement in ddl.split(';'):
                if statement.strip():
                    conn.execute(statement)
        _validate(conn)
        if row[0] == SOURCE_VERSION:
            conn.execute("UPDATE meta SET value='141',updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE key='schema_version'")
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
