#!/usr/bin/env python3
"""Explicit v123 -> v124: owner notification inbox, no historical reply backfill.

Stop API/Worker and verify a consistent backup before invoking on a running installation.
"""
import argparse
from pathlib import Path
import sqlite3

SOURCE_VERSION = '123'
TARGET_VERSION = '124'
SQL = """-- Owner-only station notifications. Reading and resolving are independent.
CREATE TABLE IF NOT EXISTS starcore_notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key TEXT NOT NULL UNIQUE,
    issue_key TEXT,
    category TEXT NOT NULL CHECK(category IN ('reply','action','recovered')),
    kind TEXT NOT NULL,
    persona_id TEXT,
    conversation_id TEXT,
    message_id TEXT,
    source_kind TEXT NOT NULL,
    source_id TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    read_at TEXT,
    resolved_at TEXT,
    closed_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS starcore_one_open_issue
    ON starcore_notifications(issue_key) WHERE category='action' AND closed_at IS NULL;
CREATE INDEX IF NOT EXISTS starcore_feed ON starcore_notifications(category,updated_at DESC,id DESC);
CREATE INDEX IF NOT EXISTS starcore_reply ON starcore_notifications(conversation_id,message_id) WHERE category='reply';
"""


def upgrade(db_path: Path):
    conn = sqlite3.connect(db_path.resolve().as_uri() + '?mode=rw', uri=True, isolation_level=None)
    try:
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('BEGIN IMMEDIATE')
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if row is None or row[0] not in {SOURCE_VERSION, TARGET_VERSION}:
            raise RuntimeError('仅支持v123→v124，不允许跳版')
        active = [
            ("jobs", "status IN ('leased','running')"),
            ("daily_turns", "status='pending'"),
            ("daily_turn_attempts", "status='running'"),
            ("daily_distillations", "status='running'"),
            ("daily_material_pool", "state='judging'"),
            ("daily_topic_synthesis_runs", "status IN ('running','synthesizing')"),
            ("daily_reflection_reviews", "status='running'"),
            ("daily_cognition_review_runs", "status='running'"),
        ]
        for table, condition in active:
            if conn.execute(f'SELECT 1 FROM {table} WHERE {condition} LIMIT 1').fetchone():
                raise RuntimeError('存在活动处理，请在旧版本结清并停服务后迁移：' + table)
        if row[0] == SOURCE_VERSION:

            for statement in SQL.split(";"):
                if statement.strip():
                    conn.execute(statement)
            conn.execute("UPDATE meta SET value=?,updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE key='schema_version'", (TARGET_VERSION,))
        expected = {'id','dedupe_key','issue_key','category','kind','persona_id','conversation_id','message_id','source_kind','source_id','title','body','created_at','updated_at','read_at','resolved_at','closed_at'}
        if {r[1] for r in conn.execute('PRAGMA table_info(starcore_notifications)')} != expected:
            raise RuntimeError('v124通知结构不完整')
        indexes = {r[1] for r in conn.execute('PRAGMA index_list(starcore_notifications)')}
        if not {'starcore_one_open_issue','starcore_feed','starcore_reply'} <= indexes:
            raise RuntimeError('v124通知索引不完整')
        if conn.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or conn.execute('PRAGMA foreign_key_check').fetchone():
            raise RuntimeError('完整性或外键检查失败')
        conn.execute('COMMIT')
    finally:
        if conn.in_transaction:
            conn.execute('ROLLBACK')
        conn.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('db_path', type=Path)
    upgrade(parser.parse_args().db_path)
