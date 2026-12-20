#!/usr/bin/env python3
"""把 **v106 的隔离测试库** 升到 v107：增量更新的结构。

这一版是第一次**重建**（不是只加表）：``daily_topic_synthesis_runs`` 与
``daily_topic_rounds`` 的 CHECK 把取值写死了，加一个取值只能重建表。所以脚本
比前几版危险，验证标准也换了——不再要求"与全新建库逐字零差异"，改看四件事：

1. **已有数据保全**：两张重建表的行数、主键集合，以及**原有列**的逐行指纹
   （sha256）与升级前一致；``input_snapshot`` / ``artifact_json`` 这类正文类字段
   只要被改写，指纹立刻对不上。
2. **结构与约束一致**：升级后能按新结构写入 ``kind='update'``、``UPDATE`` 决策、
   ``'updated'`` 关轮原因，且旧的非法取值仍被拒。
3. **失败回滚**：中途任何一步抛错，整笔回滚，库仍是 v106，不留下 ``__v107``
   半截表。
4. **重复执行幂等**：第二次执行打印"无需升级"，行数与指纹不变。

做的事：
* 重建 ``daily_topic_synthesis_runs``：加 ``kind``（create/update）、
  ``base_revision_id``；``trigger`` 加 ``update_threshold`` / ``update_timeout``；
  ``artifact_decision`` 加 ``UPDATE`` / ``NO_CHANGE``；
* 重建 ``daily_topic_rounds``：加 ``kind``（candidate/update）；
  ``close_reason`` 加 ``updated`` / ``no_change``；补"一个主题至多一个未关闭
  更新轮"的部分唯一索引；
* 新建覆盖检查两张表（本批只建不写，留给下一批）；
* ``daily_topic_digest_sources`` 加 ``carried_from_revision_id``（可空）。

顺序与事务：``PRAGMA foreign_keys=OFF`` 必须在事务**外**执行（事务内改不动），
之后 ``BEGIN IMMEDIATE`` 里逐条 execute（不用 executescript，它会隐式提交），
提交前跑一次 ``PRAGMA foreign_key_check``，最后恢复外键开关。

用法（只指向隔离库，别指线上）::

    backend/.venv/bin/python scripts/upgrade_v107.py /opt/Aevora-trial/data/aevora.db

升级前请先备份库文件（含 -wal / -shm）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from pathlib import Path

SOURCE_VERSION = "106"
TARGET_VERSION = "107"

# 与 schema.sql 的 v107 段落逐字对齐。升级脚本必须自包含：不能去解析
# schema.sql，否则"基线长什么样"会变成两处维护的同一个事实。
RUNS_DDL = """
CREATE TABLE daily_topic_synthesis_runs__v107 (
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
                         CHECK (status IN ('running', 'artifact_ready', 'published',
                                           'declined', 'failed', 'aborted',
                                           'expired_pending', 'discarded')),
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
    started_at           TEXT NOT NULL,
    finished_at          TEXT,
    UNIQUE (topic_id, round_no, attempt_no),
    CHECK (json_valid(input_snapshot)),
    CHECK (artifact_json IS NULL OR json_valid(artifact_json))
);
"""

ROUNDS_DDL = """
CREATE TABLE daily_topic_rounds__v107 (
    id            TEXT PRIMARY KEY,
    persona_id    TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    topic_id      TEXT NOT NULL REFERENCES daily_topics (id) ON DELETE RESTRICT,
    round_no      INTEGER NOT NULL CHECK (round_no >= 1),
    kind          TEXT NOT NULL DEFAULT 'candidate'
                  CHECK (kind IN ('candidate', 'update')),
    started_at    TEXT NOT NULL,
    expires_at    TEXT NOT NULL,
    closed_at     TEXT,
    close_reason  TEXT CHECK (close_reason IN ('published', 'released_expired',
                                              'declined', 'reopened_manually',
                                              'new_material_after_archive',
                                              'updated', 'no_change')),
    close_detail  TEXT NOT NULL DEFAULT '',
    member_count  INTEGER NOT NULL DEFAULT 0 CHECK (member_count >= 0),
    opened_op_id  TEXT,
    closed_op_id  TEXT,
    UNIQUE (topic_id, round_no)
);
"""

COVERAGE_DDL = """
CREATE TABLE IF NOT EXISTS daily_topic_coverage_checks (
    id               TEXT PRIMARY KEY,
    persona_id       TEXT NOT NULL,
    topic_id         TEXT NOT NULL REFERENCES daily_topics (id) ON DELETE RESTRICT,
    run_id           TEXT NOT NULL
                     REFERENCES daily_topic_synthesis_runs (id) ON DELETE RESTRICT,
    base_revision_id TEXT NOT NULL
                     REFERENCES daily_topic_digest_revisions (id) ON DELETE RESTRICT,
    base_sha256      TEXT NOT NULL CHECK (length(base_sha256) = 64),
    model_role       TEXT NOT NULL DEFAULT 'material_judge',
    model_name       TEXT NOT NULL DEFAULT '',
    prompt_version   TEXT NOT NULL DEFAULT '',
    input_digest     TEXT NOT NULL CHECK (length(input_digest) = 64),
    item_count       INTEGER NOT NULL DEFAULT 0 CHECK (item_count >= 0),
    covered_count    INTEGER NOT NULL DEFAULT 0 CHECK (covered_count >= 0),
    created_at       TEXT NOT NULL,
    UNIQUE (run_id, input_digest)
);

