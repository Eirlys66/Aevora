#!/usr/bin/env python3
"""把 **v110 的隔离测试库** 升到 v111：认知层批次一的地基。

纯增量迁移，无表重建：

* ``daily_emotion_cards`` 加 ``card_type``（expression/reflection）：反思卡是
  后续认知整理提醒的候选材料，表达卡不参与。历史卡全部按 expression 补。
* ``daily_self_awareness`` 加三列：
  - ``review_miss_count``：月度认知整理的连续未整理计数（整理到即清零，
    连续两次被放下自动降级；只在月度认知整理发生时推进）；
  - ``resolved_kind`` / ``resolved_into``：离开活跃区的去向附注
    （merged/promoted），不是第三个状态——状态机只有 active ⇄ inactive。
  - ``origin``：chat / curated。两路来源门槛分开核验。
* 新表 ``daily_topic_emotion_cards``：心语卡挂靠主题摘要（与 T1 挂靠并列）。
* 新表 ``daily_self_awareness_chat_sources``：chat 渠道认知条目的对话原文出处。
* 新表 ``daily_cognition_links``：T3↔T3 连线与合并痕迹。
* 触发器 ``trg_daily_self_awareness_minimum_t2_sources`` 替换为按渠道的
  ``trg_daily_self_awareness_minimum_sources``：只核 chat 渠道「≥1 条对话
  原文」，curated（月度整理）不设来源条数下限。

ALTER TABLE ADD COLUMN 只接受常量默认值，本批默认值全部是常量，可以直加；
历史行由 DEFAULT 填充，不补造历史。触发器直接 DROP + CREATE，不重建表。

用法（只指向隔离库，别指线上）::

    /opt/Aevora/backend/.venv/bin/python scripts/upgrade_v111.py <库路径>

升级前请先备份库文件（含 -wal / -shm）。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

SOURCE_VERSION = "110"
TARGET_VERSION = "111"

# 与 schema.sql 的 v111 段落逐字对齐。升级脚本必须自包含：不能去解析
# schema.sql，否则"基线长什么样"会变成两处维护的同一个事实。
CARD_TYPE_DDL = (
    "ALTER TABLE daily_emotion_cards ADD COLUMN card_type TEXT NOT NULL "
    "DEFAULT 'expression' CHECK (card_type IN ('expression', 'reflection'))"
)

SA_MISS_DDL = (
    "ALTER TABLE daily_self_awareness ADD COLUMN review_miss_count "
    "INTEGER NOT NULL DEFAULT 0 CHECK (review_miss_count >= 0)"
)
SA_KIND_DDL = (
    "ALTER TABLE daily_self_awareness ADD COLUMN resolved_kind TEXT CHECK "
    "(resolved_kind IS NULL OR resolved_kind IN ('merged','promoted'))"
)
SA_INTO_DDL = (
    "ALTER TABLE daily_self_awareness ADD COLUMN resolved_into TEXT"
)
SA_ORIGIN_DDL = (
    "ALTER TABLE daily_self_awareness ADD COLUMN origin TEXT NOT NULL "
    "DEFAULT 'curated' CHECK (origin IN ('chat','curated'))"
)

TOPIC_CARDS_DDL = """
CREATE TABLE daily_topic_emotion_cards (
    persona_id     TEXT NOT NULL,
    topic_id       TEXT NOT NULL REFERENCES daily_topics (id) ON DELETE RESTRICT,
    card_id        TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    PRIMARY KEY (topic_id, card_id),
    FOREIGN KEY (card_id, persona_id)
        REFERENCES daily_emotion_cards (id, persona_id) ON DELETE RESTRICT
)
"""

CHAT_SOURCES_DDL = """
CREATE TABLE daily_self_awareness_chat_sources (
    revision_id            TEXT NOT NULL,
    self_awareness_id      TEXT NOT NULL,
    persona_id             TEXT NOT NULL,
    source_user_message_id TEXT NOT NULL REFERENCES daily_source_messages (id) ON DELETE RESTRICT,
    created_at             TEXT NOT NULL,
    PRIMARY KEY (revision_id, source_user_message_id),
    FOREIGN KEY (self_awareness_id, revision_id)
        REFERENCES daily_self_awareness_revisions (self_awareness_id, id) ON DELETE RESTRICT,
    FOREIGN KEY (self_awareness_id, persona_id)
        REFERENCES daily_self_awareness (id, persona_id) ON DELETE RESTRICT
)
"""

COGNITION_LINKS_DDL = """
CREATE TABLE daily_cognition_links (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    persona_id       TEXT NOT NULL,
    entry_id         TEXT NOT NULL,
    related_entry_id TEXT NOT NULL,
    kind             TEXT NOT NULL CHECK (kind IN ('connected','merged_from')),
    created_at       TEXT NOT NULL,
    CHECK (entry_id <> related_entry_id),
    FOREIGN KEY (entry_id, persona_id)
        REFERENCES daily_self_awareness (id, persona_id) ON DELETE RESTRICT,
    FOREIGN KEY (related_entry_id, persona_id)
        REFERENCES daily_self_awareness (id, persona_id) ON DELETE RESTRICT,
    UNIQUE (entry_id, related_entry_id, kind)
)
"""

INDEX_DDLS = (
    "CREATE INDEX idx_daily_topic_emotion_cards_latest "
    "ON daily_topic_emotion_cards (topic_id, created_at DESC, card_id DESC)",
    "CREATE INDEX idx_daily_topic_emotion_cards_card "
    "ON daily_topic_emotion_cards (card_id, topic_id)",
    "CREATE INDEX idx_daily_sa_chat_sources_revision "
    "ON daily_self_awareness_chat_sources (self_awareness_id, revision_id)",
    "CREATE INDEX idx_daily_cognition_links_entry "
    "ON daily_cognition_links (entry_id, kind)",
    "CREATE INDEX idx_daily_cognition_links_related "
    "ON daily_cognition_links (related_entry_id, kind)",
)

TRIGGER_DDLS = (
    """
