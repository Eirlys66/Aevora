#!/usr/bin/env python3
"""Explicit v142 -> v143 cognition introspection & T3 recall schema upgrade.

Stop writers and back up before use. All table rebuilds, new tables, and schema_version
bump execute inside one explicit BEGIN IMMEDIATE transaction. Compatible with both
fresh v142 schemas and historical v136-upgraded daily_turns tables lacking a turn_kind CHECK.
"""
import argparse
from pathlib import Path
import re
import sqlite3

SOURCE_VERSION = "142"
TARGET_VERSION = "143"

NEW_DDL_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS daily_cognition_introspect_runs (
    id                   TEXT PRIMARY KEY,
    persona_id           TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    run_date             TEXT NOT NULL,
    trigger_source       TEXT NOT NULL CHECK (trigger_source IN ('nightly', 'manual')),
    status               TEXT NOT NULL DEFAULT 'screening'
                         CHECK (status IN ('screening', 'deferred', 'waking', 'completed', 'skipped', 'failed')),
    candidate_atom_count INTEGER NOT NULL DEFAULT 0 CHECK (candidate_atom_count >= 0),
    selected_quotes_json TEXT NOT NULL DEFAULT '[]'
                         CHECK (json_valid(selected_quotes_json) AND json_type(selected_quotes_json) = 'array'),
    conversation_id      TEXT REFERENCES daily_conversations (id) ON DELETE RESTRICT,
    turn_id              TEXT REFERENCES daily_turns (id) ON DELETE RESTRICT,
    created_t3_ids_json  TEXT NOT NULL DEFAULT '[]'
                         CHECK (json_valid(created_t3_ids_json) AND json_type(created_t3_ids_json) = 'array'),
    revised_t3_ids_json  TEXT NOT NULL DEFAULT '[]'
                         CHECK (json_valid(revised_t3_ids_json) AND json_type(revised_t3_ids_json) = 'array'),
    reason               TEXT NOT NULL DEFAULT '',
    error                TEXT NOT NULL DEFAULT '',
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
)""",
    """CREATE INDEX IF NOT EXISTS idx_daily_cognition_introspect_runs_persona
    ON daily_cognition_introspect_runs (persona_id, created_at DESC)""",
    """CREATE TABLE IF NOT EXISTS daily_cognition_screened_atoms (
    persona_id       TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    atomic_memory_id TEXT NOT NULL,
    revision_id      TEXT NOT NULL,
    run_id           TEXT NOT NULL REFERENCES daily_cognition_introspect_runs (id) ON DELETE RESTRICT,
    outcome          TEXT NOT NULL CHECK (outcome IN ('selected', 'skipped')),
    screened_at      TEXT NOT NULL,
    PRIMARY KEY (persona_id, atomic_memory_id, revision_id)
)""",
    """CREATE TABLE IF NOT EXISTS daily_self_awareness_atomic_sources (
    revision_id       TEXT NOT NULL,
    self_awareness_id TEXT NOT NULL,
    persona_id        TEXT NOT NULL,
    atomic_memory_id  TEXT NOT NULL,
    created_at        TEXT NOT NULL,
    PRIMARY KEY (revision_id, atomic_memory_id),
    FOREIGN KEY (self_awareness_id, revision_id)
        REFERENCES daily_self_awareness_revisions (self_awareness_id, id) ON DELETE RESTRICT,
    FOREIGN KEY (atomic_memory_id, persona_id)
        REFERENCES daily_atomic_memories (id, persona_id) ON DELETE RESTRICT
)""",
)

TURN_KIND_NEW_CHK = "CHECK (turn_kind IN ('user', 'autonomous_wake', 'cognition_introspect'))"
SOURCE_KIND_NEW_CHK = "CHECK (source_kind IN ('topic_digest', 'atomic_memory', 'self_awareness'))"
PASSAGES_OLD_CHK = "CHECK ((source_kind='topic_digest' AND topic_id IS NOT NULL AND digest_id IS NOT NULL AND atomic_memory_id IS NULL) OR (source_kind='atomic_memory' AND atomic_memory_id IS NOT NULL AND topic_id IS NULL AND digest_id IS NULL))"
PASSAGES_NEW_CHK = "CHECK ((source_kind='topic_digest' AND topic_id IS NOT NULL AND digest_id IS NOT NULL AND atomic_memory_id IS NULL) OR (source_kind='atomic_memory' AND atomic_memory_id IS NOT NULL AND topic_id IS NULL AND digest_id IS NULL) OR (source_kind='self_awareness' AND topic_id IS NULL AND digest_id IS NULL AND atomic_memory_id IS NULL))"


def _guard(conn: sqlite3.Connection) -> None:
    checks = (
        ("daily_user_profile_jobs", "status='running'"),
        ("jobs", "status IN ('leased','running')"),
        ("daily_turns", "status='pending'"),
        ("daily_turn_attempts", "status='running'"),
        ("daily_distillations", "status='running'"),
        ("daily_reflection_reviews", "status='running'"),
        ("daily_cognition_review_runs", "status IN ('running','planned','applied')"),
        ("daily_nightly_runs", "status IN ('planning','executing')"),
        ("daily_recall_index_jobs", "status IN ('leased','running')"),
        ("daily_chat_streams", "state NOT IN ('completed','failed','interrupted')"),
        ("daily_tool_executions", "status='running'"),
    )
    for table, where in checks:
        if conn.execute(f"SELECT 1 FROM {table} WHERE {where} LIMIT 1").fetchone():
            raise RuntimeError(f"存在进行中的后台任务（{table}），请先停写再升级")


def _rewrite_table_sql(table: str, sql: str) -> str | None:
    if table == "daily_turns":
        if "cognition_introspect" in sql:
            return None
        m = re.search(r"CHECK\s*\(\s*turn_kind\s+IN\s*\([^)]+\)\s*\)", sql, re.I)
        if m:
            return sql[:m.start()] + TURN_KIND_NEW_CHK + sql[m.end():]
        # Historical v136 added `turn_kind TEXT NOT NULL DEFAULT 'user'` without a CHECK constraint.
        m2 = re.search(r"(turn_kind\s+TEXT\s+NOT\s+NULL\s+DEFAULT\s+'user')", sql, re.I)
        if m2:
            return sql[:m2.end()] + " " + TURN_KIND_NEW_CHK + sql[m2.end():]
        raise RuntimeError("表 daily_turns 缺少 turn_kind 列定义，无法升级")

    new_sql = sql
    changed = False
    if "self_awareness" not in new_sql:
        m = re.search(r"CHECK\s*\(\s*source_kind\s+IN\s*\([^)]+\)\s*\)", new_sql, re.I)
        if not m:
            raise RuntimeError(f"表 {table} 缺少 source_kind CHECK 约束")
        new_sql = new_sql[:m.start()] + SOURCE_KIND_NEW_CHK + new_sql[m.end():]
        changed = True
    if table == "daily_recall_passages" and PASSAGES_NEW_CHK not in new_sql:
        if PASSAGES_OLD_CHK not in new_sql:
            raise RuntimeError("daily_recall_passages 复合约束与 v142 不一致")
        new_sql = new_sql.replace(PASSAGES_OLD_CHK, PASSAGES_NEW_CHK, 1)
        changed = True
    return new_sql if changed else None


def _rebuild_table(conn: sqlite3.Connection, table: str) -> None:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    if row is None or not row[0]:
        raise RuntimeError(f"缺少表：{table}")
    new_sql = _rewrite_table_sql(table, row[0])
    if new_sql is None:
        return
    indexes = [
        r[0] for r in conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name=? AND sql IS NOT NULL",
            (table,),
        ).fetchall()
    ]
    triggers = [
        r[0] for r in conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND tbl_name=? AND sql IS NOT NULL",
            (table,),
        ).fetchall()
    ]
    cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
    col_csv = ", ".join(f'"{c}"' for c in cols)
    tmp = f"__v143_old_{table}"
    conn.execute(f'ALTER TABLE "{table}" RENAME TO "{tmp}"')
    conn.execute(new_sql)
    conn.execute(f'INSERT INTO "{table}" ({col_csv}) SELECT {col_csv} FROM "{tmp}"')
    conn.execute(f'DROP TABLE "{tmp}"')
    for idx_sql in indexes:
        conn.execute(idx_sql)
    for trg_sql in triggers:
        conn.execute(trg_sql)


def upgrade(db_path: Path) -> str:
    # isolation_level=None gives full explicit BEGIN IMMEDIATE / COMMIT / ROLLBACK control
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        ver_row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        version = str(ver_row[0]) if ver_row else ""
        if version == TARGET_VERSION:
            return "already_v143"
        if version != SOURCE_VERSION:
            raise RuntimeError(f"仅支持从 v{SOURCE_VERSION} 升级到 v{TARGET_VERSION}，当前为 v{version}")
        _guard(conn)
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("PRAGMA legacy_alter_table = ON")
        conn.execute("BEGIN IMMEDIATE")
        try:
            for table in ("daily_turns", "daily_recall_index_jobs", "daily_recall_passages", "daily_recall_state"):
                _rebuild_table(conn, table)
            for stmt in NEW_DDL_STATEMENTS:
                conn.execute(stmt)
            conn.execute("UPDATE meta SET value=? WHERE key='schema_version'", (TARGET_VERSION,))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.execute("PRAGMA legacy_alter_table = OFF")
            conn.execute("PRAGMA foreign_keys = ON")
        if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("v143 integrity_check 失败")
        if conn.execute("PRAGMA foreign_key_check").fetchall():
            raise RuntimeError("v143 foreign_key_check 失败")
        return "upgraded"
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Upgrade Aevora SQLite DB from v142 to v143.")
    parser.add_argument("db_path", type=Path)
    args = parser.parse_args()
    status = upgrade(args.db_path)
    print(f"v143 upgrade result: {status}")


if __name__ == "__main__":
    main()
