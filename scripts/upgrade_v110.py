#!/usr/bin/env python3
"""把 **v109 库** 升到 v110：召回底座的四张索引表（docs/26 §四）。

这一版是纯加法迁移：只 CREATE 四张新表与其索引，不重建、不改任何旧表的
列与约束。四张表全部是派生数据（段落索引 / 向量 / 任务 / 同轮预留状态），
权威数据（T1、摘要、材料池）一行不动——所以数据保全验证比 v107-v109 的
"重建表逐行指纹"简单得多：v109 全部用户表（排除 meta）逐行指纹不变即通过。

- ``daily_recall_index_jobs``         索引任务（指纹唯一，见 docs/26 §五）
- ``daily_recall_passages``           段落派生索引（代次 + 段号唯一）
- ``daily_recall_passage_embeddings`` 段落向量（passage_id + model 唯一）
- ``daily_recall_state``              同轮预留与观测（冷却策略已废弃，
                                      本表不再保存 cooldown）

顺序与事务：``PRAGMA foreign_keys=OFF`` 必须在事务**外**（事务内改不动），
之后 ``BEGIN IMMEDIATE`` 里逐条 execute（不用 executescript，它会隐式提交），
提交前跑 ``PRAGMA foreign_key_check``，最后恢复外键开关。重复执行幂等：
全部 DDL 带 IF NOT EXISTS，版本已达标直接退出。

用法（只指向隔离副本，别指线上；升级前先备份库文件含 -wal / -shm）::

    /opt/aevora/backend/.venv/bin/python scripts/upgrade_v110.py /tmp/some-v109-copy/data/aevora.db
"""

from __future__ import annotations

import argparse
import hashlib
import sqlite3
import sys
from pathlib import Path

SOURCE_VERSION = "109"
TARGET_VERSION = "110"

# 与 schema.sql 的 v110 段落逐字对齐。升级脚本必须自包含：不能去解析
# schema.sql，否则"基线长什么样"会变成两处维护的同一个事实。
V110_DDL = [
    """
    CREATE TABLE IF NOT EXISTS daily_recall_index_jobs (
        id                 TEXT PRIMARY KEY,
        persona_id         TEXT NOT NULL,
        source_kind        TEXT NOT NULL CHECK (source_kind IN ('batch', 'topic_digest')),
        entity_id          TEXT NOT NULL,
        target_revision_id TEXT NOT NULL,
        body_sha256        TEXT NOT NULL CHECK (length(body_sha256) = 64),
        parser_version     TEXT NOT NULL,
        embedding_model    TEXT NOT NULL DEFAULT '',
        generation         INTEGER NOT NULL CHECK (generation >= 1),
        status             TEXT NOT NULL DEFAULT 'pending'
                           CHECK (status IN ('pending', 'running', 'retry',
                                             'succeeded', 'superseded', 'failed')),
        attempts           INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
        next_retry_at      TEXT,
        lease_token        TEXT,
        lease_until        TEXT,
        last_error         TEXT NOT NULL DEFAULT '',
        created_at         TEXT NOT NULL,
        updated_at         TEXT NOT NULL,
        started_at         TEXT,
        finished_at        TEXT,
        UNIQUE (source_kind, entity_id, target_revision_id, body_sha256,
                parser_version, embedding_model)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_daily_recall_index_jobs_claim
        ON daily_recall_index_jobs (status, next_retry_at, created_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_daily_recall_index_jobs_entity
        ON daily_recall_index_jobs (persona_id, source_kind, entity_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS daily_recall_passages (
        id              TEXT PRIMARY KEY,
        persona_id      TEXT NOT NULL,
        source_kind     TEXT NOT NULL CHECK (source_kind IN ('batch', 'topic_digest')),
        memory_id       TEXT,
        topic_id        TEXT,
        digest_id       TEXT,
        entity_id       TEXT NOT NULL,
        revision_id     TEXT NOT NULL,
        paragraph_no    INTEGER NOT NULL CHECK (paragraph_no >= 1),
        char_start      INTEGER NOT NULL CHECK (char_start >= 0),
        char_end        INTEGER NOT NULL CHECK (char_end >= char_start),
        parser_version  TEXT NOT NULL,
        generation      INTEGER NOT NULL CHECK (generation >= 1),
        body_sha256     TEXT NOT NULL CHECK (length(body_sha256) = 64),
        passage_sha256  TEXT NOT NULL CHECK (length(passage_sha256) = 64),
        content         TEXT NOT NULL,
        state           TEXT NOT NULL DEFAULT 'active'
                        CHECK (state IN ('active', 'superseded')),
        created_at      TEXT NOT NULL,
        UNIQUE (revision_id, parser_version, generation, paragraph_no),
        CHECK ((source_kind = 'batch' AND memory_id IS NOT NULL
                AND topic_id IS NULL AND digest_id IS NULL)
            OR (source_kind = 'topic_digest' AND topic_id IS NOT NULL
                AND digest_id IS NOT NULL AND memory_id IS NULL))
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_daily_recall_passages_entity
        ON daily_recall_passages (persona_id, source_kind, entity_id, state)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_daily_recall_passages_passage_sha
        ON daily_recall_passages (passage_sha256)
    """,
    """
    CREATE TABLE IF NOT EXISTS daily_recall_passage_embeddings (
        passage_id      TEXT NOT NULL
                        REFERENCES daily_recall_passages (id) ON DELETE RESTRICT,
        model           TEXT NOT NULL,
        dimensions      INTEGER NOT NULL CHECK (dimensions > 0),
        vector_json     TEXT NOT NULL CHECK (json_valid(vector_json)),
        passage_sha256  TEXT NOT NULL CHECK (length(passage_sha256) = 64),
        created_at      TEXT NOT NULL,
        PRIMARY KEY (passage_id, model)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS daily_recall_state (
        persona_id       TEXT NOT NULL,
        source_kind      TEXT NOT NULL CHECK (source_kind IN ('batch', 'topic_digest')),
        entity_id        TEXT NOT NULL,
        revision_id      TEXT NOT NULL,
        reserved_turn_id TEXT,
        reserved_until   TEXT,
        last_recalled_at TEXT,
        recall_count     INTEGER NOT NULL DEFAULT 0 CHECK (recall_count >= 0),
        updated_at       TEXT NOT NULL,
        PRIMARY KEY (persona_id, source_kind, entity_id),
        CHECK (reserved_until IS NULL OR reserved_turn_id IS NOT NULL)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_daily_recall_state_reservation
        ON daily_recall_state (persona_id, reserved_until)
        WHERE reserved_turn_id IS NOT NULL
    """,
]


