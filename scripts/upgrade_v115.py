#!/usr/bin/env python3
"""把 v114 库升到 v115：会话级记忆整理模式（现有 / 空闲 / 手动）。

三件事：

* ``daily_conversations`` 加整理模式与空闲参数、空闲计时锚点、自动重试暂停位。
  ``retain_count`` 的 CHECK **不动**——它继续保存"现有模式保留多少条"，
  空闲/手动模式的"有效保留 0"由策略计算，不写回窗口设置。
* **重建 ``daily_distillations``**：``retain_count`` 的 CHECK 只允许 10–100，
  而空闲/手动批次要如实记录"本批保留 0 条"。SQLite 不能改 CHECK，只能建新表
  搬数据再改名。同时加 ``trigger_source``（谁触发的）与 ``remainder_messages``
  （本批之后还剩多少未整理），搬运后照原样重建两个索引。
* 空闲扫描用的部分索引。

用法（只指向隔离库，别指线上）::

    /opt/Aevora/backend/.venv/bin/python scripts/upgrade_v115.py <库路径>

升级前请先备份库文件（含 -wal / -shm）。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

SOURCE_VERSION = "114"
TARGET_VERSION = "115"

# 与 schema.sql 逐字对齐（迁移脚本自包含，不解析 schema.sql）。
ALTER_CONVERSATION = (
    "ALTER TABLE daily_conversations ADD COLUMN "
    "distill_mode TEXT NOT NULL DEFAULT 'retain' "
    "CHECK (distill_mode IN ('retain','idle','manual'))"
)
ALTER_IDLE_MINUTES = (
    "ALTER TABLE daily_conversations ADD COLUMN "
    "distill_idle_minutes INTEGER "
    "CHECK (distill_idle_minutes IS NULL OR (distill_idle_minutes >= 10 AND distill_idle_minutes <= 50))"
)
ALTER_IDLE_MESSAGES = (
    "ALTER TABLE daily_conversations ADD COLUMN "
    "distill_idle_min_messages INTEGER "
    "CHECK (distill_idle_min_messages IS NULL OR (distill_idle_min_messages >= 5 AND distill_idle_min_messages <= 100))"
)
ALTER_IDLE_ANCHOR = "ALTER TABLE daily_conversations ADD COLUMN distill_idle_anchor_at TEXT"
ALTER_AUTO_PAUSED = (
    "ALTER TABLE daily_conversations ADD COLUMN "
    "distill_auto_paused INTEGER NOT NULL DEFAULT 0 CHECK (distill_auto_paused IN (0,1))"
)
ALTER_AUTO_ERROR = "ALTER TABLE daily_conversations ADD COLUMN distill_auto_error TEXT"

CREATE_DISTILLATIONS = """
CREATE TABLE daily_distillations_v115 (
    id              TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES daily_conversations (id) ON DELETE RESTRICT,
    persona_id      TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    -- running=进行中（持锁）；staged=模型产物已暂存、等待恢复保存（可恢复状态，
    -- 重试直接用暂存结果，不再调用模型）；failed / succeeded 为终态。
    status          TEXT NOT NULL CHECK (status IN ('running', 'staged', 'succeeded', 'failed')),
    -- 本批的**有效保留数**：现有模式取窗口设置（10–100），空闲/手动模式恒为 0。
    -- 0 表示本批不预留尾部原文，但不是"窗口设置被改成 0"。
    retain_count    INTEGER NOT NULL CHECK (retain_count >= 0 AND retain_count <= 100),
    -- 本批由谁触发：existing_auto=现有模式发送前拦截；idle_auto=后台空闲调度；
    -- manual=用户点击整理；recovery=失败任务重试（沿用原冻结范围）。
    trigger_source  TEXT NOT NULL DEFAULT 'existing_auto'
                    CHECK (trigger_source IN ('existing_auto','idle_auto','manual','recovery')),
    -- 本批执行时未蒸馏总数与本批之后剩余条数，供界面如实显示"本次 N、尚余 M"。
    pending_before     INTEGER,
    remainder_messages INTEGER,
    first_turn_seq  INTEGER NOT NULL,
    last_turn_seq   INTEGER NOT NULL,
    message_count   INTEGER NOT NULL CHECK (message_count > 0),
    char_count      INTEGER NOT NULL CHECK (char_count > 0),
    digest          TEXT NOT NULL,
    -- 冻结的来源范围：{"messages":[{"kind","message_id","turn_id","turn_seq",
    -- "chars","content_sha256"},...]}；恢复时按内容哈希校验，字数相同不算数。
    scope_json      TEXT NOT NULL,
    -- 模型产物的暂存区：先落库再保存 T1，重试不重复调用模型。
    result_title    TEXT,
    result_body     TEXT,
    -- 本批执行者的租约身份；失败标记与提交都必须核验，防止旧执行者改写新任务。
    owner_token     TEXT,
    attempt_count   INTEGER NOT NULL DEFAULT 1 CHECK (attempt_count > 0),
    error_code      TEXT,
    t1_memory_id    TEXT REFERENCES daily_memories (id) ON DELETE SET NULL,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    finished_at     TEXT
)
"""

COPY_DISTILLATIONS = (
    "INSERT INTO daily_distillations_v115 "
    "(id,conversation_id,persona_id,status,retain_count,first_turn_seq,last_turn_seq,"
    "message_count,char_count,digest,scope_json,result_title,result_body,owner_token,"
    "attempt_count,error_code,t1_memory_id,created_at,updated_at,finished_at) "
    "SELECT id,conversation_id,persona_id,status,retain_count,first_turn_seq,last_turn_seq,"
    "message_count,char_count,digest,scope_json,result_title,result_body,owner_token,"
    "attempt_count,error_code,t1_memory_id,created_at,updated_at,finished_at "
    "FROM daily_distillations"
)

NEW_DDLS = (
    ALTER_CONVERSATION,
    ALTER_IDLE_MINUTES,
    ALTER_IDLE_MESSAGES,
    ALTER_IDLE_ANCHOR,
    ALTER_AUTO_PAUSED,
    ALTER_AUTO_ERROR,
    CREATE_DISTILLATIONS,
    COPY_DISTILLATIONS,
    "DROP TABLE daily_distillations",
    "ALTER TABLE daily_distillations_v115 RENAME TO daily_distillations",
    """
