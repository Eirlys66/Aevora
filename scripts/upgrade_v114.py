#!/usr/bin/env python3
"""把 v113 库升到 v114：用户整理（反思心语卡 → 认知条目）落地。

三件事：

* **重建 ``daily_self_awareness``**：``origin`` 的 CHECK 只允许 chat / curated，
  第二条渠道装不进去。SQLite 不能改 CHECK，只能建新表搬数据再改名。搬完照原样
  重建索引；子表外键全程 ``foreign_keys=OFF``，最后统一 ``foreign_key_check``。
* ``daily_self_awareness_card_sources``：认知条目的心语卡来源（用户整理新建或
  并入时登记被选中的反思卡）。
* ``daily_reflection_reviews`` / ``daily_reflection_review_items``：一轮用户整理
  及其逐卡结论，同时承担"这张卡整理过没有"的判定依据。

用法（只指向隔离库，别指线上）::

    /opt/aevora/backend/.venv/bin/python scripts/upgrade_v114.py <库路径>

升级前请先备份库文件（含 -wal / -shm）。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

SOURCE_VERSION = "113"
TARGET_VERSION = "114"

# 与 schema.sql 逐字对齐（迁移脚本自包含，不解析 schema.sql）。
CREATE_AWARENESS = """
CREATE TABLE daily_self_awareness_v114 (
    id                  TEXT PRIMARY KEY,
    persona_id          TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    title               TEXT NOT NULL,
    status              TEXT NOT NULL DEFAULT 'active'
                        CHECK (status IN ('active','inactive','archived','delete_pending','deleted','inconsistent')),
    review_miss_count   INTEGER NOT NULL DEFAULT 0 CHECK (review_miss_count >= 0),
    resolved_kind       TEXT CHECK (resolved_kind IS NULL OR resolved_kind IN ('merged','promoted')),
    resolved_into       TEXT,
    origin              TEXT NOT NULL DEFAULT 'curated'
                        CHECK (origin IN ('chat','curated','reflection')),
    current_revision_id TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    UNIQUE (id, persona_id),
    FOREIGN KEY (id, current_revision_id)
        REFERENCES daily_self_awareness_revisions (self_awareness_id, id)
        ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED
)
"""

COPY_AWARENESS = (
    "INSERT INTO daily_self_awareness_v114 "
    "(id,persona_id,title,status,review_miss_count,resolved_kind,resolved_into,origin,"
    "current_revision_id,created_at,updated_at) "
    "SELECT id,persona_id,title,status,review_miss_count,resolved_kind,resolved_into,origin,"
    "current_revision_id,created_at,updated_at FROM daily_self_awareness"
)

NEW_DDLS = (
    CREATE_AWARENESS,
    COPY_AWARENESS,
    # 这个触发器挂在 revisions 表上、正文却引用本表：不摘掉，旧表 DROP 后
    # 改名重解析会报 no such table。重建语句与 schema.sql 逐字一致。
    "DROP TRIGGER IF EXISTS trg_daily_self_awareness_minimum_sources",
    "DROP TABLE daily_self_awareness",
    "ALTER TABLE daily_self_awareness_v114 RENAME TO daily_self_awareness",
    """
CREATE TRIGGER trg_daily_self_awareness_minimum_sources
BEFORE UPDATE OF state ON daily_self_awareness_revisions
WHEN NEW.state='current'
BEGIN
    SELECT RAISE(ABORT, 'chat T3 requires at least one conversation source')
    WHERE (SELECT origin FROM daily_self_awareness WHERE id=NEW.self_awareness_id) = 'chat'
      AND (SELECT COUNT(*) FROM daily_self_awareness_chat_sources source
           WHERE source.revision_id=NEW.id) < 1;
END
""",
    """
CREATE INDEX idx_daily_self_awareness_persona_status_updated
    ON daily_self_awareness (persona_id, status, updated_at DESC, id)
""",
    """
CREATE TABLE daily_reflection_reviews (
    id             TEXT PRIMARY KEY,
    persona_id     TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    status         TEXT NOT NULL DEFAULT 'running'
                   CHECK (status IN ('running','done','aborted')),
    card_count     INTEGER NOT NULL CHECK (card_count > 0),
    model          TEXT NOT NULL DEFAULT '',
    prompt_version TEXT NOT NULL DEFAULT '',
    error          TEXT,
    started_at     TEXT NOT NULL,
    finished_at    TEXT
)
""",
    """
CREATE INDEX idx_daily_reflection_reviews_persona
    ON daily_reflection_reviews (persona_id, started_at DESC)
""",
    """
CREATE TABLE daily_reflection_review_items (
    review_id        TEXT NOT NULL,
    persona_id       TEXT NOT NULL,
    card_id          TEXT NOT NULL,
    card_revision_id TEXT NOT NULL,
    action           TEXT NOT NULL CHECK (action IN ('new','merge','skip')),
    target_t3_id     TEXT,
    produced_t3_id   TEXT,
    reason           TEXT NOT NULL DEFAULT '',
    created_at       TEXT NOT NULL,
    PRIMARY KEY (review_id, card_id),
    FOREIGN KEY (review_id) REFERENCES daily_reflection_reviews (id) ON DELETE RESTRICT,
    FOREIGN KEY (card_id, persona_id)
        REFERENCES daily_emotion_cards (id, persona_id) ON DELETE RESTRICT
)
""",
    """
CREATE INDEX idx_daily_reflection_items_card
    ON daily_reflection_review_items (persona_id, card_id, card_revision_id)
""",
    """
CREATE TABLE daily_self_awareness_card_sources (
    revision_id        TEXT NOT NULL,
    self_awareness_id  TEXT NOT NULL,
    persona_id         TEXT NOT NULL,
    source_no          INTEGER NOT NULL CHECK (source_no > 0),
    card_id            TEXT NOT NULL,
    card_revision_id   TEXT NOT NULL,
    created_at         TEXT NOT NULL,
    PRIMARY KEY (revision_id, source_no),
    UNIQUE (revision_id, card_id),
    FOREIGN KEY (self_awareness_id, revision_id)
        REFERENCES daily_self_awareness_revisions (self_awareness_id, id) ON DELETE RESTRICT,
    FOREIGN KEY (self_awareness_id, persona_id)
        REFERENCES daily_self_awareness (id, persona_id) ON DELETE RESTRICT,
    FOREIGN KEY (card_id, persona_id)
        REFERENCES daily_emotion_cards (id, persona_id) ON DELETE RESTRICT
)
""",
    """
CREATE INDEX idx_daily_sa_card_sources_revision
    ON daily_self_awareness_card_sources (self_awareness_id, revision_id)
""",
)

NEW_TABLES = (
    "daily_reflection_reviews",
    "daily_reflection_review_items",
    "daily_self_awareness_card_sources",
)

# 重建过索引名的表：重建后必须还在，且指向新表。
REQUIRED_INDEXES = ("idx_daily_self_awareness_persona_status_updated",)


def _row_counts(conn: sqlite3.Connection) -> dict[str, int]:
    names = [
        str(row[0]) for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    ]
    return {name: int(conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]) for name in names}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("db_path", type=Path, help="v113 SQLite 库文件路径")
    args = parser.parse_args()
    path: Path = args.db_path

    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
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
            for ddl in NEW_DDLS:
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
        index_names = {str(row[0]) for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'"
        )}
        missing = [name for name in REQUIRED_INDEXES if name not in index_names]
        if missing:
            raise RuntimeError(f"重建后索引缺失：{missing}")
        print(f"已升到 v{TARGET_VERSION}；表 {len(after)} 张全部保全。")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
