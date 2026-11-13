#!/usr/bin/env python3
"""把 v115 库升到 v116：日常区附件资源、消息关联、回合尝试与上下文记录。

纯增量：四张新表（daily_assets / daily_message_assets / daily_turn_attempts /
daily_turn_context_items）加配套索引，不改任何旧表、不动任何触发器。
与 schema.sql 逐字对齐（迁移脚本自包含，不解析 schema.sql）。

用法（只指向备份副本验证后，再指真实库）::

    /opt/aevora/backend/.venv/bin/python scripts/upgrade_v116.py <库路径>

升级前请先备份库文件（含 -wal / -shm）。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

SOURCE_VERSION = "115"
TARGET_VERSION = "116"

DDL_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS daily_assets (
        id                    TEXT PRIMARY KEY,
        persona_id            TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
        conversation_id       TEXT NOT NULL REFERENCES daily_conversations (id) ON DELETE RESTRICT,
        kind                  TEXT NOT NULL CHECK (kind IN ('image', 'file')),
        origin                TEXT NOT NULL CHECK (origin IN ('user_upload', 'model_generated')),
        original_filename     TEXT,
        mime_type             TEXT NOT NULL,
        size_bytes            INTEGER NOT NULL CHECK (size_bytes > 0),
        sha256                TEXT NOT NULL,
        storage_relpath       TEXT NOT NULL,
        width                 INTEGER,
        height                INTEGER,
        status                TEXT NOT NULL DEFAULT 'ready'
                              CHECK (status IN ('uploading', 'ready', 'failed', 'unavailable')),
        extraction_status     TEXT NOT NULL DEFAULT 'not_required'
                              CHECK (extraction_status IN ('not_required', 'pending', 'ready', 'failed', 'unsupported')),
        extracted_relpath     TEXT,
        extraction_version    TEXT,
        extraction_error_code TEXT,
        created_at            TEXT NOT NULL,
        UNIQUE (conversation_id, sha256)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_daily_assets_persona
        ON daily_assets (persona_id, kind, created_at DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS daily_message_assets (
        id                   TEXT PRIMARY KEY,
        turn_id              TEXT NOT NULL REFERENCES daily_turns (id) ON DELETE RESTRICT,
        source_message_id    TEXT REFERENCES daily_source_messages (id) ON DELETE RESTRICT,
        assistant_message_id TEXT REFERENCES daily_messages (id) ON DELETE RESTRICT,
        asset_id             TEXT NOT NULL REFERENCES daily_assets (id) ON DELETE RESTRICT,
        ordinal              INTEGER NOT NULL CHECK (ordinal >= 0),
        purpose              TEXT NOT NULL DEFAULT 'user_attachment'
                             CHECK (purpose IN ('user_attachment', 'generated_output')),
        created_at           TEXT NOT NULL,
        CHECK ((source_message_id IS NULL) <> (assistant_message_id IS NULL))
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_daily_message_assets_turn
        ON daily_message_assets (turn_id, ordinal)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_daily_message_assets_asset
        ON daily_message_assets (asset_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS daily_turn_attempts (
        id                     TEXT PRIMARY KEY,
        turn_id                TEXT NOT NULL REFERENCES daily_turns (id) ON DELETE RESTRICT,
        attempt_no             INTEGER NOT NULL CHECK (attempt_no > 0),
        status                 TEXT NOT NULL CHECK (status IN ('running', 'failed', 'completed')),
        context_schema_version TEXT NOT NULL DEFAULT '1',
        created_at             TEXT NOT NULL,
        finished_at            TEXT,
        error_code             TEXT,
        UNIQUE (turn_id, attempt_no)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_daily_turn_attempts_turn
        ON daily_turn_attempts (turn_id, attempt_no DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS daily_turn_context_items (
        id                TEXT PRIMARY KEY,
        turn_id           TEXT NOT NULL REFERENCES daily_turns (id) ON DELETE RESTRICT,
        attempt_id        TEXT NOT NULL REFERENCES daily_turn_attempts (id) ON DELETE RESTRICT,
        ordinal           INTEGER NOT NULL CHECK (ordinal >= 0),
        owner_message_id  TEXT,
        kind              TEXT NOT NULL CHECK (kind IN (
                              'recalled_memory', 'explicit_topic', 'assistant_intermediate',
                              'tool_call_batch', 'tool_result', 'generated_asset', 'recovery_status')),
        payload_json      TEXT NOT NULL,
        payload_sha256    TEXT NOT NULL,
        trust_class       TEXT NOT NULL CHECK (trust_class IN (
                              'recalled_background', 'tool_data', 'external_data', 'assistant_output')),
        material_role     TEXT NOT NULL CHECK (material_role IN (
                              'original_evidence', 'memory_background', 'execution_state')),
        source_kind       TEXT,
        entity_id         TEXT,
        revision_id       TEXT,
        paragraph_no      INTEGER,
        call_id           TEXT,
        created_at        TEXT NOT NULL,
        sent_at           TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_daily_turn_context_items_turn
        ON daily_turn_context_items (turn_id, attempt_id, ordinal)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_daily_turn_context_items_entity
        ON daily_turn_context_items (entity_id, revision_id, paragraph_no)
    """,
)


def upgrade(db_path: Path) -> None:
    if not db_path.exists():
        raise SystemExit(f"库文件不存在：{db_path}")
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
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
        with conn:
            for ddl in DDL_STATEMENTS:
                conn.execute(ddl)
            conn.execute(
                "UPDATE meta SET value=? WHERE key='schema_version'", (TARGET_VERSION,)
            )
        # 验证：新表都在、旧数据没动。
        tables = {
            str(r["name"]) for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        for required in (
            "daily_assets", "daily_message_assets",
            "daily_turn_attempts", "daily_turn_context_items",
        ):
            if required not in tables:
                raise SystemExit(f"升级后缺少表 {required}，升级失败")
        old_counts = conn.execute(
            "SELECT (SELECT COUNT(*) FROM daily_turns), (SELECT COUNT(*) FROM daily_messages)"
        ).fetchone()
        print(f"v{SOURCE_VERSION} → v{TARGET_VERSION} 完成；daily_turns={old_counts[0]} daily_messages={old_counts[1]}（应与升级前一致）")
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="升级 Aevora 库 v115 → v116")
    parser.add_argument("db_path", type=Path)
    args = parser.parse_args()
    upgrade(args.db_path)


if __name__ == "__main__":
    sys.exit(main())
