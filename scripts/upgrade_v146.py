#!/usr/bin/env python3
"""Explicit v145 -> v146 per-persona Codex model & reasoning effort columns upgrade.

Stop writers and back up before use. All new columns (nullable, NO default values) and
schema_version bump execute inside one explicit BEGIN IMMEDIATE transaction.
"""
import argparse
from pathlib import Path
import sqlite3

SOURCE_VERSION = "145"
TARGET_VERSION = "146"

REQUIRED_CONTROL_COLUMNS = ("codex_model", "codex_reasoning_effort")
REQUIRED_TURN_COLUMNS = (
    "codex_model",
    "codex_reasoning_effort",
    "actual_codex_model",
    "actual_codex_reasoning_effort",
)


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})")}


def _validate(conn: sqlite3.Connection) -> None:
    ctrl_cols = _table_columns(conn, "studio_persona_controls")
    missing_ctrl = [c for c in REQUIRED_CONTROL_COLUMNS if c not in ctrl_cols]
    if missing_ctrl:
        raise RuntimeError(f"v146 studio_persona_controls 缺少列：{', '.join(missing_ctrl)}")
    turn_cols = _table_columns(conn, "studio_turns")
    missing_turn = [c for c in REQUIRED_TURN_COLUMNS if c not in turn_cols]
    if missing_turn:
        raise RuntimeError(f"v146 studio_turns 缺少列：{', '.join(missing_turn)}")
    fk_issues = conn.execute("PRAGMA foreign_key_check").fetchall()
    if fk_issues:
        raise RuntimeError(f"v146 外键检查失败：{fk_issues[:3]}")
    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        raise RuntimeError(f"v146 完整性检查失败：{integrity}")


def upgrade(db_path: Path) -> str:
    path = Path(db_path)
    if not path.exists():
        raise RuntimeError(f"数据库不存在：{path}")
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        version = str(row[0]) if row else ""
        if version == TARGET_VERSION:
            _validate(conn)
            return "already_v146"
        if version != SOURCE_VERSION:
            raise RuntimeError(
                f"仅支持从 v{SOURCE_VERSION} 升级到 v{TARGET_VERSION}，当前为 v{version or '未知'}（禁止跳版）"
            )
        conn.execute("BEGIN IMMEDIATE")
        try:
            ctrl_cols = _table_columns(conn, "studio_persona_controls")
            if "codex_model" not in ctrl_cols:
                conn.execute("ALTER TABLE studio_persona_controls ADD COLUMN codex_model TEXT")
            if "codex_reasoning_effort" not in ctrl_cols:
                conn.execute("ALTER TABLE studio_persona_controls ADD COLUMN codex_reasoning_effort TEXT")

            turn_cols = _table_columns(conn, "studio_turns")
            for col in REQUIRED_TURN_COLUMNS:
                if col not in turn_cols:
                    conn.execute(f"ALTER TABLE studio_turns ADD COLUMN {col} TEXT")

            conn.execute(
                "INSERT INTO meta (key, value, updated_at) VALUES ('schema_version', ?, datetime('now')) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (TARGET_VERSION,),
            )
            _validate(conn)
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        return "upgraded"
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Upgrade Aevora SQLite database from schema v145 to v146.")
    parser.add_argument("db_path", type=Path)
    args = parser.parse_args()
    print(upgrade(args.db_path))


if __name__ == "__main__":
    main()
