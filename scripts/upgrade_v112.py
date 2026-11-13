#!/usr/bin/env python3
"""把 **v111 的隔离测试库** 升到 v112：月度认知整理的批次台账。

纯增量迁移，无表重建、不改任何既有列：

* ``daily_cognition_review_runs``：一批整理一条（persona + month + batch_no 唯一），
  带 ``token`` / ``lease_expires_at``（处理权），``status`` 走
  running → planned → applied → done，失败走 aborted。
* ``daily_cognition_review_items``：开批时先按 ``pending`` 落行（本批范围 =
  这张表的行集合），写计划时改 action；``target_t3_id`` 记合并/连线的对象，
  ``result_id`` 记合并产生的新 T3 或升格产生的 T4。
* ``daily_cognition_review_state``：``next_due_at`` 控制"每月 1 号"到期，
  同月多批不会重复触发。

用法（只指向隔离库，别指线上）::

    /opt/aevora/backend/.venv/bin/python scripts/upgrade_v112.py <库路径>

升级前请先备份库文件（含 -wal / -shm）。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

SOURCE_VERSION = "111"
TARGET_VERSION = "112"

# 与 schema.sql 的 v112 段落逐字对齐（迁移脚本自包含，不解析 schema.sql）。
DDLS = (
    """
CREATE TABLE daily_cognition_review_runs (
    id               TEXT PRIMARY KEY,
    persona_id       TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    month            TEXT NOT NULL CHECK (length(month) = 7),
    batch_no         INTEGER NOT NULL CHECK (batch_no > 0),
    status           TEXT NOT NULL DEFAULT 'running'
                     CHECK (status IN ('running','planned','applied','done','aborted')),
    token            TEXT NOT NULL,
    lease_expires_at TEXT NOT NULL,
    batch_chars      INTEGER NOT NULL CHECK (batch_chars > 0),
    plan_digest      TEXT,
    summary          TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(summary)),
    started_at       TEXT NOT NULL,
    finished_at      TEXT,
    created_at       TEXT NOT NULL,
    UNIQUE (persona_id, month, batch_no),
    UNIQUE (id, persona_id)
)
""",
    """
CREATE INDEX idx_daily_cognition_review_runs_persona
    ON daily_cognition_review_runs (persona_id, month DESC, batch_no DESC)
""",
    """
CREATE TABLE daily_cognition_review_items (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id        TEXT NOT NULL,
    persona_id    TEXT NOT NULL,
    t3_id         TEXT NOT NULL,
    action        TEXT NOT NULL DEFAULT 'pending'
                  CHECK (action IN ('pending','merge','link','promote','keep','sink')),
    target_t3_id  TEXT,
    result_id     TEXT,
    reason        TEXT,
    created_at    TEXT NOT NULL,
    applied_at    TEXT,
    UNIQUE (run_id, t3_id),
    FOREIGN KEY (run_id, persona_id)
        REFERENCES daily_cognition_review_runs (id, persona_id) ON DELETE RESTRICT,
    FOREIGN KEY (t3_id, persona_id)
        REFERENCES daily_self_awareness (id, persona_id) ON DELETE RESTRICT
)
""",
    """
CREATE INDEX idx_daily_cognition_review_items_run
    ON daily_cognition_review_items (run_id, action)
""",
    """
CREATE INDEX idx_daily_cognition_review_items_t3
    ON daily_cognition_review_items (t3_id, persona_id)
""",
    """
CREATE TABLE daily_cognition_review_state (
    persona_id    TEXT PRIMARY KEY REFERENCES daily_personas (id) ON DELETE RESTRICT,
    last_month    TEXT,
    next_due_at   TEXT NOT NULL,
    updated_at    TEXT NOT NULL
)
""",
    """
CREATE TRIGGER trg_daily_cognition_review_item_identity_immutable
BEFORE UPDATE OF run_id, persona_id, t3_id, created_at ON daily_cognition_review_items
BEGIN
    SELECT RAISE(ABORT, 'daily cognition review item identity is immutable');
END
""",
)

NEW_TABLES = (
    "daily_cognition_review_runs",
    "daily_cognition_review_items",
    "daily_cognition_review_state",
)


def _table_names(conn: sqlite3.Connection) -> set[str]:
    return {
        str(row[0]) for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }


def _row_counts(conn: sqlite3.Connection) -> dict[str, int]:
    tables = sorted(_table_names(conn) - {"sqlite_sequence"})
    return {
        name: int(conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0])
        for name in tables
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("db_path", type=Path, help="v111 SQLite 库文件路径")
    args = parser.parse_args()
    path: Path = args.db_path

    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()
        if row is None:
            print("库中没有 schema_version 标记；不是受支持的 Aevora 库。", file=sys.stderr)
            return 2
        version = str(row["value"])
        if version == TARGET_VERSION:
            print(f"库已是 v{TARGET_VERSION}；幂等退出，不做任何改动。")
            return 0
        if version != SOURCE_VERSION:
            print(
                f"库版本是 v{version}，本脚本只处理 v{SOURCE_VERSION} → v{TARGET_VERSION}。",
                file=sys.stderr,
            )
            return 2

        before = _row_counts(conn)
        conn.execute("PRAGMA foreign_keys=OFF")
        try:
            conn.execute("BEGIN IMMEDIATE")
            for ddl in DDLS:
                conn.execute(ddl)
            conn.execute("UPDATE meta SET value=? WHERE key='schema_version'", (TARGET_VERSION,))
            violated = conn.execute("PRAGMA foreign_key_check").fetchall()
            if violated:
                raise RuntimeError(f"外键核验失败：{len(violated)} 行违规")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.execute("PRAGMA foreign_keys=ON")

        after = _row_counts(conn)
        if set(before) - set(after):
            raise RuntimeError(f"数据保全核验失败：丢表 {set(before) - set(after)}")
        drifted = {name: (before[name], after[name]) for name in before if before[name] != after[name]}
        if drifted:
            raise RuntimeError(f"数据保全核验失败：行数变化 {drifted}")
        for name in NEW_TABLES:
            if after.get(name, -1) != 0:
                raise RuntimeError(f"新表 {name} 迁移后应为空，实际 {after.get(name)} 行")
        print(f"已升到 v{TARGET_VERSION}；表 {len(after)} 张全部保全。")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
