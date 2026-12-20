#!/usr/bin/env python3
"""Explicit v138 -> v139: activity read receipts and nightly publication provenance.

Stop writers and back up the database before use. Historical created_topic stays
NULL: a plan to create a topic is not proof that this publication created it.
"""
import argparse
from pathlib import Path
import sqlite3

SOURCE_VERSION = '138'
TARGET_VERSION = '139'


def upgrade(db_path):
    conn = sqlite3.connect(Path(db_path).resolve().as_uri() + '?mode=rw', uri=True, isolation_level=None)
    try:
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('BEGIN IMMEDIATE')
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if not row or row[0] not in {SOURCE_VERSION, TARGET_VERSION}:
            raise RuntimeError('仅支持 v138 -> v139，不允许跳版')
        if row[0] == SOURCE_VERSION:
            conn.execute('CREATE TABLE starcore_activity_reads (activity_key TEXT PRIMARY KEY, read_at TEXT NOT NULL)')
            conn.execute('ALTER TABLE daily_nightly_plan_items ADD COLUMN created_topic INTEGER '
                         'CHECK (created_topic IS NULL OR created_topic IN (0, 1))')
            conn.execute("UPDATE meta SET value='139',updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE key='schema_version'")
        columns = {r[1] for r in conn.execute('PRAGMA table_info(daily_nightly_plan_items)')}
        if 'created_topic' not in columns or not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='starcore_activity_reads'").fetchone():
            raise RuntimeError('v139 结构校验失败')
        if conn.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or conn.execute('PRAGMA foreign_key_check').fetchall():
            raise RuntimeError('v139 完整性校验失败')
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