CREATE INDEX IF NOT EXISTS idx_daily_topic_coverage_checks_topic
    ON daily_topic_coverage_checks (topic_id, created_at DESC);

CREATE TABLE IF NOT EXISTS daily_topic_coverage_items (
    id                 TEXT PRIMARY KEY,
    check_id           TEXT NOT NULL
                       REFERENCES daily_topic_coverage_checks (id) ON DELETE RESTRICT,
    material_id        TEXT NOT NULL
                       REFERENCES daily_material_pool (id) ON DELETE RESTRICT,
    revision_id        TEXT NOT NULL,
    judgement_id       TEXT NOT NULL
                       REFERENCES daily_material_judgements (id) ON DELETE RESTRICT,
    verdict            TEXT NOT NULL CHECK (verdict IN ('covered', 'new', 'unclear')),
    basis              TEXT NOT NULL DEFAULT '',
    cited_paragraphs   TEXT NOT NULL DEFAULT '[]',
    reason             TEXT NOT NULL DEFAULT '',
    created_at         TEXT NOT NULL,
    UNIQUE (check_id, material_id),
    CHECK (json_valid(cited_paragraphs))
);

CREATE INDEX IF NOT EXISTS idx_daily_topic_coverage_items_material
    ON daily_topic_coverage_items (material_id, created_at DESC);
"""

# 两张重建表**在 v106 时的列**：只搬这些。新加的列靠 DEFAULT 填，不在这里补造。
RUNS_OLD_COLUMNS = (
    "id", "persona_id", "topic_id", "round_no", "attempt_no", "trigger",
    "input_digest", "input_snapshot", "material_count", "input_chars",
    "model_role", "model_name", "prompt_version", "status", "token",
    "lease_until", "artifact_decision", "artifact_json", "artifact_body",
    "artifact_revision_id", "artifact_path", "artifact_sha256", "artifact_chars",
    "result_digest_revision_id", "error", "reason", "started_at", "finished_at",
)
ROUNDS_OLD_COLUMNS = (
    "id", "persona_id", "topic_id", "round_no", "started_at", "expires_at",
    "closed_at", "close_reason", "close_detail", "member_count",
    "opened_op_id", "closed_op_id",
)

ACTIVE_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS uq_daily_topic_synthesis_active
    ON daily_topic_synthesis_runs (topic_id)
    WHERE status IN ('running', 'artifact_ready');
"""

ROUNDS_INDEXES = """
CREATE INDEX IF NOT EXISTS idx_daily_topic_rounds_topic
    ON daily_topic_rounds (persona_id, topic_id, round_no DESC);

CREATE UNIQUE INDEX IF NOT EXISTS uq_daily_topic_rounds_open_update
    ON daily_topic_rounds (topic_id)
    WHERE kind = 'update' AND closed_at IS NULL;
"""

