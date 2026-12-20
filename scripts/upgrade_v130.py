#!/usr/bin/env python3
"""Explicit v129 -> v130: worldbook two-layer refactor.

- Adds ``core_revision`` to ``daily_personas`` (default 1, >= 1).
- Creates ``daily_worldbook_blocks`` with ``(persona_id, mode, sort_order, created_at, id)`` index
  and ``UNIQUE (persona_id, sort_order)`` / ``UNIQUE (persona_id, idempotency_key)``.
- Drops obsolete legacy section / prompt columns from ``daily_personas`` using native
  SQLite ``ALTER TABLE ... DROP COLUMN`` with ``PRAGMA foreign_keys=ON`` kept enabled
  throughout (never rebuilding or dropping ``daily_personas``).

Stop writers and verify a consistent backup before upgrading a running instance.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sqlite3

SOURCE_VERSION = "129"
TARGET_VERSION = "130"

OBSOLETE_PERSONA_COLUMNS: tuple[str, ...] = (
    "ai_persona_sections",
    "user_persona_sections",
    "ai_persona_resident",
    "user_persona_resident",
    "system_prompt",
    "prompt_enabled",
)

REQUIRED_PERSONA_COLUMNS = {
    "id", "label", "ai_persona", "user_persona", "core_revision",
    "status", "created_at", "updated_at",
}

REQUIRED_BLOCK_COLUMNS = {
    "id", "persona_id", "title", "content", "mode", "sort_order",
    "revision", "idempotency_key", "request_digest", "created_at", "updated_at",
}

WORLDBOOK_DDL: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS daily_worldbook_blocks (
        id              TEXT PRIMARY KEY,
        persona_id      TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
        title           TEXT NOT NULL CHECK (length(trim(title)) > 0 AND length(title) <= 80),
        content         TEXT NOT NULL CHECK (length(trim(content)) > 0 AND length(content) <= 5000),
        mode            TEXT NOT NULL DEFAULT 'active'
                        CHECK (mode IN ('active', 'on_demand', 'disabled')),
        sort_order      INTEGER NOT NULL CHECK (sort_order >= 1),
        revision        INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
        idempotency_key TEXT,
        request_digest  TEXT,
        created_at      TEXT NOT NULL,
        updated_at      TEXT NOT NULL,
        UNIQUE (persona_id, sort_order),
        UNIQUE (persona_id, idempotency_key)
    )""",
    """CREATE INDEX IF NOT EXISTS idx_daily_worldbook_blocks_persona
        ON daily_worldbook_blocks (persona_id, mode, sort_order, created_at, id)""",
)

ACTIVE_GUARDS: tuple[tuple[str, str], ...] = (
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
)


def _drop_obsolete_column(conn: sqlite3.Connection, col: str) -> None:
    """Drop one obsolete column natively; extracted for fault-injection tests."""
    conn.execute(f"ALTER TABLE daily_personas DROP COLUMN {col}")


