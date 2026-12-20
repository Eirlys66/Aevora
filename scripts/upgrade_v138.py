#!/usr/bin/env python3
"""Explicit v137 -> v138: split autonomous wake quota into per-source counters.

Stop API/Worker, back up SQLite and memory files before migrating. Restore that
backup with v137 code to roll back; the legacy daily_wake_count column is kept
untouched so v137 code keeps working against a restored backup, and the split
counters are backfilled from it exactly once via last_wake_source.
"""
import argparse
from pathlib import Path
import sqlite3

SOURCE_VERSION = '137'
TARGET_VERSION = '138'


def _validate(conn):
    if conn.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or conn.execute('PRAGMA foreign_key_check').fetchall():
        raise RuntimeError('v138 完整性校验失败')


def upgrade(db_path):
    conn = sqlite3.connect(Path(db_path).resolve().as_uri() + '?mode=rw', uri=True, isolation_level=None)
    try:
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('BEGIN IMMEDIATE')
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if not row or row[0] not in {SOURCE_VERSION, TARGET_VERSION}:
            raise RuntimeError('仅支持 v137 -> v138，不允许跳版')
        if row[0] == SOURCE_VERSION:
            cols = {r[1] for r in conn.execute('PRAGMA table_info(daily_autonomous_state)')}
            if 'daily_scheduled_count' not in cols:
                conn.execute('ALTER TABLE daily_autonomous_state ADD COLUMN daily_scheduled_count INTEGER NOT NULL DEFAULT 0')
            if 'daily_natural_count' not in cols:
                conn.execute('ALTER TABLE daily_autonomous_state ADD COLUMN daily_natural_count INTEGER NOT NULL DEFAULT 0')
            conn.execute(
                "UPDATE daily_autonomous_state SET "
                "daily_scheduled_count=CASE WHEN last_wake_source='scheduled' THEN COALESCE(daily_wake_count,0) ELSE 0 END, "
                "daily_natural_count=CASE WHEN last_wake_source='natural' THEN COALESCE(daily_wake_count,0) ELSE 0 END "
                "WHERE daily_wake_date IS NOT NULL"
            )
        _validate(conn)
        if row[0] == SOURCE_VERSION:
            conn.execute("UPDATE meta SET value='138',updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE key='schema_version'")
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