EXPECTED_TABLES = (
    "daily_topic_coverage_checks",
    "daily_topic_coverage_items",
)


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {
        str(row[0]) for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")]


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
        print("新库请直接用 init-db（空库按基线建表），本脚本只负责 v106 → v107。",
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

        missing = [name for name in ("daily_topic_synthesis_runs", "daily_topic_rounds",
                                     "daily_topic_digest_sources")
                   if name not in _tables(conn)]
        if missing:
            print(f"来源库缺表：{missing}；不是完整的 v106，拒绝升级。", file=sys.stderr)
            return 2
        if "carried_from_revision_id" in _columns(conn, "daily_topic_digest_sources"):
            print("daily_topic_digest_sources 已经有 carried_from_revision_id，"
                  "但版本号还是 v106；结构已被改过，拒绝动手。", file=sys.stderr)
            return 2

        runs_before = _count(conn, "daily_topic_synthesis_runs")
        rounds_before = _count(conn, "daily_topic_rounds")
        runs_print = _fingerprint(conn, "daily_topic_synthesis_runs", RUNS_OLD_COLUMNS)
        rounds_print = _fingerprint(conn, "daily_topic_rounds", ROUNDS_OLD_COLUMNS)

        # 必须在事务外：SQLite 在事务内改不动 foreign_keys。
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("BEGIN IMMEDIATE")
        try:
            _rebuild_runs(conn, runs_before, runs_print)
            _check_failure(_fail_after, "runs")
            _rebuild_rounds(conn, rounds_before, rounds_print)
            _check_failure(_fail_after, "rounds")

            conn.execute(
                "ALTER TABLE daily_topic_digest_sources "
                "ADD COLUMN carried_from_revision_id TEXT "
                "REFERENCES daily_topic_digest_revisions (id) ON DELETE RESTRICT"
            )
            _check_failure(_fail_after, "sources")

            for statement in (part.strip() for part in COVERAGE_DDL.split(";")):
                if statement:
                    conn.execute(statement)
            _check_failure(_fail_after, "coverage")

            absent = [name for name in EXPECTED_TABLES if name not in _tables(conn)]
            if absent:
                raise RuntimeError(f"建表后仍缺：{absent}")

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
    print("重建表：daily_topic_synthesis_runs、daily_topic_rounds（原有列指纹已核对）")
    print(f"新增表：{', '.join(EXPECTED_TABLES)}；新增列：daily_topic_digest_sources.carried_from_revision_id")
    return 0


def _check_failure(_fail_after: str | None, step: str) -> None:
    if _fail_after == step:
        raise RuntimeError(f"迁移测试注入的失败：{step}")


def _rebuild_runs(conn: sqlite3.Connection, rows_before: int, print_before: str) -> None:
    conn.execute(RUNS_DDL)
    columns = ", ".join(RUNS_OLD_COLUMNS)
    conn.execute(
        f"INSERT INTO daily_topic_synthesis_runs__v107 ({columns}) "
        f"SELECT {columns} FROM daily_topic_synthesis_runs"
    )
    conn.execute("DROP TABLE daily_topic_synthesis_runs")
    conn.execute(
        "ALTER TABLE daily_topic_synthesis_runs__v107 RENAME TO daily_topic_synthesis_runs"
    )
    conn.execute(ACTIVE_INDEX)
    if _count(conn, "daily_topic_synthesis_runs") != rows_before:
        raise RuntimeError("重建 synthesis_runs 后行数不一致")
    if _fingerprint(conn, "daily_topic_synthesis_runs", RUNS_OLD_COLUMNS) != print_before:
        raise RuntimeError("重建 synthesis_runs 后原有列指纹不一致（数据被改写）")


def _rebuild_rounds(conn: sqlite3.Connection, rows_before: int, print_before: str) -> None:
    conn.execute(ROUNDS_DDL)
    columns = ", ".join(ROUNDS_OLD_COLUMNS)
    conn.execute(
        f"INSERT INTO daily_topic_rounds__v107 ({columns}) "
        f"SELECT {columns} FROM daily_topic_rounds"
    )
    conn.execute("DROP TABLE daily_topic_rounds")
    conn.execute("ALTER TABLE daily_topic_rounds__v107 RENAME TO daily_topic_rounds")
    for statement in (part.strip() for part in ROUNDS_INDEXES.split(";")):
        if statement:
            conn.execute(statement)
    if _count(conn, "daily_topic_rounds") != rows_before:
        raise RuntimeError("重建 topic_rounds 后行数不一致")
    if _fingerprint(conn, "daily_topic_rounds", ROUNDS_OLD_COLUMNS) != print_before:
        raise RuntimeError("重建 topic_rounds 后原有列指纹不一致（数据被改写）")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="隔离库 v106 → v107 升级（增量更新结构：两张表重建 + 覆盖检查表）"
    )
    parser.add_argument("db_path", help="隔离测试库路径（不要指向线上库）")
    args = parser.parse_args()
    raise SystemExit(upgrade(Path(args.db_path).expanduser().resolve()))


if __name__ == "__main__":
    main()
