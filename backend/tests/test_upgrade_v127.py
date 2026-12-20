import importlib.util
from pathlib import Path
import sqlite3
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("upgrade127", ROOT / "scripts/upgrade_v127.py")
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)


@pytest.fixture
def old_v126(tmp_path):
    # 以当前 schema.sql 建库（已含 v127 全量基线），再把版本号标成 126，
    # 同时去掉 daily_topics 的三列以模拟真实的 v126 存量库。
    schema = (ROOT / "scripts/migrations/schema_v132.sql").read_text(encoding="utf-8")
    db = tmp_path / "v126.db"
    conn = sqlite3.connect(db)
    conn.executescript(schema)
    conn.execute("INSERT INTO meta VALUES('schema_version','126','now')")
    conn.execute(
        "INSERT INTO daily_personas(id,label,ai_persona,created_at,updated_at) "
        "VALUES('p1','原人格','{}','now','now')"
    )
    # 模拟 v126 存量：daily_topics 尚无 aliases_json / scope_desc / topic_embedding。
    # 由于 schema.sql 基线已含这三列，这里用重建表的方式回退到 v126 形态。
    conn.execute("DROP TABLE daily_topics")
    conn.execute(
        """CREATE TABLE daily_topics (
            id                  TEXT PRIMARY KEY,
            persona_id          TEXT NOT NULL,
            domain_id           TEXT,
            name                TEXT NOT NULL,
            normalized_name     TEXT NOT NULL,
            status              TEXT NOT NULL DEFAULT 'candidate',
            origin              TEXT NOT NULL DEFAULT 'model',
            current_round_no    INTEGER NOT NULL DEFAULT 1,
            round_started_at    TEXT NOT NULL,
            round_expires_at    TEXT NOT NULL,
            promoted_at         TEXT,
            decline_count       INTEGER NOT NULL DEFAULT 0,
            last_declined_at    TEXT,
            synthesis_blocked_at     TEXT,
            synthesis_blocked_reason TEXT,
            synthesis_resumed_at     TEXT,
            merged_into         TEXT,
            rejected_at         TEXT,
            created_at          TEXT NOT NULL,
            updated_at          TEXT NOT NULL,
            UNIQUE (persona_id, normalized_name)
        )"""
    )
    conn.execute(
        "INSERT INTO daily_topics(id,persona_id,domain_id,name,normalized_name,status,origin,"
        "current_round_no,round_started_at,round_expires_at,created_at,updated_at) "
        "VALUES('t1','p1',NULL,'既有主题','既有主题','active','model',1,'now','now','now','now')"
    )
    conn.commit()
    conn.close()
    return db


def test_upgrade_v127_adds_columns_tables_and_is_idempotent(old_v126):
    migration.upgrade(old_v126)
    migration.upgrade(old_v126)

    conn = sqlite3.connect(old_v126)
    conn.execute("PRAGMA foreign_keys=ON")
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "127"

    # daily_topics 三列已加，既有行数据保留。
    cols = {r[1] for r in conn.execute("PRAGMA table_info(daily_topics)")}
    assert {"aliases_json", "scope_desc", "topic_embedding"} <= cols
    assert conn.execute(
        "SELECT id, aliases_json, scope_desc, topic_embedding FROM daily_topics WHERE id='t1'"
    ).fetchone() == ("t1", "[]", None, None)

    # 五张新表已建。
    for tbl in (
        "daily_nightly_runs",
        "daily_nightly_plan_items",
        "daily_topic_digest_atomic_sources",
        "daily_atomic_topic_dispositions",
        "daily_topic_links",
    ):
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tbl,)
        ).fetchone() is not None, f"missing table {tbl}"

    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    conn.close()


def test_upgrade_v127_rejects_wrong_version(old_v126):
    conn = sqlite3.connect(old_v126)
    conn.execute("UPDATE meta SET value='125'")
    conn.commit()
    conn.close()
    with pytest.raises(RuntimeError, match="不允许跳版"):
        migration.upgrade(old_v126)


def test_upgrade_v127_schema_matches_fresh_baseline(old_v126):
    migration.upgrade(old_v126)
    conn = sqlite3.connect(old_v126)
    fresh = sqlite3.connect(":memory:")
    fresh.executescript((ROOT / "scripts/migrations/schema_v132.sql").read_text(encoding="utf-8"))
    for tbl in (
        "daily_topics",
        "daily_nightly_runs",
        "daily_nightly_plan_items",
        "daily_topic_digest_atomic_sources",
        "daily_atomic_topic_dispositions",
        "daily_topic_links",
    ):
        assert conn.execute(f"PRAGMA table_info({tbl})").fetchall() == fresh.execute(
            f"PRAGMA table_info({tbl})"
        ).fetchall(), f"table mismatch: {tbl}"
    conn.close()
    fresh.close()
