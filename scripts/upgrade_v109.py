#!/usr/bin/env python3
"""把 **v108 的隔离测试库** 升到 v109：综合阶段的运行状态与失败计数。

这一版又只重建一张表 ``daily_topic_synthesis_runs``，原因还是 SQLite 改不了 CHECK：

* ``status`` 要能收 ``synthesizing``——覆盖证据核过、正在调大模型的那一段。
  它与 ``coverage_ready`` 必须分开：``coverage_ready`` 是"活还在，等人接"，
  ``synthesizing`` 是"有人正在花大模型的钱"。混成一个状态就分不清
  "该重试"还是"该等"，也会让"同一份证据被两个进程同时综合"看不出来。
* 加 ``synthesis_attempts``：综合失败（模型没写出可用正文）单独数，不跟
  ``coverage_attempts`` 混。两件事的额度互相消耗，就会出现"覆盖抖了两次，
  综合只剩一次机会"这种没人能解释的账。
* ``uq_daily_topic_synthesis_active`` 的 WHERE 带上 ``synthesizing``：
  正在调大模型的那一份，同样占"这个主题同一时间只有一个活任务"的名额。

验证标准与 v107 / v108 一致（不比对 DDL 文本）：**数据保全 / 结构约束一致 /
失败回滚 / 重复执行幂等**。数据保全比的是"v108 全部列"的逐行指纹——新增的
``synthesis_attempts`` 不在指纹里，它靠 DEFAULT 0 填，不补造历史。

顺序与事务：``PRAGMA foreign_keys=OFF`` 必须在事务**外**（事务内改不动），之后
``BEGIN IMMEDIATE`` 里逐条 execute（不用 executescript，它会隐式提交），提交前跑
``PRAGMA foreign_key_check``，最后恢复外键开关。

用法（只指向隔离库，别指线上）::

    /opt/Aevora/backend/.venv/bin/python scripts/upgrade_v109.py /opt/Aevora-update-demo/data/aevora.db

升级前请先备份库文件（含 -wal / -shm）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from pathlib import Path

SOURCE_VERSION = "108"
TARGET_VERSION = "109"

# 与 schema.sql 的 v109 段落逐字对齐。升级脚本必须自包含：不能去解析
# schema.sql，否则"基线长什么样"会变成两处维护的同一个事实。
RUNS_DDL = """
CREATE TABLE daily_topic_synthesis_runs__v109 (
    id                   TEXT PRIMARY KEY,
    persona_id           TEXT NOT NULL,
    topic_id             TEXT NOT NULL REFERENCES daily_topics (id) ON DELETE RESTRICT,
    round_no             INTEGER NOT NULL CHECK (round_no >= 1),
    attempt_no           INTEGER NOT NULL CHECK (attempt_no >= 1),
    kind                 TEXT NOT NULL DEFAULT 'create'
                         CHECK (kind IN ('create', 'update')),
    trigger              TEXT NOT NULL DEFAULT 'threshold'
                         CHECK (trigger IN ('threshold', 'retry', 'manual',
                                            'update_threshold', 'update_timeout')),
    base_revision_id     TEXT,
    input_digest         TEXT NOT NULL CHECK (length(input_digest) = 64),
    input_snapshot       TEXT NOT NULL,
    material_count       INTEGER NOT NULL DEFAULT 0 CHECK (material_count >= 0),
    input_chars          INTEGER NOT NULL DEFAULT 0 CHECK (input_chars >= 0),
    model_role           TEXT NOT NULL DEFAULT 'topic_digest',
    model_name           TEXT NOT NULL DEFAULT '',
    prompt_version       TEXT NOT NULL DEFAULT '',
    status               TEXT NOT NULL DEFAULT 'running'
                         CHECK (status IN ('running', 'artifact_ready', 'coverage_ready',
                                           'synthesizing', 'published', 'declined',
                                           'failed', 'aborted', 'expired_pending',
                                           'discarded')),
    token                TEXT NOT NULL,
    lease_until          TEXT NOT NULL,
    artifact_decision    TEXT
                         CHECK (artifact_decision IN ('CREATE', 'DECLINE',
                                                      'UPDATE', 'NO_CHANGE')),
    artifact_json        TEXT,
    artifact_body        TEXT,
    artifact_revision_id TEXT,
    artifact_path        TEXT,
    artifact_sha256      TEXT,
    artifact_chars       INTEGER,
    result_digest_revision_id TEXT,
    error                TEXT,
    reason               TEXT,
    coverage_attempts    INTEGER NOT NULL DEFAULT 0 CHECK (coverage_attempts >= 0),
    synthesis_attempts   INTEGER NOT NULL DEFAULT 0 CHECK (synthesis_attempts >= 0),
    started_at           TEXT NOT NULL,
    finished_at          TEXT,
    UNIQUE (topic_id, round_no, attempt_no),
    CHECK (json_valid(input_snapshot)),
    CHECK (artifact_json IS NULL OR json_valid(artifact_json))
);
"""

# v108 时这张表**已有的列**：只搬这些。``synthesis_attempts`` 靠 DEFAULT 填。
RUNS_OLD_COLUMNS = (
    "id", "persona_id", "topic_id", "round_no", "attempt_no", "kind", "trigger",
    "base_revision_id", "input_digest", "input_snapshot", "material_count",
    "input_chars", "model_role", "model_name", "prompt_version", "status", "token",
    "lease_until", "artifact_decision", "artifact_json", "artifact_body",
    "artifact_revision_id", "artifact_path", "artifact_sha256", "artifact_chars",
    "result_digest_revision_id", "error", "reason", "coverage_attempts",
    "started_at", "finished_at",
)

ACTIVE_INDEX_NAME = "uq_daily_topic_synthesis_active"
ACTIVE_INDEX = """
CREATE UNIQUE INDEX uq_daily_topic_synthesis_active
    ON daily_topic_synthesis_runs (topic_id)
    WHERE status IN ('running', 'artifact_ready', 'coverage_ready', 'synthesizing');
