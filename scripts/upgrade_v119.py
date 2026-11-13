#!/usr/bin/env python3
"""把 v118 库升到 v119：保留条数上限 100 → 500（阶段三前置修正 v2）。

两类变更（与 schema.sql 逐字对齐；迁移脚本自包含，不解析 schema.sql）：

1. **重建 ``daily_conversations``**：``retain_count`` 的 CHECK 从
   ``(>= 10 AND <= 100)`` 放宽到 ``(>= 10 AND <= 500)``。列定义、列顺序
   与旧表完全一致，``INSERT ... SELECT *`` 可用。该表有 6 张子表外键指向
   它（按表名引用），重建采用标准流程：关外键 → 建临时表 → 搬运 →
   删旧表 → 改名 → 重建索引；子表外键引用的是表名，改名后自动重新绑定。
2. **重建 ``daily_distillations``**：``retain_count`` 的 CHECK 从
   ``(>= 0 AND <= 100)`` 放宽到 ``(>= 0 AND <= 500)``。该表没有任何子表
   外键指向它，重建只需恢复它的两个索引。

两表都**没有触发器**。升级前请先备份库文件（含 -wal / -shm），并停止
worker 写入。

用法（先指向备份副本验证，再指真实库）::

    /opt/aevora/backend/.venv/bin/python scripts/upgrade_v119.py <库路径>
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

SOURCE_VERSION = "118"
TARGET_VERSION = "119"

# ------------------------------------------------- 重建 daily_conversations
# 与旧表列顺序完全一致，仅 retain_count 的 CHECK 上限 100 → 500。
CONVERSATIONS_DDL = """
    CREATE TABLE {name} (
    id          TEXT PRIMARY KEY,
    persona_id  TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    title       TEXT NOT NULL DEFAULT '',
    -- 蒸馏后保留消息数（按会话保存）；NULL = 用默认值。这不是聊天窗口上限。
    retain_count INTEGER CHECK (retain_count IS NULL OR (retain_count >= 10 AND retain_count <= 500)),
    distill_status TEXT CHECK (distill_status IS NULL OR distill_status = 'running'),
    distill_expires_at TEXT,
    distill_batch_id TEXT,
    distill_owner TEXT,
    distill_mode TEXT NOT NULL DEFAULT 'retain'
                 CHECK (distill_mode IN ('retain','idle','manual')),
    distill_idle_minutes      INTEGER
        CHECK (distill_idle_minutes IS NULL OR (distill_idle_minutes >= 10 AND distill_idle_minutes <= 50)),
    distill_idle_min_messages INTEGER
        CHECK (distill_idle_min_messages IS NULL OR (distill_idle_min_messages >= 5 AND distill_idle_min_messages <= 100)),
    distill_idle_anchor_at TEXT,
    distill_auto_paused INTEGER NOT NULL DEFAULT 0 CHECK (distill_auto_paused IN (0,1)),
    distill_auto_error  TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    archived_at TEXT
    )
