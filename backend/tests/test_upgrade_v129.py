"""v128 -> v129 迁移：只加一张私密信表与一条索引，可重放、拒错版本、拒活动处理。"""

import importlib.util
from pathlib import Path
import sqlite3

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("upgrade129", ROOT / "scripts/upgrade_v129.py")
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)


@pytest.fixture
def old_v128(tmp_path):
    # schema.sql 是可空库直接建的完整基线（已含 v129），退回 v128 形态只需删掉这张新表。
    schema = (ROOT / "scripts/migrations/schema_v132.sql").read_text(encoding="utf-8")
    db = tmp_path / "v128.db"
    conn = sqlite3.connect(db)
    conn.executescript(schema)
    conn.execute("INSERT INTO meta VALUES('schema_version','128','now')")
    conn.execute(
        "INSERT INTO daily_personas(id,label,ai_persona,created_at,updated_at) "
        "VALUES('p1','原人格','{}','now','now')")
    conn.execute("DROP TABLE daily_private_letters")
    conn.commit()
    conn.close()
    return db


def test_upgrade_v129_adds_letters_table_and_is_idempotent(old_v128):
    migration.upgrade(old_v128)
    migration.upgrade(old_v128)

    conn = sqlite3.connect(old_v128)
    assert conn.execute(
        "SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "129"

    cols = {row[1] for row in conn.execute("PRAGMA table_info(daily_private_letters)")}
    assert migration.REQUIRED_COLUMNS <= cols
    indexes = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index' "
        "AND tbl_name='daily_private_letters'")}
    assert "idx_daily_private_letters_persona_status" in indexes

    # 幂等重放不重复建约束：同一人格下同一操作标识仍只能有一封。
    conn.execute(
        "INSERT INTO daily_private_letters(id,persona_id,title,body,status,"
        "idempotency_key,created_at,updated_at) "
        "VALUES('l1','p1','题签','正文','active','k1','now','now')")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO daily_private_letters(id,persona_id,title,body,status,"
            "idempotency_key,created_at,updated_at) "
            "VALUES('l2','p1','题签','正文','active','k1','now','now')")
    conn.rollback()

    # 唯一键跨人格不冲突：两个格子可以各自写同一操作标识。
    conn.execute(
        "INSERT INTO daily_personas(id,label,ai_persona,created_at,updated_at) "
        "VALUES('p2','另一个人格','{}','now','now')")
    conn.execute(
        "INSERT INTO daily_private_letters(id,persona_id,title,body,status,"
        "idempotency_key,created_at,updated_at) "
        "VALUES('l3','p2','题签','正文','active','k1','now','now')")
    conn.commit()

    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    conn.close()


def test_upgrade_v129_rejects_wrong_source_version(old_v128):
    conn = sqlite3.connect(old_v128)
    conn.execute("UPDATE meta SET value='127'")
    conn.commit()
    conn.close()
    with pytest.raises(RuntimeError, match="v128→v129"):
        migration.upgrade(old_v128)


def test_upgrade_v129_schema_matches_fresh_baseline(old_v128):
    migration.upgrade(old_v128)
    conn = sqlite3.connect(old_v128)
    fresh = sqlite3.connect(":memory:")
    fresh.executescript((ROOT / "scripts/migrations/schema_v132.sql").read_text(encoding="utf-8"))
    for sql in (
        "PRAGMA table_info(daily_private_letters)",
        "PRAGMA index_list(daily_private_letters)",
    ):
        assert conn.execute(sql).fetchall() == fresh.execute(sql).fetchall(), sql
    conn.close()
    fresh.close()


def test_upgrade_v129_refuses_active_work(old_v128):
    conn = sqlite3.connect(old_v128)
    conn.execute(
        "INSERT INTO daily_nightly_runs(id,persona_id,run_date,status,created_at,updated_at) "
        "VALUES('n1','p1','2026-11-23','executing','now','now')")
    conn.commit()
    conn.close()
    with pytest.raises(RuntimeError, match="存在活动处理"):
        migration.upgrade(old_v128)
    conn = sqlite3.connect(old_v128)
    assert conn.execute(
        "SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "128"
    conn.close()