CREATE TRIGGER trg_daily_topic_emotion_link_immutable_update
BEFORE UPDATE ON daily_topic_emotion_cards
BEGIN
    SELECT RAISE(ABORT, 'daily topic emotion links are immutable');
END
""",
    """
CREATE TRIGGER trg_daily_topic_emotion_link_immutable_delete
BEFORE DELETE ON daily_topic_emotion_cards
BEGIN
    SELECT RAISE(ABORT, 'daily topic emotion links are immutable');
END
""",
    # 替换旧的单一 T2 来源门槛：只约束 chat 渠道（≥1 条对话原文），
    # curated（月度整理）不设条数下限。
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
)

DROP_TRIGGER_DDLS = (
    "DROP TRIGGER IF EXISTS trg_daily_self_awareness_minimum_t2_sources",
)


def _table_names(conn: sqlite3.Connection) -> set[str]:
    return {
        str(row[0]) for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }


def _row_counts(conn: sqlite3.Connection) -> dict[str, int]:
    tables = sorted(_table_names(conn) - {"sqlite_sequence"})
    return {
        name: int(conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0])
        for name in tables
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("db_path", type=Path, help="v110 SQLite 库文件路径")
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
            for ddl in (CARD_TYPE_DDL, SA_MISS_DDL, SA_KIND_DDL, SA_INTO_DDL, SA_ORIGIN_DDL):
                conn.execute(ddl)
            conn.execute(TOPIC_CARDS_DDL)
            conn.execute(CHAT_SOURCES_DDL)
            conn.execute(COGNITION_LINKS_DDL)
            for ddl in INDEX_DDLS:
                conn.execute(ddl)
            for ddl in DROP_TRIGGER_DDLS:
                conn.execute(ddl)
            for ddl in TRIGGER_DDLS:
                conn.execute(ddl)
            conn.execute(
                "UPDATE meta SET value=? WHERE key='schema_version'", (TARGET_VERSION,)
            )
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
        # 只核迁移前已存在的表（v111 新增三张表迁移后应为空）；表名集合本身
        # 也核：不允许丢表。
        if set(before) - set(after):
            raise RuntimeError(f"数据保全核验失败：丢表 {set(before) - set(after)}")
        drifted = {name: (before[name], after[name]) for name in before if before[name] != after[name]}
        if drifted:
            raise RuntimeError(f"数据保全核验失败：行数变化 {drifted}")
        for name in ("daily_topic_emotion_cards", "daily_self_awareness_chat_sources",
                     "daily_cognition_links"):
            if after.get(name, -1) != 0:
                raise RuntimeError(f"新表 {name} 迁移后应为空，实际 {after.get(name)} 行")
        print(f"已升到 v{TARGET_VERSION}；表 {len(after)} 张全部保全。")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