def _verify_v130(conn: sqlite3.Connection) -> None:
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "daily_personas" not in names or "daily_worldbook_blocks" not in names:
        raise RuntimeError("v130 校验失败：缺少 daily_personas 或 daily_worldbook_blocks")

    persona_cols = {r[1] for r in conn.execute("PRAGMA table_info(daily_personas)")}
    missing_p = REQUIRED_PERSONA_COLUMNS - persona_cols
    if missing_p:
        raise RuntimeError(f"v130 校验失败：daily_personas 缺列 {sorted(missing_p)}")
    leftover = set(OBSOLETE_PERSONA_COLUMNS) & persona_cols
    if leftover:
        raise RuntimeError(f"v130 校验失败：daily_personas 仍存在废弃列 {sorted(leftover)}")

    block_cols = {r[1] for r in conn.execute("PRAGMA table_info(daily_worldbook_blocks)")}
    missing_b = REQUIRED_BLOCK_COLUMNS - block_cols
    if missing_b:
        raise RuntimeError(f"v130 校验失败：daily_worldbook_blocks 缺列 {sorted(missing_b)}")

    indexes = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='daily_worldbook_blocks'"
        )
    }
    if "idx_daily_worldbook_blocks_persona" not in indexes:
        raise RuntimeError("v130 校验失败：缺少 idx_daily_worldbook_blocks_persona 索引")
    idx_cols = [r[2] for r in conn.execute("PRAGMA index_info('idx_daily_worldbook_blocks_persona')")]
    if idx_cols != ["persona_id", "mode", "sort_order", "created_at", "id"]:
        raise RuntimeError(f"v130 校验失败：索引列顺序不符 {idx_cols}")

    # PRIMARY KEY 与 NOT NULL 校验
    p_info = {r[1]: r for r in conn.execute("PRAGMA table_info(daily_personas)")}
    if not p_info.get("id") or not bool(p_info["id"][5]):
        raise RuntimeError("v130 校验失败：daily_personas.id 缺少 PRIMARY KEY")
    for col in ("label", "ai_persona", "user_persona", "status", "created_at", "updated_at", "core_revision"):
        if not p_info.get(col) or not bool(p_info[col][3]):
            raise RuntimeError(f"v130 校验失败：daily_personas.{col} 缺少 NOT NULL")
    b_info = {r[1]: r for r in conn.execute("PRAGMA table_info(daily_worldbook_blocks)")}
    if not b_info.get("id") or not bool(b_info["id"][5]):
        raise RuntimeError("v130 校验失败：daily_worldbook_blocks.id 缺少 PRIMARY KEY")
    for col in ("persona_id", "title", "content", "mode", "sort_order", "revision", "created_at", "updated_at"):
        if not b_info.get(col) or not bool(b_info[col][3]):
            raise RuntimeError(f"v130 校验失败：daily_worldbook_blocks.{col} 缺少 NOT NULL")

    # 外键约束校验
    fk_rows = conn.execute("PRAGMA foreign_key_list(daily_worldbook_blocks)").fetchall()
    if not any(r[2] == "daily_personas" and r[3] == "persona_id" and r[4] == "id" and str(r[6]).upper() == "RESTRICT" for r in fk_rows):
        raise RuntimeError("v130 校验失败：daily_worldbook_blocks 缺少到 daily_personas(id) ON DELETE RESTRICT 的外键")

    # 实测外键拦截（缺失 persona_id 必须报 IntegrityError）
    try:
        conn.execute(
            "INSERT INTO daily_worldbook_blocks "
            "(id,persona_id,title,content,mode,sort_order,revision,created_at,updated_at) "
            "VALUES ('__v130_fk_probe__','__missing_persona__','t','c','active',1,1,'t','t')"
        )
    except sqlite3.IntegrityError:
        pass
    else:
        conn.execute("DELETE FROM daily_worldbook_blocks WHERE id='__v130_fk_probe__'")
        raise RuntimeError("v130 校验失败：外键约束未生效")

    # Verify all CHECK and UNIQUE constraints in a rolled-back SAVEPOINT (never masked by FK errors).
    conn.execute("SAVEPOINT v130_probe")
    try:
        conn.execute(
            "INSERT INTO daily_personas (id,label,ai_persona,user_persona,status,created_at,updated_at,core_revision) "
            "VALUES ('__v130_probe_p__','probe','','','active','t','t',1)"
        )
        # core_revision >= 1
        try:
            conn.execute(
                "INSERT INTO daily_personas (id,label,ai_persona,user_persona,status,created_at,updated_at,core_revision) "
                "VALUES ('__v130_probe_p2__','probe','','','active','t','t',0)"
            )
        except sqlite3.IntegrityError:
            pass
        else:
            raise RuntimeError("v130 校验失败：daily_personas.core_revision 约束未生效")

        # Valid worldbook block baseline
        conn.execute(
            "INSERT INTO daily_worldbook_blocks "
            "(id,persona_id,title,content,mode,sort_order,revision,idempotency_key,created_at,updated_at) "
            "VALUES ('__v130_probe_b1__','__v130_probe_p__','t','c','active',1,1,'k1','t','t')"
        )

        bad_inserts = (
            ("mode CHECK", "INSERT INTO daily_worldbook_blocks (id,persona_id,title,content,mode,sort_order,revision,created_at,updated_at) VALUES ('__p','__v130_probe_p__','t','c','bogus',2,1,'t','t')"),
            ("title CHECK", "INSERT INTO daily_worldbook_blocks (id,persona_id,title,content,mode,sort_order,revision,created_at,updated_at) VALUES ('__p','__v130_probe_p__','   ','c','active',2,1,'t','t')"),
            ("content CHECK", "INSERT INTO daily_worldbook_blocks (id,persona_id,title,content,mode,sort_order,revision,created_at,updated_at) VALUES ('__p','__v130_probe_p__','t','   ','active',2,1,'t','t')"),
            ("sort_order CHECK", "INSERT INTO daily_worldbook_blocks (id,persona_id,title,content,mode,sort_order,revision,created_at,updated_at) VALUES ('__p','__v130_probe_p__','t','c','active',0,1,'t','t')"),
            ("revision CHECK", "INSERT INTO daily_worldbook_blocks (id,persona_id,title,content,mode,sort_order,revision,created_at,updated_at) VALUES ('__p','__v130_probe_p__','t','c','active',2,0,'t','t')"),
            ("UNIQUE(persona_id, sort_order)", "INSERT INTO daily_worldbook_blocks (id,persona_id,title,content,mode,sort_order,revision,created_at,updated_at) VALUES ('__p','__v130_probe_p__','t','c','active',1,1,'t','t')"),
            ("UNIQUE(persona_id, idempotency_key)", "INSERT INTO daily_worldbook_blocks (id,persona_id,title,content,mode,sort_order,revision,idempotency_key,created_at,updated_at) VALUES ('__p','__v130_probe_p__','t','c','active',2,1,'k1','t','t')"),
        )
        for label, sql in bad_inserts:
            try:
                conn.execute(sql)
            except sqlite3.IntegrityError:
                pass
            else:
                raise RuntimeError(f"v130 校验失败：{label} 未生效")
    finally:
        conn.execute("ROLLBACK TO SAVEPOINT v130_probe")
        conn.execute("RELEASE SAVEPOINT v130_probe")

    if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        raise RuntimeError("v130 校验失败：integrity_check 未通过")
    if conn.execute("PRAGMA foreign_key_check").fetchall():
        raise RuntimeError("v130 校验失败：外键检查未通过")


