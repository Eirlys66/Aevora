#!/usr/bin/env python3
"""把 **v103 的隔离测试库** 升到 v104（只给 ``daily_material_pool`` 加 ``blocked_refs``）。

这一版只追加一列，理由也只有一个：材料池需要把"还没轮到送"和"永远送不进去"
分开记。原先两者都躺在 ``unresolved_refs`` 里，面板看不出"再等等"和"要改配置"
的区别。

为什么仍然单独一个脚本、不塞进 ``init_db``：

``init_db`` 的承诺是"打开库不会改结构"——见到版本不符就明确拒绝。这条承诺一旦
被"顺便升一下"打破，就再也没法回答"这个库到底被谁改过"。升级必须是**显式、
有人按下去**的动作。

做四件事：
1. 核验来源版本是 103（其它一律拒绝，不动手）；已是 104 直接返回；
2. 检查列是否已存在（v102 经 ``upgrade_v103.py`` 升上来的库可能已经带着这一列，
   因为 ``schema.sql`` 是同一份定义）——已存在就只补版本号，不重复 ALTER；
3. ``ALTER TABLE ... ADD COLUMN``，默认 ``'[]'``，与建库定义一致；
4. 把 ``meta.schema_version`` 改成 104。

幂等：重复执行只会打印"无需升级"。失败整笔回滚，不留半截结构。

用法（只指向隔离库，别指线上）：:

    backend/.venv/bin/python scripts/upgrade_v104.py /opt/Aevora-trial/data/aevora.db

升级前请先备份库文件（含 -wal / -shm）。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

SOURCE_VERSION = "103"
TARGET_VERSION = "104"
TABLE = "daily_material_pool"
COLUMN = "blocked_refs"
# 与 schema.sql 里的列定义保持一致：NOT NULL + 常量默认值，旧行自动落 '[]'。
ALTER_SQL = f"ALTER TABLE {TABLE} ADD COLUMN {COLUMN} TEXT NOT NULL DEFAULT '[]'"


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {str(row["name"]) for row in conn.execute(f"PRAGMA table_info({table})")}
    except sqlite3.OperationalError:
        return set()


def upgrade(db_path: Path) -> int:
    if not db_path.exists() or db_path.stat().st_size == 0:
        print(f"库文件不存在或为空：{db_path}", file=sys.stderr)
        print("新库请直接用 init-db（空库按基线建表），本脚本只负责 v103 → v104。", file=sys.stderr)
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
            existing = _columns(conn, TABLE)
            if not existing:
                print(
                    f"找不到表 {TABLE}；这个库不像 v{SOURCE_VERSION} 的材料池基线，"
                    "拒绝动手。",
                    file=sys.stderr,
                )
                conn.execute("ROLLBACK")
                return 2
            if COLUMN in existing:
                print(f"注意：{TABLE}.{COLUMN} 已存在（可能经 upgrade_v103 一并建出），跳过 ALTER。")
            else:
                conn.execute(ALTER_SQL)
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
    print(f"新增列：{TABLE}.{COLUMN}（JSON 数组，默认 '[]'）")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="隔离库 v103 → v104 升级（只加 blocked_refs 一列）")
    parser.add_argument("db_path", help="隔离测试库路径（不要指向线上库）")
    args = parser.parse_args()
    raise SystemExit(upgrade(Path(args.db_path).expanduser().resolve()))


if __name__ == "__main__":
    main()
