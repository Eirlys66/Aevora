#!/usr/bin/env python3
"""把 **v105 的隔离测试库** 升到 v106：轮次账本 + 人工操作留痕，两张表。

这一版只加表，不加列、不改类型、不回填：轮次账本从**下一次关轮/开轮**开始记，
之前发生过的轮次没有行——那是我还没开始记的事，不补造。

为什么仍然单独一个脚本、不塞进 ``init_db``：``init_db`` 的承诺是"打开库不会改
结构"，见到版本不符就明确拒绝。升级必须是**显式、有人按下去**的动作。

做三件事：
1. 核验来源版本是 105（其它一律拒绝，不动手）；已是 106 直接返回；
2. 按与 ``schema.sql`` 一致的 DDL 建两张表与一个索引（``IF NOT EXISTS``）；
3. 把 ``meta.schema_version`` 改成 106。

幂等：重复执行只会打印"无需升级"。失败整笔回滚，不留半截结构。

用法（只指向隔离库，别指线上）::

    backend/.venv/bin/python scripts/upgrade_v106.py /opt/Aevora-trial/data/aevora.db

升级前请先备份库文件（含 -wal / -shm）。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

SOURCE_VERSION = "105"
TARGET_VERSION = "106"

# 与 schema.sql 的 v106 段落逐字对齐。升级脚本必须自包含：不能去解析
# schema.sql，否则"基线长什么样"会变成两处维护的同一个事实。
DDL = """
CREATE TABLE IF NOT EXISTS daily_topic_rounds (
    id            TEXT PRIMARY KEY,
    persona_id    TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    topic_id      TEXT NOT NULL REFERENCES daily_topics (id) ON DELETE RESTRICT,
    round_no      INTEGER NOT NULL CHECK (round_no >= 1),
    started_at    TEXT NOT NULL,
    expires_at    TEXT NOT NULL,
    closed_at     TEXT,
    close_reason  TEXT CHECK (close_reason IN ('published', 'released_expired',
                                              'declined', 'reopened_manually',
                                              'new_material_after_archive')),
    close_detail  TEXT NOT NULL DEFAULT '',
    member_count  INTEGER NOT NULL DEFAULT 0 CHECK (member_count >= 0),
    opened_op_id  TEXT,
    closed_op_id  TEXT,
    UNIQUE (topic_id, round_no)
);

CREATE INDEX IF NOT EXISTS idx_daily_topic_rounds_topic
    ON daily_topic_rounds (persona_id, topic_id, round_no DESC);

CREATE TABLE IF NOT EXISTS daily_topic_manual_ops (
    id              TEXT PRIMARY KEY,
    persona_id      TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    topic_id        TEXT NOT NULL REFERENCES daily_topics (id) ON DELETE RESTRICT,
    kind            TEXT NOT NULL
                    CHECK (kind IN ('reopen_round', 'accept_expired_artifact')),
    idempotency_key TEXT NOT NULL,
    state           TEXT NOT NULL DEFAULT 'claimed'
                    CHECK (state IN ('claimed', 'done', 'failed')),
    request         TEXT NOT NULL,
    result          TEXT NOT NULL DEFAULT '',
    note            TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL,
    finished_at     TEXT,
    UNIQUE (topic_id, kind, idempotency_key)
);

CREATE INDEX IF NOT EXISTS idx_daily_topic_manual_ops_topic
    ON daily_topic_manual_ops (topic_id, created_at DESC);
"""

EXPECTED_TABLES = ("daily_topic_rounds", "daily_topic_manual_ops")


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {
        str(row["name"]) for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }


def upgrade(db_path: Path) -> int:
    if not db_path.exists() or db_path.stat().st_size == 0:
        print(f"库文件不存在或为空：{db_path}", file=sys.stderr)
        print("新库请直接用 init-db（空库按基线建表），本脚本只负责 v105 → v106。",
              file=sys.stderr)
        return 2

    conn = sqlite3.connect(str(db_path), timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if row is None:
            print("这个库没有 schema_version 记录，无法确认来源；拒绝升级。", file=sys.stderr)
            return 2
        version = str(row["value"])
        if version == TARGET_VERSION:
            print(f"已经是 v{TARGET_VERSION}，无需升级。")
            return 0
        if version != SOURCE_VERSION:
            print(
                f"来源版本是 v{version}，本脚本只处理 v{SOURCE_VERSION} → v{TARGET_VERSION}；"
                "拒绝动手。",
                file=sys.stderr,
            )
            return 2

        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("BEGIN IMMEDIATE")
        try:
            # 逐条 execute，不用 executescript：后者会隐式 COMMIT，建到一半失败
            # 就留下半截结构，回滚也回不了。
            for statement in (part.strip() for part in DDL.split(";")):
                if statement:
                    conn.execute(statement)

            missing = [name for name in EXPECTED_TABLES if name not in _tables(conn)]
            if missing:
                raise RuntimeError(f"建表后仍缺：{missing}")

            conn.execute(
                "UPDATE meta SET value=?, updated_at=datetime('now') WHERE key='schema_version'",
                (TARGET_VERSION,),
            )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()

    print(f"已升级：v{SOURCE_VERSION} → v{TARGET_VERSION}")
    print(f"新增表：{', '.join(EXPECTED_TABLES)}")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(
        description="隔离库 v105 → v106 升级（轮次账本 + 人工操作留痕）"
    )
    parser.add_argument("db_path", help="隔离测试库路径（不要指向线上库）")
    args = parser.parse_args()
    raise SystemExit(upgrade(Path(args.db_path).expanduser().resolve()))


if __name__ == "__main__":
    main()
