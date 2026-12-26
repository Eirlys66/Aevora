#!/usr/bin/env python3
"""Explicit v147 -> v148 upgrade: previous_applies_sha256 & previous evidence columns for safe rollback.

Stop writers and back up before use. All new nullable columns and schema_version bump
execute inside one explicit BEGIN IMMEDIATE transaction. Existing rows are preserved.
"""
import argparse
from pathlib import Path
import sqlite3

SOURCE_VERSION = "147"
TARGET_VERSION = "148"

NEW_COLUMNS: tuple[tuple[str, str], ...] = (
    ("previous_applies_sha256", "TEXT"),
    ("previous_evidence_execution_id", "TEXT"),
    ("previous_evidence_source", "TEXT"),
)


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})")}


def _validate(conn: sqlite3.Connection) -> None:
    exp_cols = _table_columns(conn, "daily_tool_experiences")
    missing = [name for name, _ in NEW_COLUMNS if name not in exp_cols]
    if missing:
        raise RuntimeError(f"v148 daily_tool_experiences 缺少列：{', '.join(missing)}")
    fk_issues = conn.execute("PRAGMA foreign_key_check").fetchall()
    if fk_issues:
        raise RuntimeError(f"v148 外键检查失败：{fk_issues[:3]}")
    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        raise RuntimeError(f"v148 完整性检查失败：{integrity}")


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
            return "already_v148"
        if version != SOURCE_VERSION:
            raise RuntimeError(
                f"仅支持从 v{SOURCE_VERSION} 升级到 v{TARGET_VERSION}，当前为 v{version or '未知'}（禁止跳版）"
            )
        conn.execute("BEGIN IMMEDIATE")
        try:
            exp_cols = _table_columns(conn, "daily_tool_experiences")
            for col_name, col_def in NEW_COLUMNS:
                if col_name not in exp_cols:
                    conn.execute(f"ALTER TABLE daily_tool_experiences ADD COLUMN {col_name} {col_def}")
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
    parser = argparse.ArgumentParser(description="Upgrade Aevora SQLite database from schema v147 to v148.")
    parser.add_argument("db_path", type=Path)
    args = parser.parse_args()
    print(upgrade(args.db_path))


if __name__ == "__main__":
    main()
