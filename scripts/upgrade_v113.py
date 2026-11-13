#!/usr/bin/env python3
"""把 **v112 的隔离测试库** 升到 v113：月度整理的本轮名单表。

纯增量迁移，无表重建、不改任何既有列：

* ``daily_cognition_review_roster``：一轮整理开始时把当时全部活跃认知一次性
  落库，之后的分批只处理这份名单。整理期间新增的条目与本轮产物都不在名单上，
  留到下月——这样"整理期间新增"既不会混进本批，也不会被漏掉。

v112 及以前没有名单，历史轮次只能从 ``daily_cognition_review_items`` 还原，
服务层对那种库走时间边界兜底；本脚本不补写历史名单。

用法（只指向隔离库，别指线上）::

    /opt/aevora/backend/.venv/bin/python scripts/upgrade_v113.py <库路径>

升级前请先备份库文件（含 -wal / -shm）。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

SOURCE_VERSION = "112"
TARGET_VERSION = "113"

# 与 schema.sql 的 v113 段落逐字对齐（迁移脚本自包含，不解析 schema.sql）。
DDLS = (
    """
CREATE TABLE daily_cognition_review_roster (
    persona_id TEXT NOT NULL,
    month      TEXT NOT NULL CHECK (length(month) = 7),
    t3_id      TEXT NOT NULL,
    added_at   TEXT NOT NULL,
    PRIMARY KEY (persona_id, month, t3_id),
    FOREIGN KEY (persona_id) REFERENCES daily_personas (id) ON DELETE RESTRICT,
    FOREIGN KEY (t3_id, persona_id)
        REFERENCES daily_self_awareness (id, persona_id) ON DELETE RESTRICT
)
""",
)

NEW_TABLES = ("daily_cognition_review_roster",)


def _row_counts(conn: sqlite3.Connection) -> dict[str, int]:
    names = [
        str(row[0]) for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    ]
    return {name: int(conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]) for name in names}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("db_path", type=Path, help="v112 SQLite 库文件路径")
    args = parser.parse_args()
    path: Path = args.db_path

    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()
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
            for ddl in DDLS:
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
        for name in NEW_TABLES:
            if after.get(name, -1) != 0:
                raise RuntimeError(f"新表 {name} 迁移后应为空，实际 {after.get(name)} 行")
        print(f"已升到 v{TARGET_VERSION}；表 {len(after)} 张全部保全。")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
