#!/usr/bin/env python3
"""Explicit v122 -> v123: global memory prompts, two content slots only.

Stop API/Worker and verify a consistent backup before invoking on a running installation.
"""
import argparse
from pathlib import Path
import sqlite3

SOURCE_VERSION = '122'
TARGET_VERSION = '123'
SQL = """-- Global memory prose. Exactly two content slots; rollback clears the previous slot.
CREATE TABLE IF NOT EXISTS daily_memory_prompts (
    key TEXT PRIMARY KEY,
    current_body TEXT NOT NULL CHECK(length(current_body) BETWEEN 1 AND 16000),
    current_revision TEXT NOT NULL,
    current_saved_at TEXT NOT NULL,
    previous_body TEXT CHECK(previous_body IS NULL OR length(previous_body) BETWEEN 1 AND 16000),
    previous_revision TEXT,
    previous_saved_at TEXT,
    last_request_id TEXT NOT NULL,
    last_request_digest TEXT NOT NULL,
    CHECK ((previous_body IS NULL AND previous_revision IS NULL AND previous_saved_at IS NULL)
        OR (previous_body IS NOT NULL AND previous_revision IS NOT NULL AND previous_saved_at IS NOT NULL))
);
"""


def upgrade(db_path: Path):
    conn = sqlite3.connect(db_path.resolve().as_uri() + '?mode=rw', uri=True, isolation_level=None)
    try:
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('BEGIN IMMEDIATE')
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if row is None or row[0] not in {SOURCE_VERSION, TARGET_VERSION}:
            raise RuntimeError('仅支持v122→v123，不允许跳版')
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
            conn.execute(SQL)
            conn.execute("UPDATE meta SET value=?,updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE key='schema_version'", (TARGET_VERSION,))
        expected = {'key','current_body','current_revision','current_saved_at','previous_body','previous_revision','previous_saved_at','last_request_id','last_request_digest'}
        if {r[1] for r in conn.execute('PRAGMA table_info(daily_memory_prompts)')} != expected:
            raise RuntimeError('v123提示词结构不完整')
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
