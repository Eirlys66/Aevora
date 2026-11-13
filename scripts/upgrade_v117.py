#!/usr/bin/env python3
"""把 v116 库升到 v117：@主题接线。

唯一变更：daily_turns 加 topic_ids TEXT 列（JSON 数组，NULL = 无显式
主题选择）。ALTER TABLE ADD COLUMN 不重建表，不影响触发器。
与 schema.sql 逐字对齐（迁移脚本自包含，不解析 schema.sql）。

用法（只指向备份副本验证后，再指真实库）::

    /opt/aevora/backend/.venv/bin/python scripts/upgrade_v117.py <库路径>

升级前请先备份库文件（含 -wal / -shm）。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

SOURCE_VERSION = "116"
TARGET_VERSION = "117"

DDL_STATEMENTS = (
    """
    ALTER TABLE daily_turns ADD COLUMN topic_ids TEXT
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
        existing = {
            str(r["name"]) for r in conn.execute(
                "SELECT name FROM pragma_table_info('daily_turns')")
        }
        with conn:
            if "topic_ids" not in existing:
                for ddl in DDL_STATEMENTS:
                    conn.execute(ddl)
            conn.execute(
                "UPDATE meta SET value=? WHERE key='schema_version'", (TARGET_VERSION,)
            )
        # 验证：新列在、旧行数没动。
        columns = {
            str(r["name"]) for r in conn.execute(
                "SELECT name FROM pragma_table_info('daily_turns')")
        }
        if "topic_ids" not in columns:
            raise SystemExit("升级后 daily_turns 缺少 topic_ids 列，升级失败")
        counts = conn.execute(
            "SELECT (SELECT COUNT(*) FROM daily_turns), (SELECT COUNT(*) FROM daily_source_messages)"
        ).fetchone()
        print(f"v{SOURCE_VERSION} → v{TARGET_VERSION} 完成；daily_turns={counts[0]} daily_source_messages={counts[1]}（应与升级前一致）")
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="升级 Aevora 库 v116 → v117")
    parser.add_argument("db_path", type=Path)
    args = parser.parse_args()
    upgrade(args.db_path)


if __name__ == "__main__":
    sys.exit(main())
