#!/usr/bin/env python3
"""Explicit v133 -> v134: approval display arguments and one-shot resume identity.

Stop API/Worker and back up the database before running this script. No scopes,
digests, approvals, messages or memory rows are rewritten.
"""
import argparse
from pathlib import Path
import sqlite3

SOURCE_VERSION = '133'
TARGET_VERSION = '134'
ACTIVE_GUARDS = (
    ('jobs', "status IN ('leased','running')"),
    ('daily_turns', "status='pending'"),
    ('daily_turn_attempts', "status='running'"),
    ('daily_distillations', "status='running'"),
    ('daily_reflection_reviews', "status='running'"),
    ('daily_cognition_review_runs', "status IN ('running','synthesizing')"),
    ('daily_nightly_runs', "status IN ('planning','executing')"),
    ('daily_recall_index_jobs', "status IN ('leased','running')"),
    ('daily_chat_streams', "state NOT IN ('completed','failed','interrupted')"),
    ('daily_tool_executions', "status='running'"),
)


def upgrade(db_path: Path):
    conn = sqlite3.connect(db_path.resolve().as_uri()+'?mode=rw', uri=True, isolation_level=None)
    try:
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('BEGIN IMMEDIATE')
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if not row or row[0] not in {SOURCE_VERSION, TARGET_VERSION}:
            raise RuntimeError('仅支持 v133 -> v134，不允许跳版')
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if row[0] == SOURCE_VERSION:
            for table, condition in ACTIVE_GUARDS:
                if table in tables and conn.execute(f'SELECT 1 FROM {table} WHERE {condition} LIMIT 1').fetchone():
                    raise RuntimeError('存在活动处理，请结清并停服务后迁移：'+table)
            conn.execute('ALTER TABLE daily_tool_approvals ADD COLUMN display_json TEXT')
            conn.execute('ALTER TABLE daily_tool_approvals ADD COLUMN resumed_attempt_id TEXT '
                         'REFERENCES daily_turn_attempts(id) ON DELETE RESTRICT')
        columns = {r[1] for r in conn.execute('PRAGMA table_info(daily_tool_approvals)')}
        if not {'display_json','resumed_attempt_id'} <= columns:
            raise RuntimeError('v134 确认表结构不完整')
        if conn.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or conn.execute('PRAGMA foreign_key_check').fetchall():
            raise RuntimeError('v134 完整性校验失败')
        conn.execute("UPDATE meta SET value='134',updated_at=datetime('now') WHERE key='schema_version'")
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
