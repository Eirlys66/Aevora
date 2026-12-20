#!/usr/bin/env python3
"""把 v117 库升到 v118：工具箱治理层（目录、授权、执行账、执行段）。

两类变更：

1. **纯增量**：九张新表加配套索引，不改任何旧表。
   ``daily_tool_packages`` / ``daily_package_tools`` /
   ``daily_persona_tool_preferences`` / ``daily_tool_grants`` /
   ``daily_tool_guides`` / ``daily_tool_experiences`` /
   ``daily_tool_segments`` / ``daily_tool_executions`` / ``daily_tool_approvals``。

2. **一次表重建**：``daily_turn_context_items`` 的 ``material_role`` CHECK
   从三值扩到四值（新增 ``tool_metadata``）。该表**没有触发器**，也**没有
   其他表的外键指向它**（已实测），因此重建只需恢复它的两个索引，不涉及
   触发器重排或其他表重建。列顺序与旧表完全一致，``INSERT ... SELECT *``
   可用。

与 schema.sql 逐字对齐（迁移脚本自包含，不解析 schema.sql）。

用法（只指向备份副本验证后，再指真实库）::

    /opt/Aevora/backend/.venv/bin/python scripts/upgrade_v118.py <库路径>

升级前请先备份库文件（含 -wal / -shm），并停止 worker 写入。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

SOURCE_VERSION = "117"
TARGET_VERSION = "118"

# ---------------------------------------------------------------- 新表与索引

DDL_STATEMENTS = (
    # ---- 1. 工具包（实例级）----
    """
    CREATE TABLE IF NOT EXISTS daily_tool_packages (
        id                 TEXT PRIMARY KEY,
        name               TEXT NOT NULL,
        purpose            TEXT,
        transport          TEXT NOT NULL CHECK (transport IN (
                               'remote_mcp', 'local_stdio', 'local_code', 'builtin')),
        endpoint           TEXT,
        runtime_manifest   TEXT,
        secret_ref         TEXT,
        status             TEXT NOT NULL DEFAULT 'unchecked' CHECK (status IN (
                               'unchecked', 'checking', 'ready', 'auth_failed',
                               'unreachable', 'catalog_error', 'removed')),
        config_revision    INTEGER NOT NULL DEFAULT 1 CHECK (config_revision > 0),
        catalog_revision   INTEGER NOT NULL DEFAULT 0 CHECK (catalog_revision >= 0),
        catalog_restrictions TEXT,
        guide_revision     INTEGER NOT NULL DEFAULT 0 CHECK (guide_revision >= 0),
        last_check_status  TEXT,
        last_check_error   TEXT,
        last_checked_at    TEXT,
        removed_at         TEXT,
        created_at         TEXT NOT NULL,
        updated_at         TEXT NOT NULL
    )
    """,
    # 逻辑移除后名字可复用；存活期唯一由部分索引保证。
    """
    CREATE UNIQUE INDEX IF NOT EXISTS uq_daily_tool_packages_name_live
        ON daily_tool_packages (name) WHERE removed_at IS NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_daily_tool_packages_status
        ON daily_tool_packages (status, removed_at)
    """,
    # ---- 2. 目录工具：历史版本不可覆盖 ----
    """
    CREATE TABLE IF NOT EXISTS daily_package_tools (
        id                TEXT PRIMARY KEY,
        package_id        TEXT NOT NULL REFERENCES daily_tool_packages (id) ON DELETE RESTRICT,
        tool_key          TEXT NOT NULL,
        remote_name       TEXT NOT NULL,
        model_alias       TEXT NOT NULL,
        catalog_revision  INTEGER NOT NULL CHECK (catalog_revision > 0),
        description       TEXT,
        input_schema      TEXT NOT NULL,
        schema_sha256     TEXT NOT NULL,
        capability_meta   TEXT,
        retired_at        TEXT,
        created_at        TEXT NOT NULL,
        UNIQUE (package_id, tool_key, catalog_revision)
    )
    """,
    # 别名只在"当前有效版本"内唯一，旧版本保留但 alias 让位。
    """
    CREATE UNIQUE INDEX IF NOT EXISTS uq_daily_package_tools_alias_live
        ON daily_package_tools (model_alias) WHERE retired_at IS NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_daily_package_tools_package
        ON daily_package_tools (package_id, catalog_revision)
    """,
    # ---- 3. 人格级偏好：启用与注入方式 ----
    """
    CREATE TABLE IF NOT EXISTS daily_persona_tool_preferences (
        id               TEXT PRIMARY KEY,
        persona_id       TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
        package_id       TEXT NOT NULL REFERENCES daily_tool_packages (id) ON DELETE RESTRICT,
        enabled          INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
        injection_mode   TEXT NOT NULL DEFAULT 'demand'
                         CHECK (injection_mode IN ('fixed', 'demand')),
        policy_revision  INTEGER NOT NULL DEFAULT 1 CHECK (policy_revision > 0),
        created_at       TEXT NOT NULL,
        updated_at       TEXT NOT NULL,
        UNIQUE (persona_id, package_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_daily_persona_tool_preferences_persona
        ON daily_persona_tool_preferences (persona_id, enabled)
    """,
    # ---- 4. 授权：绑定具体工具版本与指纹，不按名字继承 ----
    """
    CREATE TABLE IF NOT EXISTS daily_tool_grants (
        id               TEXT PRIMARY KEY,
        persona_id       TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
        tool_id          TEXT NOT NULL REFERENCES daily_package_tools (id) ON DELETE RESTRICT,
        approved_sha256  TEXT NOT NULL,
        action_class     TEXT NOT NULL CHECK (action_class IN (
                             'read', 'write', 'destructive', 'unknown')),
        policy           TEXT NOT NULL DEFAULT 'allow'
                         CHECK (policy IN ('allow', 'ask', 'deny')),
        policy_revision  INTEGER NOT NULL DEFAULT 1 CHECK (policy_revision > 0),
        granted_at       TEXT NOT NULL,
        revoked_at       TEXT,
        UNIQUE (persona_id, tool_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_daily_tool_grants_persona
        ON daily_tool_grants (persona_id, revoked_at)
    """,
    # ---- 5. 简短指南：版本化，人工审核后发布 ----
    """
    CREATE TABLE IF NOT EXISTS daily_tool_guides (
        id           TEXT PRIMARY KEY,
        package_id   TEXT NOT NULL REFERENCES daily_tool_packages (id) ON DELETE RESTRICT,
        revision     INTEGER NOT NULL CHECK (revision > 0),
        body         TEXT NOT NULL,
        body_sha256  TEXT NOT NULL,
        author       TEXT NOT NULL CHECK (author IN ('user', 'ai', 'system')),
        status       TEXT NOT NULL DEFAULT 'draft' CHECK (status IN (
                         'draft', 'proposed', 'published', 'superseded', 'retired')),
        reviewed_at  TEXT,
        reviewed_by  TEXT,
        created_at   TEXT NOT NULL,
        UNIQUE (package_id, revision)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_daily_tool_guides_live
        ON daily_tool_guides (package_id, status)
    """,
    # ---- 6. 纠错经验：绑定适用版本指纹，独立于授权 ----
    """
    CREATE TABLE IF NOT EXISTS daily_tool_experiences (
        id                    TEXT PRIMARY KEY,
        package_id            TEXT NOT NULL REFERENCES daily_tool_packages (id) ON DELETE RESTRICT,
        tool_id               TEXT REFERENCES daily_package_tools (id) ON DELETE RESTRICT,
        applies_sha256        TEXT,
        body                  TEXT NOT NULL,
        body_sha256           TEXT NOT NULL,
        evidence_execution_id TEXT,
        status                TEXT NOT NULL DEFAULT 'draft' CHECK (status IN (
                                  'draft', 'proposed', 'published', 'superseded', 'retired')),
        reviewed_at           TEXT,
        reviewed_by           TEXT,
        created_at            TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_daily_tool_experiences_tool
        ON daily_tool_experiences (tool_id, status)
    """,
    # ---- 7. 执行段：暂停状态放这里，不动 turn / attempt 的主状态 CHECK ----
    """
    CREATE TABLE IF NOT EXISTS daily_tool_segments (
        id                TEXT PRIMARY KEY,
        turn_id           TEXT NOT NULL REFERENCES daily_turns (id) ON DELETE RESTRICT,
        attempt_id        TEXT NOT NULL REFERENCES daily_turn_attempts (id) ON DELETE RESTRICT,
        segment_no        INTEGER NOT NULL CHECK (segment_no > 0),
        status            TEXT NOT NULL CHECK (status IN (
                              'running', 'paused', 'completed', 'failed', 'stopped')),
        pause_reason      TEXT CHECK (pause_reason IN (
                              'budget', 'approval', 'context_capacity',
                              'unknown_effect', 'interrupted')),
        calls_used        INTEGER NOT NULL DEFAULT 0 CHECK (calls_used >= 0),
        rounds_used       INTEGER NOT NULL DEFAULT 0 CHECK (rounds_used >= 0),
        deadline_at       TEXT,
        cancel_requested  INTEGER NOT NULL DEFAULT 0 CHECK (cancel_requested IN (0, 1)),
        owner_token       TEXT NOT NULL,
        lease_expires_at  TEXT,
        created_at        TEXT NOT NULL,
        updated_at        TEXT NOT NULL,
        UNIQUE (attempt_id, segment_no)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_daily_tool_segments_turn
        ON daily_tool_segments (turn_id, status)
    """,
    # ---- 8. 执行账：一次模型调用一个稳定 ID ----
    """
    CREATE TABLE IF NOT EXISTS daily_tool_executions (
        id             TEXT PRIMARY KEY,
        turn_id        TEXT REFERENCES daily_turns (id) ON DELETE RESTRICT,
        attempt_id     TEXT REFERENCES daily_turn_attempts (id) ON DELETE RESTRICT,
        segment_id     TEXT REFERENCES daily_tool_segments (id) ON DELETE RESTRICT,
        model_call_id  TEXT,
        response_seq   INTEGER,
        persona_id     TEXT NOT NULL,
        tool_id        TEXT REFERENCES daily_package_tools (id) ON DELETE RESTRICT,
        tool_name      TEXT NOT NULL,
        args_json      TEXT NOT NULL,
        args_sha256    TEXT NOT NULL,
        grant_id       TEXT REFERENCES daily_tool_grants (id) ON DELETE RESTRICT,
        status         TEXT NOT NULL CHECK (status IN (
                           'pending', 'running', 'succeeded', 'failed', 'unknown', 'denied')),
        result_ref     TEXT,
        result_excerpt TEXT,
        truncated      INTEGER NOT NULL DEFAULT 0 CHECK (truncated IN (0, 1)),
        error_code     TEXT,
        error_message  TEXT,
        started_at     TEXT,
        finished_at    TEXT,
        created_at     TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_daily_tool_executions_turn
        ON daily_tool_executions (turn_id, created_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_daily_tool_executions_segment
        ON daily_tool_executions (segment_id, status)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_daily_tool_executions_replay
        ON daily_tool_executions (tool_name, args_sha256)
    """,
    # ---- 9. 授权等待：模型不可自行置 approved ----
    """
    CREATE TABLE IF NOT EXISTS daily_tool_approvals (
        id              TEXT PRIMARY KEY,
        persona_id      TEXT NOT NULL,
        conversation_id TEXT,
        turn_id         TEXT,
        tool_id         TEXT,
        scope_json      TEXT,
        scope_sha256    TEXT,
        uses_allowed    INTEGER CHECK (uses_allowed IS NULL OR uses_allowed > 0),
        uses_used       INTEGER NOT NULL DEFAULT 0 CHECK (uses_used >= 0),
        status          TEXT NOT NULL DEFAULT 'pending' CHECK (status IN (
                            'pending', 'approved', 'rejected', 'expired')),
        requested_at    TEXT NOT NULL,
        decided_at      TEXT,
        decided_by      TEXT,
        expires_at      TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_daily_tool_approvals_pending
        ON daily_tool_approvals (status, requested_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_daily_tool_approvals_turn
        ON daily_tool_approvals (turn_id, status)
    """,
)

# ------------------------------------------------- 重建 daily_turn_context_items
# 与旧表列顺序完全一致，仅 material_role 的 CHECK 多一个 tool_metadata。
CONTEXT_ITEMS_DDL = """
    CREATE TABLE {name} (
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
                              'original_evidence', 'memory_background', 'execution_state',
                              'tool_metadata')),
        source_kind       TEXT,
        entity_id         TEXT,
        revision_id       TEXT,
        paragraph_no      INTEGER,
        call_id           TEXT,
        created_at        TEXT NOT NULL,
        sent_at           TEXT
    )
"""

CONTEXT_ITEMS_INDEXES = (
    """
    CREATE INDEX IF NOT EXISTS idx_daily_turn_context_items_turn
        ON daily_turn_context_items (turn_id, attempt_id, ordinal)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_daily_turn_context_items_entity
        ON daily_turn_context_items (entity_id, revision_id, paragraph_no)
    """,
)

TEMP_TABLE = "daily_turn_context_items__v118"


def _table_sql(conn: sqlite3.Connection, name: str) -> str | None:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return None if row is None else str(row[0] or "")


def _rebuild_context_items(conn: sqlite3.Connection) -> bool:
    """把 material_role 扩到四值。返回是否真的重建了。"""
    current = _table_sql(conn, "daily_turn_context_items")
    if current is None:
        # 极早期库没有这张表；创建新版即可。
        conn.execute(CONTEXT_ITEMS_DDL.format(name="daily_turn_context_items"))
        for ddl in CONTEXT_ITEMS_INDEXES:
            conn.execute(ddl)
        return True
    if "tool_metadata" in current:
        return False

    before = conn.execute(
        "SELECT COUNT(*) FROM daily_turn_context_items"
    ).fetchone()[0]

    conn.execute("DROP INDEX IF EXISTS idx_daily_turn_context_items_turn")
    conn.execute("DROP INDEX IF EXISTS idx_daily_turn_context_items_entity")
    conn.execute(f"DROP TABLE IF EXISTS {TEMP_TABLE}")
    conn.execute(CONTEXT_ITEMS_DDL.format(name=TEMP_TABLE))
    # 列顺序与数量完全一致，可直接按位置搬运。
    conn.execute(
        f"INSERT INTO {TEMP_TABLE} SELECT * FROM daily_turn_context_items"
    )
    conn.execute("DROP TABLE daily_turn_context_items")
    conn.execute(
        f"ALTER TABLE {TEMP_TABLE} RENAME TO daily_turn_context_items"
    )
    for ddl in CONTEXT_ITEMS_INDEXES:
        conn.execute(ddl)

    after = conn.execute(
        "SELECT COUNT(*) FROM daily_turn_context_items"
    ).fetchone()[0]
    if after != before:
        raise SystemExit(
            f"重建 context_items 后行数不一致：{before} → {after}，升级中止"
        )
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
                for ddl in DDL_STATEMENTS:
                    conn.execute(ddl)
                _rebuild_context_items(conn)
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

        expected = (
            "daily_tool_packages",
            "daily_package_tools",
            "daily_persona_tool_preferences",
            "daily_tool_grants",
            "daily_tool_guides",
            "daily_tool_experiences",
            "daily_tool_segments",
            "daily_tool_executions",
            "daily_tool_approvals",
        )
        present = {
            str(r["name"])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        missing = [t for t in expected if t not in present]
        if missing:
            raise SystemExit(f"升级后缺表：{missing}")

        ctx_sql = _table_sql(conn, "daily_turn_context_items") or ""
        if "tool_metadata" not in ctx_sql:
            raise SystemExit("context_items 的 material_role 未包含 tool_metadata")

        idx = {
            str(r["name"])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND sql IS NOT NULL"
            )
        }
        for need in (
            "idx_daily_turn_context_items_turn",
            "idx_daily_turn_context_items_entity",
            "uq_daily_tool_packages_name_live",
            "uq_daily_package_tools_alias_live",
        ):
            if need not in idx:
                raise SystemExit(f"升级后缺索引：{need}")

        stats = conn.execute(
            "SELECT (SELECT COUNT(*) FROM daily_turn_context_items),"
            " (SELECT COUNT(*) FROM daily_turns),"
            " (SELECT COUNT(*) FROM daily_source_messages),"
            " (SELECT COUNT(*) FROM daily_memories)"
        ).fetchone()
        print(
            f"v{SOURCE_VERSION} → v{TARGET_VERSION} 完成；"
            f"context_items={stats[0]} turns={stats[1]} "
            f"source_messages={stats[2]} memories={stats[3]}"
            "（前三项应与升级前一致）"
        )
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="升级 Aevora 库 v117 → v118")
    parser.add_argument("db_path", type=Path)
    args = parser.parse_args()
    upgrade(args.db_path)


if __name__ == "__main__":
    sys.exit(main())
