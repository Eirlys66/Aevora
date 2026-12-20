#!/usr/bin/env python3
"""Explicit v141 -> v142 daily message operations. Stop writers and back up before use.

Rollback restores the consistent v141 backup and matching code. No live downgrade
or deletion of message operations is attempted. Published migrations are unchanged.
"""
import argparse
from pathlib import Path
import sqlite3

SOURCE_VERSION = '141'
TARGET_VERSION = '142'
DDL = """
CREATE TABLE IF NOT EXISTS daily_hidden_messages (
    message_id TEXT PRIMARY KEY,
    turn_id TEXT NOT NULL REFERENCES daily_turns(id),
    role TEXT NOT NULL CHECK(role IN ('user','assistant')),
    fingerprint TEXT NOT NULL,
    deleted_at TEXT NOT NULL
);
CREATE VIEW IF NOT EXISTS daily_visible_inputs AS
    SELECT s.* FROM daily_source_messages s WHERE NOT EXISTS
    (SELECT 1 FROM daily_hidden_messages h WHERE h.message_id=s.id);
CREATE VIEW IF NOT EXISTS daily_visible_replies AS
    SELECT m.* FROM daily_messages m WHERE NOT EXISTS
    (SELECT 1 FROM daily_hidden_messages h WHERE h.message_id=m.id);
CREATE VIEW IF NOT EXISTS daily_visible_assets AS
    SELECT m.* FROM daily_message_assets m WHERE NOT EXISTS
    (SELECT 1 FROM daily_hidden_messages h WHERE h.message_id=COALESCE(m.source_message_id,m.assistant_message_id));
CREATE TABLE IF NOT EXISTS daily_message_quotes (
    turn_id TEXT PRIMARY KEY REFERENCES daily_turns(id),
    target_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('user','assistant')),
    fingerprint TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS daily_message_actions (
    conversation_id TEXT NOT NULL REFERENCES daily_conversations(id),
    request_id TEXT NOT NULL,
    digest TEXT NOT NULL,
    action TEXT NOT NULL CHECK(action IN ('edit_resend','retry','regenerate')),
    attempt_id TEXT NOT NULL UNIQUE REFERENCES daily_turn_attempts(id),
    PRIMARY KEY(conversation_id,request_id)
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
                raise RuntimeError('v142 结构校验失败：' + name)
        if conn.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or conn.execute('PRAGMA foreign_key_check').fetchall():
            raise RuntimeError('v142 完整性校验失败')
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
            raise RuntimeError('仅支持 v141 -> v142，不允许跳版')
        if row[0] == SOURCE_VERSION:
            _guard(conn)
            # execute, not executescript: never commit the caller's transaction.
            for statement in ddl.split(';'):
                if statement.strip():
                    conn.execute(statement)
        _validate(conn)
        if row[0] == SOURCE_VERSION:
            conn.execute("UPDATE meta SET value='142',updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE key='schema_version'")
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
