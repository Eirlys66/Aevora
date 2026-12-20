"""Explicit v130 -> v131: independent durable chat presentation, no data backfill."""
from pathlib import Path
import argparse
import sqlite3
import sys
import re

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'backend'))
from app.services.daily_chat_display import DDL

SOURCE_VERSION = '130'
TARGET_VERSION = '131'
ACTIVE_GUARDS = (
    ('jobs', "status IN ('leased','running')"),
    ('daily_turns', "status='pending'"),
    ('daily_turn_attempts', "status='running'"),
    ('daily_distillations', "status='running'"),
    ('daily_material_pool', "state='judging'"),
    ('daily_topic_synthesis_runs', "status IN ('running','synthesizing')"),
    ('daily_reflection_reviews', "status='running'"),
    ('daily_cognition_review_runs', "status='running'"),
    ('daily_nightly_runs', "status IN ('planning','executing')"),
    ('daily_recall_index_jobs', "status IN ('leased','running')"),
)


def upgrade(db_path:Path):
    conn=sqlite3.connect(db_path.resolve().as_uri()+'?mode=rw',uri=True,isolation_level=None)
    try:
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('BEGIN IMMEDIATE')
        row=conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if not row or row[0] not in {SOURCE_VERSION,TARGET_VERSION}:
            raise RuntimeError('仅支持 v130 -> v131，不允许跳版')
        for table,condition in ACTIVE_GUARDS:
            if conn.execute(f'SELECT 1 FROM {table} WHERE {condition} LIMIT 1').fetchone():
                raise RuntimeError('存在活动处理，请结清并停服务后迁移：'+table)
        if row[0]==SOURCE_VERSION:
            for stmt in DDL.split(';'):
                if stmt.strip():
                    conn.execute(stmt)
        columns={r[1] for r in conn.execute('PRAGMA table_info(daily_chat_display_segments)')}
        if not {'id','conversation_id','turn_id','attempt_id','ordinal','kind','body','status','context_item_id','message_id','answer_start','answer_end'} <= columns:
            raise RuntimeError('v131 展示表结构不完整')
        # Verify CHECK/NOT NULL/UNIQUE/FKs too, not just names of columns.
        actual=conn.execute("SELECT sql FROM sqlite_schema WHERE type='table' AND name='daily_chat_display_segments'").fetchone()[0]
        normalize=lambda sql: re.sub(r'\s+','',sql.replace('IF NOT EXISTS ', '')).lower()
        if normalize(actual)!=normalize(DDL.split(';')[0].strip()):
            raise RuntimeError('v131 展示表约束不符合目标结构')
        if [r[2] for r in conn.execute('PRAGMA index_info(idx_chat_display_conversation)')] != ['conversation_id','turn_id','attempt_id','ordinal']:
            raise RuntimeError('v131 展示索引不符合目标结构')
        if conn.execute('PRAGMA foreign_key_check').fetchall() or conn.execute('PRAGMA integrity_check').fetchone()[0]!='ok':
            raise RuntimeError('v131 完整性检查失败')
        conn.execute("UPDATE meta SET value=?,updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE key='schema_version'",(TARGET_VERSION,))
        conn.execute('COMMIT')
    finally:
        if conn.in_transaction:
            conn.execute('ROLLBACK')
        conn.close()


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('db_path',type=Path)
    upgrade(parser.parse_args().db_path)
