#!/usr/bin/env python3
"""Explicit v119 -> v120 migration. Stop API/Worker and back up with SQLite backup first.

Active leases are rejected: settle/reclaim them using v119 before upgrading.
No running process can safely inherit a lease without a fencing token.
"""
from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

SOURCE_VERSION = "119"
TARGET_VERSION = "120"


def upgrade(db_path: Path) -> None:
    # mode=rw refuses a typo instead of creating an empty database.
    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=rw", uri=True, isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE")
        version = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if version is None or version[0] not in {SOURCE_VERSION, TARGET_VERSION}:
            raise RuntimeError("仅支持 v119 -> v120；未修改数据库")
        if version[0] == TARGET_VERSION:
            if "lease_token" not in {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}:
                raise RuntimeError("v120 结构不完整：缺少 lease_token")
        else:
            if conn.execute("SELECT 1 FROM jobs WHERE status IN ('leased','running') LIMIT 1").fetchone():
                raise RuntimeError("存在活动租约；请先停止写入并在旧版本回收/核实，不可直接升级")
            conn.execute("ALTER TABLE jobs ADD COLUMN lease_token TEXT")
            for field in ("created_at", "updated_at", "heartbeat_at", "lease_until"):
                conn.execute(f"UPDATE jobs SET {field}=strftime('%Y-%m-%dT%H:%M:%SZ',{field}) WHERE {field} IS NOT NULL")
            conn.execute("UPDATE meta SET value=?,updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE key='schema_version'", (TARGET_VERSION,))
        conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status,created_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_lease_until ON jobs(lease_until)")
        if conn.execute("PRAGMA foreign_key_check").fetchone():
            raise RuntimeError("外键校验失败，整体回滚")
        if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("完整性校验失败，整体回滚")
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("db_path", type=Path)
    upgrade(parser.parse_args().db_path)
