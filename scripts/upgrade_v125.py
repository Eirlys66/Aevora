#!/usr/bin/env python3
"""Explicit v124 -> v125: T1 operation identity and tool-selection cache.

Stop writers and verify a consistent backup before upgrading a running instance.
Historical batches remain unchanged: no invocation grouping is guessed from time.
"""
import argparse
from pathlib import Path
import sqlite3

SOURCE_VERSION = '124'
TARGET_VERSION = '125'
TOOL_SQL = """CREATE TABLE IF NOT EXISTS daily_conversation_tool_loads (
    conversation_id TEXT NOT NULL REFERENCES daily_conversations(id) ON DELETE CASCADE,
    package_id TEXT NOT NULL REFERENCES daily_tool_packages(id) ON DELETE CASCADE,
    tool_names TEXT NOT NULL CHECK(json_valid(tool_names) AND json_type(tool_names)='array'),
    updated_at TEXT NOT NULL,
    PRIMARY KEY(conversation_id,package_id)
)"""
INDEX_SQL = ('CREATE INDEX IF NOT EXISTS idx_daily_distillations_operation '
             'ON daily_distillations (conversation_id, operation_id, last_turn_seq)')


def upgrade(db_path: Path):
    conn = sqlite3.connect(db_path.resolve().as_uri() + '?mode=rw', uri=True, isolation_level=None)
    try:
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('BEGIN IMMEDIATE')
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if row is None or row[0] not in {SOURCE_VERSION, TARGET_VERSION}:
            raise RuntimeError('仅支持v124→v125，不允许跳版')
        for table, condition in [
            ('jobs', "status IN ('leased','running')"),
            ('daily_turns', "status='pending'"),
            ('daily_turn_attempts', "status='running'"),
            ('daily_distillations', "status='running'"),
            ('daily_material_pool', "state='judging'"),
            ('daily_topic_synthesis_runs', "status IN ('running','synthesizing')"),
            ('daily_reflection_reviews', "status='running'"),
            ('daily_cognition_review_runs', "status='running'"),
        ]:
            if conn.execute(f'SELECT 1 FROM {table} WHERE {condition} LIMIT 1').fetchone():
                raise RuntimeError('存在活动处理，请结清并停服务后迁移：' + table)
        if row[0] == SOURCE_VERSION:
            conn.execute('ALTER TABLE daily_distillations ADD COLUMN operation_id TEXT')
            conn.execute(INDEX_SQL)
            conn.execute(TOOL_SQL)
            conn.execute("UPDATE meta SET value=?,updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE key='schema_version'", (TARGET_VERSION,))
        columns = {r[1]: r[2] for r in conn.execute('PRAGMA table_info(daily_distillations)')}
        expected = {'conversation_id','package_id','tool_names','updated_at'}
        if columns.get('operation_id') != 'TEXT' or {r[1] for r in conn.execute('PRAGMA table_info(daily_conversation_tool_loads)')} != expected:
            raise RuntimeError('v125结构不完整')
        if [r[2] for r in conn.execute('PRAGMA index_info(idx_daily_distillations_operation)')] != ['conversation_id', 'operation_id', 'last_turn_seq']:
            raise RuntimeError('v125索引不完整')
        keys = {(r[2], r[3], r[4]) for r in conn.execute('PRAGMA foreign_key_list(daily_conversation_tool_loads)')}
        if keys != {('daily_conversations','conversation_id','id'), ('daily_tool_packages','package_id','id')}:
            raise RuntimeError('v125外键结构不完整')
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
