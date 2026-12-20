#!/usr/bin/env python3
"""Explicit v131 -> v132: 夜间巩固 run 恢复熔断计数器。

给 ``daily_nightly_runs`` 加一列：

``fail_count`` —— 同一 run 连续自动恢复（_recover_unfinished）失败的次数。
累计到 MAX_RESUME_FAILURES(3) 触发熔断：run 标记 failed（终态），不再自动续跑；
恢复成功则清零。此前该循环失败只会无限重试（线上实例：同一 run 每 5 分钟
重试一次、烧掉 69 次模型调用），本列是熔断的持久化依据。

纯加列：无回填、无重建、不碰任何现有行；无 CHECK 取值变更，无需重建表。
升级运行中的实例前先停写入方并确认备份一致。
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sqlite3

SOURCE_VERSION = "131"
TARGET_VERSION = "132"

ACTIVE_GUARDS = (
    ('jobs', "status IN ('leased','running')"),
    ('daily_turns', "status='pending'"),
    ('daily_turn_attempts', "status='running'"),
    ('daily_distillations', "status='running'"),
    ('daily_material_pool', "state='judging'"),
    ('daily_topic_synthesis_runs', "status IN ('running','synthesizing')"),
    ('daily_reflection_reviews', "status='running'"),
    ('daily_cognition_review_runs', "status IN ('running','synthesizing')"),
    ('daily_nightly_runs', "status IN ('planning','executing')"),
    ('daily_recall_index_jobs', "status IN ('leased','running')"),
)


def upgrade(db_path: Path) -> None:
    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=rw", uri=True, isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if not row or row[0] not in {SOURCE_VERSION, TARGET_VERSION}:
            raise RuntimeError("仅支持 v131 -> v132，不允许跳版")
        for table, condition in ACTIVE_GUARDS:
            try:
                busy = conn.execute(f"SELECT 1 FROM {table} WHERE {condition} LIMIT 1").fetchone()
            except sqlite3.OperationalError:
                continue  # 老库可能没有这张表；没有就不算忙。
            if busy:
                raise RuntimeError("存在活动处理，请结清并停服务后迁移：" + table)
        if row[0] == SOURCE_VERSION:
            conn.execute(
                "ALTER TABLE daily_nightly_runs ADD COLUMN fail_count "
                "INTEGER NOT NULL DEFAULT 0 CHECK (fail_count >= 0)"
            )
        columns = {r[1] for r in conn.execute("PRAGMA table_info(daily_nightly_runs)")}
        if "fail_count" not in columns:
            raise RuntimeError("v132 校验失败：daily_nightly_runs 缺 fail_count 列")
        # CHECK 必须真的生效（表非空时用现有行试探 fail_count >= 0）。
        probe = conn.execute("SELECT id FROM daily_nightly_runs LIMIT 1").fetchone()
        if probe is not None:
            try:
                conn.execute("UPDATE daily_nightly_runs SET fail_count=-1 WHERE id=?", (probe[0],))
            except sqlite3.IntegrityError:
                pass
            else:
                raise RuntimeError("v132 校验失败：fail_count CHECK 约束未生效")
        if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("v132 校验失败：integrity_check 未通过")
        if conn.execute("PRAGMA foreign_key_check").fetchall():
            raise RuntimeError("v132 校验失败：外键检查未通过")
        conn.execute(
            "INSERT INTO meta (key, value, updated_at) VALUES ('schema_version', '132', datetime('now')) "
            "ON CONFLICT (key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at"
        )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Aevora v131 -> v132 显式迁移")
    parser.add_argument("db_path", type=Path, help="aevora.db 路径")
    args = parser.parse_args()
    upgrade(args.db_path)
    print(f"migrated {args.db_path} -> schema v132")


if __name__ == "__main__":
    main()