CREATE INDEX idx_daily_distillations_conversation
    ON daily_distillations (conversation_id, created_at DESC)
""",
    """
CREATE UNIQUE INDEX idx_daily_distillations_active_digest
    ON daily_distillations (conversation_id, digest) WHERE status IN ('running', 'succeeded')
""",
    """
CREATE INDEX idx_daily_conversations_idle_scan
    ON daily_conversations (distill_idle_anchor_at)
    WHERE distill_mode = 'idle' AND archived_at IS NULL
""",
)

REQUIRED_INDEXES = (
    "idx_daily_distillations_conversation",
    "idx_daily_distillations_active_digest",
    "idx_daily_conversations_idle_scan",
)

NEW_COLUMNS = (
    "distill_mode",
    "distill_idle_minutes",
    "distill_idle_min_messages",
    "distill_idle_anchor_at",
    "distill_auto_paused",
    "distill_auto_error",
)


def _row_counts(conn: sqlite3.Connection) -> dict[str, int]:
    names = [
        str(row[0]) for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    ]
    return {name: int(conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]) for name in names}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("db_path", type=Path, help="v114 SQLite 库文件路径")
    args = parser.parse_args()
    path: Path = args.db_path

    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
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
            for ddl in NEW_DDLS:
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
        index_names = {str(row[0]) for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'"
        )}
        missing = [name for name in REQUIRED_INDEXES if name not in index_names]
        if missing:
            raise RuntimeError(f"重建后索引缺失：{missing}")
        columns = {str(row["name"]) for row in conn.execute("PRAGMA table_info(daily_conversations)")}
        absent = [name for name in NEW_COLUMNS if name not in columns]
        if absent:
            raise RuntimeError(f"会话表新列缺失：{absent}")
        # 零保留必须真能写进去：这是本次重建的唯一理由，迁移自己先验一遍。
        # 探针行故意指向不存在的会话/人格，所以这段单独关外键——这里验的是
        # CHECK 放不放行 0，不是业务完整性。
        conn.execute("PRAGMA foreign_keys=OFF")
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO daily_distillations "
                "(id,conversation_id,persona_id,status,retain_count,trigger_source,first_turn_seq,"
                "last_turn_seq,message_count,char_count,digest,scope_json,created_at,updated_at) "
                "VALUES ('probe_v115','probe','probe','failed',0,'idle_auto',0,0,1,1,'probe','{}','x','x')"
            )
            conn.execute("DELETE FROM daily_distillations WHERE id='probe_v115'")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.execute("PRAGMA foreign_keys=ON")
        print(f"已升到 v{TARGET_VERSION}；表 {len(after)} 张全部保全，零保留可写入。")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