def _user_tables(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' AND name<>'meta' ORDER BY name"
    ).fetchall()
    return [str(row[0]) for row in rows]


def _table_fingerprint(conn: sqlite3.Connection, table: str) -> str:
    """逐行指纹：行数 + 每行按列序拼接后的整体哈希。列结构变化会自然暴露。"""
    columns = [str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})")]
    if not columns:
        return "0:"
    count = int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    digest = hashlib.sha256()
    for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid"):
        digest.update(repr(tuple(row)).encode("utf-8"))
        digest.update(b"\x00")
    return f"{count}:{digest.hexdigest()}"


def _fingerprint_all(conn: sqlite3.Connection) -> dict[str, str]:
    return {table: _table_fingerprint(conn, table) for table in _user_tables(conn)}


def _schema_version(conn: sqlite3.Connection) -> str | None:
    row = conn.execute(
        "SELECT value FROM meta WHERE key='schema_version'"
    ).fetchone()
    return None if row is None else str(row[0])


def upgrade(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        version = _schema_version(conn)
        if version == TARGET_VERSION:
            print(f"库已是 v{TARGET_VERSION}，幂等退出（不做任何写入）。")
            return
        if version != SOURCE_VERSION:
            raise SystemExit(
                f"拒绝迁移：库版本是 {version}，本脚本只处理 v{SOURCE_VERSION}。"
            )
        before = _fingerprint_all(conn)

        conn.execute("BEGIN IMMEDIATE")
        try:
            for ddl in V110_DDL:
                conn.execute(ddl)
            conn.execute(
                "UPDATE meta SET value=?, updated_at=datetime('now') "
                "WHERE key='schema_version'",
                (TARGET_VERSION,),
            )
            violations = conn.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise SystemExit(f"外键检查失败：{violations[:5]}")
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

        after = _fingerprint_all(conn)
        # 只对比迁移前就存在的表：新表的出现是本次迁移的预期结果。
        drifted = [t for t in before if after.get(t) != before[t]]
        if drifted:
            raise SystemExit(f"数据保全校验失败：旧表指纹发生变化：{drifted}（请检查）。")
        if _schema_version(conn) != TARGET_VERSION:
            raise SystemExit("版本标记未写入。")
        print(f"v{SOURCE_VERSION} → v{TARGET_VERSION} 完成；"
              f"数据保全校验通过（{len(before)} 张表指纹一致）。")
    finally:
        try:
            conn.execute("PRAGMA foreign_keys=ON")
        except sqlite3.Error:
            pass
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("db_path", type=Path, help="v109 库文件（隔离副本）")
    args = parser.parse_args()
    if not args.db_path.is_file():
        raise SystemExit(f"库文件不存在：{args.db_path}")
    upgrade(args.db_path)


if __name__ == "__main__":
    main()
