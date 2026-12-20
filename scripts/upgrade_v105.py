#!/usr/bin/env python3
"""把 **v104 的隔离测试库** 升到 v105：主题摘要与候选综合的六张表，另给 ``daily_topics`` 加三列。

这一版新增的是第二步的结构（摘要头 / 版本 / 来源 / 处理结果 / 综合运行 / 轮次成员），
外加三个"综合受阻"标记列（何时受阻、为什么受阻、何时被人工恢复）。没有删列、
没有改列类型、没有回填数据。

为什么仍然单独一个脚本、不塞进 ``init_db``：

``init_db`` 的承诺是"打开库不会改结构"——见到版本不符就明确拒绝。这条承诺一旦
被"顺便升一下"打破，就再也没法回答"这个库到底被谁改过"。升级必须是**显式、
有人按下去**的动作。

做四件事：
1. 核验来源版本是 104（其它一律拒绝，不动手）；已是 105 直接返回；
2. 给 ``daily_topics`` 加 ``synthesis_blocked_at`` / ``synthesis_blocked_reason`` /
   ``synthesis_resumed_at``（已存在就跳过，逐列判断，不重复 ALTER）；
3. 按与 ``schema.sql`` 一致的 DDL 建六张表（``IF NOT EXISTS``，已存在则不动）；
4. 把 ``meta.schema_version`` 改成 105。

幂等：重复执行只会打印"无需升级"。失败整笔回滚，不留半截结构。

用法（只指向隔离库，别指线上）：:

    backend/.venv/bin/python scripts/upgrade_v105.py /opt/Aevora-trial/data/aevora.db

升级前请先备份库文件（含 -wal / -shm）。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

SOURCE_VERSION = "104"
TARGET_VERSION = "105"
TOPIC_TABLE = "daily_topics"
TOPIC_COLUMNS = {
    # 与 schema.sql 的定义一致：可空，NULL = 正常。
    "synthesis_blocked_at": "TEXT",
    "synthesis_blocked_reason": "TEXT",
    "synthesis_resumed_at": "TEXT",
}

# 与 schema.sql 的 v105 段落逐字对齐。升级脚本必须自包含：不能去解析 schema.sql，
# 否则"基线长什么样"会变成两处维护的同一个事实。
DDL = """
CREATE TABLE IF NOT EXISTS daily_topic_digests (
    id                  TEXT PRIMARY KEY,
    persona_id          TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    topic_id            TEXT NOT NULL UNIQUE REFERENCES daily_topics (id) ON DELETE RESTRICT,
    current_revision_id TEXT,
    status              TEXT NOT NULL DEFAULT 'ok'
                        CHECK (status IN ('ok', 'needs_recheck')),
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS daily_topic_digest_revisions (
    id              TEXT PRIMARY KEY,
    digest_id       TEXT NOT NULL REFERENCES daily_topic_digests (id) ON DELETE RESTRICT,
    persona_id      TEXT NOT NULL,
    topic_id        TEXT NOT NULL,
    revision_no     INTEGER NOT NULL CHECK (revision_no >= 1),
    title           TEXT NOT NULL,
    relative_path   TEXT NOT NULL UNIQUE,
    sha256          TEXT NOT NULL CHECK (length(sha256) = 64),
    body_chars      INTEGER NOT NULL CHECK (body_chars >= 0),
    state           TEXT NOT NULL DEFAULT 'current'
                    CHECK (state IN ('current', 'superseded')),
    model_role      TEXT NOT NULL DEFAULT 'topic_digest',
    prompt_version  TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL,
    UNIQUE (digest_id, revision_no)
);

CREATE INDEX IF NOT EXISTS idx_daily_topic_digest_revisions_topic
    ON daily_topic_digest_revisions (persona_id, topic_id, created_at DESC);

CREATE TABLE IF NOT EXISTS daily_topic_digest_sources (
    id                   TEXT PRIMARY KEY,
    revision_id          TEXT NOT NULL
                         REFERENCES daily_topic_digest_revisions (id) ON DELETE RESTRICT,
    persona_id           TEXT NOT NULL,
    topic_id             TEXT NOT NULL,
    material_id          TEXT NOT NULL REFERENCES daily_material_pool (id) ON DELETE RESTRICT,
    material_revision_id TEXT NOT NULL,
    judgement_id         TEXT NOT NULL
                         REFERENCES daily_material_judgements (id) ON DELETE RESTRICT,
    disposition_id       TEXT,
    cited_paragraphs     TEXT NOT NULL,
    created_at           TEXT NOT NULL,
    UNIQUE (revision_id, material_id),
    CHECK (json_valid(cited_paragraphs))
);

CREATE TABLE IF NOT EXISTS daily_material_dispositions (
    id                   TEXT PRIMARY KEY,
    persona_id           TEXT NOT NULL,
    material_id          TEXT NOT NULL REFERENCES daily_material_pool (id) ON DELETE RESTRICT,
    topic_id             TEXT NOT NULL REFERENCES daily_topics (id) ON DELETE RESTRICT,
    topic_round_no       INTEGER NOT NULL CHECK (topic_round_no >= 1),
    judgement_id         TEXT NOT NULL
                         REFERENCES daily_material_judgements (id) ON DELETE RESTRICT,
    judgement_paragraphs TEXT NOT NULL,
    attempt_no           INTEGER NOT NULL DEFAULT 1 CHECK (attempt_no >= 1),
    is_current           INTEGER NOT NULL DEFAULT 1 CHECK (is_current IN (0, 1)),
    outcome              TEXT NOT NULL
                         CHECK (outcome IN ('absorbed', 'synthesized', 'considered',
                                            'no_change', 'released_expired', 'rejected')),
    digest_revision_id   TEXT
                         REFERENCES daily_topic_digest_revisions (id) ON DELETE RESTRICT,
    reason               TEXT NOT NULL DEFAULT '',
    closed_at            TEXT NOT NULL,
    UNIQUE (material_id, topic_id, topic_round_no, attempt_no),
    CHECK (json_valid(judgement_paragraphs))
);

CREATE INDEX IF NOT EXISTS idx_daily_material_dispositions_topic
    ON daily_material_dispositions (persona_id, topic_id, topic_round_no, outcome);

CREATE TABLE IF NOT EXISTS daily_topic_synthesis_runs (
    id                   TEXT PRIMARY KEY,
    persona_id           TEXT NOT NULL,
    topic_id             TEXT NOT NULL REFERENCES daily_topics (id) ON DELETE RESTRICT,
    round_no             INTEGER NOT NULL CHECK (round_no >= 1),
    attempt_no           INTEGER NOT NULL CHECK (attempt_no >= 1),
    trigger              TEXT NOT NULL DEFAULT 'threshold'
                         CHECK (trigger IN ('threshold', 'retry', 'manual')),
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
    artifact_decision    TEXT CHECK (artifact_decision IN ('CREATE', 'DECLINE')),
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

CREATE UNIQUE INDEX IF NOT EXISTS uq_daily_topic_synthesis_active
    ON daily_topic_synthesis_runs (topic_id)
    WHERE status IN ('running', 'artifact_ready');

CREATE TABLE IF NOT EXISTS daily_topic_round_materials (
    id           TEXT PRIMARY KEY,
    persona_id   TEXT NOT NULL,
    topic_id     TEXT NOT NULL REFERENCES daily_topics (id) ON DELETE RESTRICT,
    round_no     INTEGER NOT NULL CHECK (round_no >= 1),
    material_id  TEXT NOT NULL REFERENCES daily_material_pool (id) ON DELETE RESTRICT,
    judgement_id TEXT NOT NULL
                 REFERENCES daily_material_judgements (id) ON DELETE RESTRICT,
    added_at     TEXT NOT NULL,
    UNIQUE (topic_id, round_no, material_id)
);

CREATE INDEX IF NOT EXISTS idx_daily_topic_round_materials_round
    ON daily_topic_round_materials (topic_id, round_no, added_at);
"""

EXPECTED_TABLES = (
    "daily_topic_digests",
    "daily_topic_digest_revisions",
    "daily_topic_digest_sources",
    "daily_material_dispositions",
    "daily_topic_synthesis_runs",
    "daily_topic_round_materials",
)


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {str(row["name"]) for row in conn.execute(f"PRAGMA table_info({table})")}
    except sqlite3.OperationalError:
        return set()


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {
        str(row["name"]) for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }


def upgrade(db_path: Path) -> int:
    if not db_path.exists() or db_path.stat().st_size == 0:
        print(f"库文件不存在或为空：{db_path}", file=sys.stderr)
        print("新库请直接用 init-db（空库按基线建表），本脚本只负责 v104 → v105。", file=sys.stderr)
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
            existing_columns = _columns(conn, TOPIC_TABLE)
            if not existing_columns:
                print(
                    f"找不到表 {TOPIC_TABLE}；这个库不像 v{SOURCE_VERSION} 的基线，"
                    "拒绝动手。",
                    file=sys.stderr,
                )
                conn.execute("ROLLBACK")
                return 2
            added = []
            for column, column_type in TOPIC_COLUMNS.items():
                if column in existing_columns:
                    print(f"注意：{TOPIC_TABLE}.{column} 已存在，跳过 ALTER。")
                    continue
                conn.execute(f"ALTER TABLE {TOPIC_TABLE} ADD COLUMN {column} {column_type}")
                added.append(column)

            # 逐条 execute，不用 executescript：后者会隐式 COMMIT，
            # 建到一半失败就留下半截结构，回滚也回不了。
            for statement in (part.strip() for part in DDL.split(";")):
                if statement:
                    conn.execute(statement)

            missing = [name for name in EXPECTED_TABLES if name not in _tables(conn)]
            if missing:
                raise RuntimeError(f"建表后仍缺：{missing}")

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
    print(f"{TOPIC_TABLE} 新增列：{added or '（已存在，跳过）'}")
    print(f"新增表：{', '.join(EXPECTED_TABLES)}")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(
        description="隔离库 v104 → v105 升级（摘要与候选综合六张表 + topics 三列）"
    )
    parser.add_argument("db_path", help="隔离测试库路径（不要指向线上库）")
    args = parser.parse_args()
    raise SystemExit(upgrade(Path(args.db_path).expanduser().resolve()))


if __name__ == "__main__":
    main()