"""


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {
        str(row[0]) for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")]


def _index_sql(conn: sqlite3.Connection, name: str) -> str:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND name=?", (name,)
    ).fetchone()
    return str(row[0] or "") if row is not None else ""


def _fingerprint(conn: sqlite3.Connection, table: str, columns: tuple[str, ...]) -> str:
    """原有列的逐行指纹：行序按主键，值用 JSON 规范化，任何一个字符变了都对不上。"""
    select = ", ".join(columns)
    digest = hashlib.sha256()
    for row in conn.execute(f"SELECT {select} FROM {table} ORDER BY id"):
        digest.update(json.dumps(list(row), ensure_ascii=False, default=str).encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def _count(conn: sqlite3.Connection, table: str) -> int:
    return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def upgrade(db_path: Path, *, _fail_after: str | None = None) -> int:
    """执行迁移。``_fail_after`` 只给迁移测试注入失败用，生产不要传。"""
    if not db_path.exists() or db_path.stat().st_size == 0:
        print(f"库文件不存在或为空：{db_path}", file=sys.stderr)
        print("新库请直接用 init-db（空库按基线建表），本脚本只负责 v108 → v109。",
              file=sys.stderr)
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

        if "daily_topic_synthesis_runs" not in _tables(conn):
            print("来源库缺 daily_topic_synthesis_runs；不是完整的 v108，拒绝升级。",
                  file=sys.stderr)
            return 2
        if "synthesis_attempts" in _columns(conn, "daily_topic_synthesis_runs"):
            print("daily_topic_synthesis_runs 已经有 synthesis_attempts，但版本号还是 v108；"
                  "结构已被改过，拒绝动手。", file=sys.stderr)
            return 2
        missing = [name for name in RUNS_OLD_COLUMNS
                   if name not in _columns(conn, "daily_topic_synthesis_runs")]
        if missing:
            print(f"来源库的 runs 表缺列：{missing}；不是完整的 v108，拒绝升级。",
                  file=sys.stderr)
            return 2

        rows_before = _count(conn, "daily_topic_synthesis_runs")
        print_before = _fingerprint(conn, "daily_topic_synthesis_runs", RUNS_OLD_COLUMNS)
        index_before = _index_sql(conn, ACTIVE_INDEX_NAME)
        if "synthesizing" in index_before:
            print(f"{ACTIVE_INDEX_NAME} 已经带上 synthesizing，但版本号还是 v108；"
                  "索引已被改过，拒绝动手。", file=sys.stderr)
            return 2

        # 必须在事务外：SQLite 在事务内改不动 foreign_keys。
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("BEGIN IMMEDIATE")
        try:
            _rebuild_runs(conn, rows_before, print_before)
            _check_failure(_fail_after, "runs")
            _rebuild_index(conn)
            _check_failure(_fail_after, "index")

            violations = conn.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise RuntimeError(f"升级后外键校验失败：{[tuple(row) for row in violations][:5]}")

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
            conn.execute("PRAGMA foreign_keys = ON")
    finally:
        conn.close()

    print(f"已升级：v{SOURCE_VERSION} → v{TARGET_VERSION}")
    print("重建表：daily_topic_synthesis_runs（原有列指纹已核对，synthesis_attempts 默认 0）")
    print(f"重建索引：{ACTIVE_INDEX_NAME}（WHERE 加上 synthesizing）")
    return 0


def _check_failure(_fail_after: str | None, step: str) -> None:
    if _fail_after == step:
        raise RuntimeError(f"迁移测试注入的失败：{step}")


def _rebuild_runs(conn: sqlite3.Connection, rows_before: int, print_before: str) -> None:
    conn.execute(RUNS_DDL)
    columns = ", ".join(RUNS_OLD_COLUMNS)
    conn.execute(
        f"INSERT INTO daily_topic_synthesis_runs__v109 ({columns}) "
        f"SELECT {columns} FROM daily_topic_synthesis_runs"
    )
    conn.execute("DROP TABLE daily_topic_synthesis_runs")
    conn.execute(
        "ALTER TABLE daily_topic_synthesis_runs__v109 RENAME TO daily_topic_synthesis_runs"
    )
    if _count(conn, "daily_topic_synthesis_runs") != rows_before:
        raise RuntimeError("重建 synthesis_runs 后行数不一致")
    if _fingerprint(conn, "daily_topic_synthesis_runs", RUNS_OLD_COLUMNS) != print_before:
        raise RuntimeError("重建 synthesis_runs 后原有列指纹不一致（数据被改写）")


def _rebuild_index(conn: sqlite3.Connection) -> None:
    # DROP 再建：IF NOT EXISTS 见到同名旧索引不会更新它的 WHERE 条件。
    conn.execute(f"DROP INDEX IF EXISTS {ACTIVE_INDEX_NAME}")
    conn.execute(ACTIVE_INDEX)
    if "synthesizing" not in _index_sql(conn, ACTIVE_INDEX_NAME):
        raise RuntimeError(f"{ACTIVE_INDEX_NAME} 重建后条件不对")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="隔离库 v108 → v109 升级（runs 重建：synthesizing 与 synthesis_attempts）"
    )
    parser.add_argument("db_path", help="隔离测试库路径（不要指向线上库）")
    args = parser.parse_args()
    raise SystemExit(upgrade(Path(args.db_path).expanduser().resolve()))


if __name__ == "__main__":
    main()
