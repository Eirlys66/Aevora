#!/usr/bin/env python3
"""把 **v102 的隔离测试库** 升到 v103（只新增主题材料池三张表）。

为什么升级要单独一个脚本，而不是塞进 ``init_db``：

``init_db`` 的承诺是"打开库不会改结构"——见到版本不符就明确拒绝。这条承诺
一旦被"顺便升一下"打破，就再也没法回答"这个库到底被谁改过"。所以升级必须是
一次**显式、有人按下去**的动作。

这个脚本只做三件事：
1. 核验来源版本正好是 102（其它版本一律拒绝，不动手）；
2. 执行 ``schema.sql`` 里 v103 那一段 DDL（与建库共用同一份定义，不维护第二份）；
3. 把 ``meta.schema_version`` 改成 103。

幂等：已经是 103 就直接返回，不重复执行。失败整笔回滚，不留半张表。

用法（只指向隔离库，别指线上）：:

    backend/.venv/bin/python scripts/upgrade_v103.py /opt/Aevora-trial/data/aevora.db

升级前请先备份库文件（含 -wal / -shm）。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
BACKEND = REPO / "backend"
sys.path.insert(0, str(BACKEND))

SCHEMA_PATH = BACKEND / "app" / "schema.sql"
SOURCE_VERSION = "102"
TARGET_VERSION = "103"
# schema.sql 里 v103 那一段的段落标记；用它切出"只属于这次升级"的 DDL。
SECTION_MARKER = "主题材料池（v103"
EXPECTED_TABLES = ("daily_topics", "daily_material_pool", "daily_material_judgements")


def _section_ddl() -> str:
    text = SCHEMA_PATH.read_text(encoding="utf-8")
    index = text.find(SECTION_MARKER)
    if index < 0:
        raise SystemExit(f"schema.sql 里找不到 v103 段落标记「{SECTION_MARKER}」；拒绝猜测要建什么表")
    # 往回退到该段落的注释分隔行，避免把上一段末尾的空白/注释带进来。
    start = text.rfind("-- ═", 0, index)
    if start < 0:
        start = index
    return text[start:]


def upgrade(db_path: Path) -> int:
    if not db_path.exists() or db_path.stat().st_size == 0:
        print(f"库文件不存在或为空：{db_path}", file=sys.stderr)
        print("新库请直接用 init-db（空库按基线建表），本脚本只负责 v102 → v103。", file=sys.stderr)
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

        ddl = _section_ddl()
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = {
                str(r["name"]) for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            before = [name for name in EXPECTED_TABLES if name in existing]
            if before:
                # 表已存在但版本还是 102：说明上一次升级中途失败过，或有人手工建过。
                # 用 IF NOT EXISTS 继续是安全的（DDL 全是 CREATE IF NOT EXISTS），
                # 但要说清楚发生了什么，别让人以为"一切正常"。
                print(f"注意：这些表已存在，将按 IF NOT EXISTS 跳过创建：{before}")
            for statement in _split_statements(ddl):
                conn.execute(statement)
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
    print("新增表：" + "、".join(EXPECTED_TABLES))
    return 0


def _split_statements(ddl: str) -> list[str]:
    """按分号切语句。DDL 里没有触发器/字符串内含分号的情况，切法够用；
    真出现的话宁可这里报错，也不要让半条语句被执行。"""
    statements: list[str] = []
    buffer: list[str] = []
    for line in ddl.splitlines():
        stripped = line.strip()
        if stripped.startswith("--") or not stripped:
            continue
        buffer.append(line)
        if stripped.endswith(";"):
            statements.append("\n".join(buffer))
            buffer = []
    if buffer:
        raise SystemExit("v103 DDL 里最后一条语句没有以分号结尾；拒绝执行")
    return statements


def main() -> None:
    parser = argparse.ArgumentParser(description="隔离库 v102 → v103 升级（只新增材料池三张表）")
    parser.add_argument("db_path", help="隔离测试库路径（不要指向线上库）")
    args = parser.parse_args()
    raise SystemExit(upgrade(Path(args.db_path).expanduser().resolve()))


if __name__ == "__main__":
    main()
