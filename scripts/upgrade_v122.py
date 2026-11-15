#!/usr/bin/env python3
"""Explicit v121 -> v122. Stop API/Worker and verify a consistent backup first."""
from pathlib import Path
import sqlite3
import argparse

SOURCE_VERSION='121'
TARGET_VERSION='122'


def upgrade(db_path:Path):
    sql = """-- chat presentation is separate from formal messages and memory input.
CREATE TABLE IF NOT EXISTS daily_chat_streams (
    attempt_id TEXT PRIMARY KEY REFERENCES daily_turn_attempts(id) ON DELETE RESTRICT,
    turn_id TEXT NOT NULL REFERENCES daily_turns(id) ON DELETE RESTRICT,
    owner_token TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('preparing','generating','tool_running','saving','stopping','completed','failed','interrupted')),
    seq INTEGER NOT NULL DEFAULT 0 CHECK(seq>=0),
    snapshot_json TEXT NOT NULL DEFAULT '[]',
    error_json TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK(cancel_requested IN (0,1)),
    retained INTEGER NOT NULL DEFAULT 1 CHECK(retained IN (0,1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_daily_chat_streams_turn ON daily_chat_streams(turn_id);
CREATE TABLE IF NOT EXISTS daily_chat_stream_events (
    attempt_id TEXT NOT NULL REFERENCES daily_chat_streams(attempt_id) ON DELETE RESTRICT,
    seq INTEGER NOT NULL CHECK(seq>0),
    type TEXT NOT NULL,
    model_request_id TEXT,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(attempt_id,seq)
);
"""
    conn=sqlite3.connect(db_path.resolve().as_uri()+'?mode=rw',uri=True,isolation_level=None)
    try:
        conn.execute('PRAGMA foreign_keys=ON');conn.execute('BEGIN IMMEDIATE')
        row=conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if not row or row[0] not in {SOURCE_VERSION,TARGET_VERSION}:raise RuntimeError('仅支持v121→v122')
        if conn.execute("SELECT 1 FROM daily_turns WHERE status='pending' LIMIT 1").fetchone() or conn.execute("SELECT 1 FROM daily_turn_attempts WHERE status='running' LIMIT 1").fetchone():raise RuntimeError('存在活动聊天，先在旧版本结清，不能直接迁移')
        if row[0]==SOURCE_VERSION:
            for statement in sql.split(';'):
                if statement.strip():conn.execute(statement)
            conn.execute("UPDATE meta SET value=?,updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE key='schema_version'",(TARGET_VERSION,))
        expected={'daily_chat_streams':{'attempt_id','turn_id','owner_token','state','seq','snapshot_json','error_json','cancel_requested','retained','created_at','updated_at'},'daily_chat_stream_events':{'attempt_id','seq','type','model_request_id','payload_json','created_at'}}
        for table,columns in expected.items():
            if {r[1] for r in conn.execute(f'PRAGMA table_info({table})')}!=columns:raise RuntimeError('v122结构不完整')
        if conn.execute('PRAGMA integrity_check').fetchone()[0]!='ok' or conn.execute('PRAGMA foreign_key_check').fetchone():raise RuntimeError('完整性或外键校验失败')
        conn.execute('COMMIT')
    finally:
        if conn.in_transaction:conn.execute('ROLLBACK')
        conn.close()


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('db_path',type=Path)
    upgrade(parser.parse_args().db_path)