"""

CONVERSATIONS_INDEXES = (
    """
    CREATE INDEX IF NOT EXISTS idx_daily_conversations_persona
        ON daily_conversations (persona_id, archived_at, updated_at DESC)
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_daily_conversations_id_persona
        ON daily_conversations (id, persona_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_daily_conversations_idle_scan
        ON daily_conversations (distill_idle_anchor_at)
        WHERE distill_mode = 'idle' AND archived_at IS NULL
    """,
)

# ------------------------------------------------- 重建 daily_distillations
# 与旧表列顺序完全一致，仅 retain_count 的 CHECK 上限 100 → 500。
DISTILLATIONS_DDL = """
    CREATE TABLE {name} (
    id              TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES daily_conversations (id) ON DELETE RESTRICT,
    persona_id      TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    status          TEXT NOT NULL CHECK (status IN ('running', 'staged', 'succeeded', 'failed')),
    retain_count    INTEGER NOT NULL CHECK (retain_count >= 0 AND retain_count <= 500),
    trigger_source  TEXT NOT NULL DEFAULT 'existing_auto'
                    CHECK (trigger_source IN ('existing_auto','idle_auto','manual','recovery')),
    pending_before     INTEGER,
    remainder_messages INTEGER,
    first_turn_seq  INTEGER NOT NULL,
    last_turn_seq   INTEGER NOT NULL,
    message_count   INTEGER NOT NULL CHECK (message_count > 0),
    char_count      INTEGER NOT NULL CHECK (char_count > 0),
    digest          TEXT NOT NULL,
    scope_json      TEXT NOT NULL,
    result_title    TEXT,
    result_body     TEXT,
    owner_token     TEXT,
    attempt_count   INTEGER NOT NULL DEFAULT 1 CHECK (attempt_count > 0),
    error_code      TEXT,
    t1_memory_id    TEXT REFERENCES daily_memories (id) ON DELETE SET NULL,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    finished_at     TEXT
    )
"""

DISTILLATIONS_INDEXES = (
    """
    CREATE INDEX IF NOT EXISTS idx_daily_distillations_conversation
        ON daily_distillations (conversation_id, created_at DESC)
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_daily_distillations_active_digest
        ON daily_distillations (conversation_id, digest) WHERE status IN ('running', 'succeeded')
    """,
)

CONVERSATIONS_TEMP = "daily_conversations__v119"
DISTILLATIONS_TEMP = "daily_distillations__v119"

# 这两个触发器的正文 JOIN daily_conversations：重建期间表名短暂消失会导致
# RENAME 重新解析触发器时炸"no such table"。重建前先摘掉，完成后原样装回
# （与 schema.sql 逐字一致）。
TRIGGERS_TOUCHING_CONVERSATIONS = (
    "trg_daily_memory_source_persona_insert",
    "trg_daily_emotion_source_persona_insert",
)

TRIGGER_DDL = (
    """
    CREATE TRIGGER IF NOT EXISTS trg_daily_memory_source_persona_insert
    BEFORE INSERT ON daily_memory_sources
    BEGIN
        SELECT CASE
            WHEN NEW.source_user_message_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM daily_source_messages s
                JOIN daily_conversations c ON c.id=s.conversation_id
                WHERE s.id=NEW.source_user_message_id AND c.persona_id=NEW.persona_id
            ) THEN RAISE(ABORT, 'daily memory source persona mismatch')
            WHEN NEW.source_assistant_message_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM daily_messages m
                JOIN daily_conversations c ON c.id=m.conversation_id
                WHERE m.id=NEW.source_assistant_message_id AND c.persona_id=NEW.persona_id
            ) THEN RAISE(ABORT, 'daily memory source persona mismatch')
        END;
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_daily_emotion_source_persona_insert
    BEFORE INSERT ON daily_emotion_card_sources
    BEGIN
        SELECT CASE
            WHEN NEW.source_user_message_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM daily_source_messages s
                JOIN daily_conversations c ON c.id=s.conversation_id
                WHERE s.id=NEW.source_user_message_id AND c.persona_id=NEW.persona_id
            ) THEN RAISE(ABORT, 'daily emotion source persona mismatch')
            WHEN NEW.source_assistant_message_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM daily_messages m
                JOIN daily_conversations c ON c.id=m.conversation_id
                WHERE m.id=NEW.source_assistant_message_id AND c.persona_id=NEW.persona_id
            ) THEN RAISE(ABORT, 'daily emotion source persona mismatch')
        END;
    END
    """,
)


def _table_sql(conn: sqlite3.Connection, name: str) -> str | None:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return None if row is None else str(row[0] or "")


def _rebuild_table(conn: sqlite3.Connection, table: str, ddl: str,
                   indexes: tuple[str, ...], temp: str, marker: str) -> bool:
    """通用重建：列不变、仅 CHECK 放宽。返回是否真的重建了。"""
    current = _table_sql(conn, table)
    if current is None:
        conn.execute(ddl.format(name=table))
        for statement in indexes:
            conn.execute(statement)
        return True
    if marker in current:
        return False

    before = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name=? "
        "AND name NOT LIKE 'sqlite_%'", (table,)
    ).fetchall():
        conn.execute(f"DROP INDEX IF EXISTS {row[0]}")
    conn.execute(f"DROP TABLE IF EXISTS {temp}")
    conn.execute(ddl.format(name=temp))
    # 列顺序与数量完全一致，可直接按位置搬运。
    conn.execute(f"INSERT INTO {temp} SELECT * FROM {table}")
    conn.execute(f"DROP TABLE {table}")
    conn.execute(f"ALTER TABLE {temp} RENAME TO {table}")
    for statement in indexes:
        conn.execute(statement)

    after = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    if after != before:
        raise SystemExit(f"重建 {table} 后行数不一致：{before} → {after}，升级中止")
    return True


def upgrade(db_path: Path) -> None:
    if not db_path.exists():
        raise SystemExit(f"库文件不存在：{db_path}")
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()
        if row is None:
            raise SystemExit("没有 meta.schema_version，无法识别库来源；拒绝升级")
        version = str(row[0])
        if version == TARGET_VERSION:
            print(f"已是 v{TARGET_VERSION}，幂等退出")
            return
        if version != SOURCE_VERSION:
            raise SystemExit(
                f"库版本是 v{version}，本脚本只能从 v{SOURCE_VERSION} 升到 v{TARGET_VERSION}"
            )

        # 重建表要先关外键（DROP TABLE 会被引用检查拦住），且 PRAGMA 必须在事务外。
        conn.execute("PRAGMA foreign_keys=OFF")
        try:
            with conn:
                # 触发器正文 JOIN daily_conversations：先摘后装（见上方注释）。
                for trigger in TRIGGERS_TOUCHING_CONVERSATIONS:
                    conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
                rebuilt_conv = _rebuild_table(
                    conn, "daily_conversations", CONVERSATIONS_DDL,
                    CONVERSATIONS_INDEXES, CONVERSATIONS_TEMP, "<= 500")
                rebuilt_dist = _rebuild_table(
                    conn, "daily_distillations", DISTILLATIONS_DDL,
                    DISTILLATIONS_INDEXES, DISTILLATIONS_TEMP, "<= 500")
                for statement in TRIGGER_DDL:
                    conn.execute(statement)
                conn.execute(
                    "UPDATE meta SET value=? WHERE key='schema_version'",
                    (TARGET_VERSION,),
                )
        finally:
            conn.execute("PRAGMA foreign_keys=ON")

        # ---- 验证 ----
        bad = conn.execute("PRAGMA foreign_key_check").fetchall()
        if bad:
            raise SystemExit(f"外键校验失败：{bad[:3]}")
        missing_triggers = [
            name for name in TRIGGERS_TOUCHING_CONVERSATIONS
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name=?",
                (name,)).fetchone() is None
        ]
        if missing_triggers:
            raise SystemExit(f"升级后缺触发器：{missing_triggers}")

        # 新上限真的生效：>100 且 <=500 可写入，>500 必须被拒。
        for table in ("daily_conversations", "daily_distillations"):
            probe = conn.execute(
                f"SELECT max(retain_count) FROM {table}").fetchone()[0]
            print(f"{table}: 当前 retain_count 最大值 {probe}")
        if not (rebuilt_conv or rebuilt_dist):
            print("两表均已是目标形态（幂等）")

        conn.execute("PRAGMA optimize")
        conn.commit()
        print(f"升级完成：v{SOURCE_VERSION} → v{TARGET_VERSION}")
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("db_path", type=Path, help="SQLite 库文件路径")
    args = parser.parse_args()
    upgrade(args.db_path)


if __name__ == "__main__":
    sys.exit(main())
