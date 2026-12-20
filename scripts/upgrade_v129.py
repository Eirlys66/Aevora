#!/usr/bin/env python3
"""Explicit v128 -> v129: private darkroom mailbox.

Adds one purely additive table plus one index:

``daily_private_letters`` — AI-written private letters to the owner, with an
optional unlock time and a first-open timestamp. The table is deliberately
**outside** every ordinary memory path (no FTS rows, no vectors, no recall
snapshot, no distillation input), so this migration writes no backfill and
touches no existing row.

Notes:

- ``conversation_id`` / ``turn_id`` are plain columns, not foreign keys: a
  letter must outlive its source conversation, and a conversation cleanup must
  never cascade into deleting letters (or be blocked by them).
- Display state (sealed/ready/opened) is derived at read time from
  ``unlock_at`` / ``opened_at``; no scheduled job rewrites it.

Stop writers and verify a consistent backup before upgrading a running instance.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sqlite3

SOURCE_VERSION = "128"
TARGET_VERSION = "129"

V129_SQL: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS daily_private_letters (
        id              TEXT PRIMARY KEY,
        persona_id      TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
        conversation_id TEXT,
        turn_id         TEXT,
        title           TEXT NOT NULL DEFAULT '',
        body            TEXT NOT NULL CHECK (length(body) > 0),
        unlock_at       TEXT,
        opened_at       TEXT,
        status          TEXT NOT NULL DEFAULT 'active'
                        CHECK (status IN ('active', 'archived', 'deleted')),
        idempotency_key TEXT NOT NULL,
        created_at      TEXT NOT NULL,
        updated_at      TEXT NOT NULL,
        UNIQUE (persona_id, idempotency_key)
    )""",
    """CREATE INDEX IF NOT EXISTS idx_daily_private_letters_persona_status
        ON daily_private_letters (persona_id, status, created_at DESC)""",
)

REQUIRED_COLUMNS = {
    "id", "persona_id", "conversation_id", "turn_id", "title", "body",
    "unlock_at", "opened_at", "status", "idempotency_key", "created_at", "updated_at",
}


def _verify_v129(conn: sqlite3.Connection) -> None:
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "daily_private_letters" not in names:
        raise RuntimeError("v129 校验失败：缺少 daily_private_letters")

    cols = {r[1] for r in conn.execute("PRAGMA table_info(daily_private_letters)")}
    missing = REQUIRED_COLUMNS - cols
    if missing:
        raise RuntimeError(f"v129 校验失败：信件表缺列 {sorted(missing)}")

    indexes = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='daily_private_letters'")}
    if "idx_daily_private_letters_persona_status" not in indexes:
        raise RuntimeError("v129 校验失败：缺少 (persona_id, status, created_at) 索引")

    # 状态白名单必须真的生效（旧库/手工改过的库可能把 CHECK 丢了）。
    try:
        conn.execute(
            "INSERT INTO daily_private_letters "
            "(id,persona_id,title,body,status,idempotency_key,created_at,updated_at) "
            "VALUES ('__v129_probe__','__none__','','x','bogus','__probe__','t','t')"
        )
    except sqlite3.IntegrityError:
        pass
    else:
        conn.execute("DELETE FROM daily_private_letters WHERE id='__v129_probe__'")
        raise RuntimeError("v129 校验失败：status 约束未生效")

    if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        raise RuntimeError("v129 校验失败：integrity_check 未通过")
    if conn.execute("PRAGMA foreign_key_check").fetchall():
        raise RuntimeError("v129 校验失败：外键检查未通过")


def upgrade(db_path: Path) -> None:
    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=rw", uri=True, isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if row is None or row[0] not in {SOURCE_VERSION, TARGET_VERSION}:
            raise RuntimeError("仅支持v128→v129，不允许跳版")

        # 有活动处理就拒绝迁移：建表在写窗口里，正在跑的整理/检索任务不应
        # 看到半成品结构。列表与 v128 一致，另加召回索引任务。
        for table, condition in (
            ("jobs", "status IN ('leased','running')"),
            ("daily_turns", "status='pending'"),
            ("daily_turn_attempts", "status='running'"),
            ("daily_distillations", "status='running'"),
            ("daily_material_pool", "state='judging'"),
            ("daily_topic_synthesis_runs", "status IN ('running','synthesizing')"),
            ("daily_reflection_reviews", "status='running'"),
            ("daily_cognition_review_runs", "status='running'"),
            ("daily_nightly_runs", "status IN ('planning','executing')"),
            ("daily_recall_index_jobs", "status IN ('leased','running')"),
        ):
            try:
                busy = conn.execute(
                    f"SELECT 1 FROM {table} WHERE {condition} LIMIT 1").fetchone()
            except sqlite3.OperationalError:
                # 老库可能没有这张表（例如从未跑过 Phase 2）；没有就不算忙。
                continue
            if busy:
                raise RuntimeError("存在活动处理，请结清并停服务后迁移：" + table)

        if row[0] == SOURCE_VERSION:
            for stmt in V129_SQL:
                conn.execute(stmt)
            conn.execute(
                "UPDATE meta SET value=?, updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') "
                "WHERE key='schema_version'",
                (TARGET_VERSION,),
            )

        # 幂等补齐：已标 129 但缺表/缺索引的库在这里收敛。
        for stmt in V129_SQL:
            conn.execute(stmt)

        _verify_v129(conn)
        conn.execute("COMMIT")
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("db_path", type=Path)
    upgrade(parser.parse_args().db_path)