def upgrade(db_path: Path) -> None:
    if sqlite3.sqlite_version_info < (3, 35, 0):
        raise RuntimeError(
            f"SQLite {sqlite3.sqlite_version} 不支持原生 ALTER TABLE DROP COLUMN（需 >= 3.35.0）"
        )
    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=rw", uri=True, isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if row is None or row[0] not in {SOURCE_VERSION, TARGET_VERSION}:
            raise RuntimeError("仅支持 v129 -> v130，不允许跳版")

        for table, condition in ACTIVE_GUARDS:
            try:
                busy = conn.execute(f"SELECT 1 FROM {table} WHERE {condition} LIMIT 1").fetchone()
            except sqlite3.OperationalError:
                continue
            if busy:
                raise RuntimeError("存在活动处理，请结清并停服务后迁移：" + table)

        if row[0] == TARGET_VERSION:
            _verify_v130(conn)
            conn.execute("COMMIT")
            return

        existing_cols = {r[1] for r in conn.execute("PRAGMA table_info(daily_personas)")}
        if "core_revision" not in existing_cols:
            conn.execute(
                "ALTER TABLE daily_personas ADD COLUMN core_revision "
                "INTEGER NOT NULL DEFAULT 1 CHECK (core_revision >= 1)"
            )

        for stmt in WORLDBOOK_DDL:
            conn.execute(stmt)

        for col in OBSOLETE_PERSONA_COLUMNS:
            if col in existing_cols:
                _drop_obsolete_column(conn, col)

        conn.execute(
            "UPDATE meta SET value=?, updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') "
            "WHERE key='schema_version'",
            (TARGET_VERSION,),
        )

        _verify_v130(conn)
        conn.execute("COMMIT")
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("db_path", type=Path)
    upgrade(parser.parse_args().db_path)
