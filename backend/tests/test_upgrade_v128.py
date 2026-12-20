import importlib.util
from pathlib import Path
import sqlite3

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("upgrade128", ROOT / "scripts/upgrade_v128.py")
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)


@pytest.fixture
def old_v127(tmp_path):
    # 以当前 schema.sql 建库（已含 v128 全量基线），再退回 v127 形态：
    # 删掉 FTS5 虚表与线索向量表，重建去掉 recipe_version 的段落向量表。
    schema = (ROOT / "scripts/migrations/schema_v132.sql").read_text(encoding="utf-8")
    db = tmp_path / "v127.db"
    conn = sqlite3.connect(db)
    conn.executescript(schema)
    conn.execute("INSERT INTO meta VALUES('schema_version','127','now')")
    conn.execute(
        "INSERT INTO daily_personas(id,label,ai_persona,created_at,updated_at) "
        "VALUES('p1','原人格','{}','now','now')"
    )
    conn.execute("DROP TABLE daily_recall_fts")
    conn.execute("DROP TABLE daily_recall_cue_embeddings")
    conn.execute("DROP TABLE daily_recall_passage_embeddings")
    conn.execute(
        """CREATE TABLE daily_recall_passage_embeddings (
            passage_id      TEXT NOT NULL,
            model           TEXT NOT NULL,
            dimensions      INTEGER NOT NULL CHECK (dimensions > 0),
            vector_json     TEXT NOT NULL CHECK (json_valid(vector_json)),
            passage_sha256  TEXT NOT NULL CHECK (length(passage_sha256) = 64),
            created_at      TEXT NOT NULL,
            PRIMARY KEY (passage_id, model)
        )"""
    )
    # 一条既有向量，用来验迁移后 recipe_version 回填而不是留下空串。
    conn.execute(
        "INSERT INTO daily_recall_passage_embeddings VALUES"
        "('rp1','embed-1',3,'[0.1,0.2,0.3]',?,'now')",
        ("a" * 64,),
    )
    conn.commit()
    conn.close()
    return db


def test_upgrade_v128_adds_index_base_and_is_idempotent(old_v127):
    migration.upgrade(old_v127)
    migration.upgrade(old_v127)

    conn = sqlite3.connect(old_v127)
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "128"

    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"daily_recall_fts", "daily_recall_cue_embeddings"} <= names

    # 既有向量保留，配方版本回填默认值。
    assert conn.execute(
        "SELECT passage_id, model, recipe_version FROM daily_recall_passage_embeddings"
    ).fetchall() == [("rp1", "embed-1", "r1")]

    # FTS5 表真的可用：写入、MATCH、删除。
    conn.execute(
        "INSERT INTO daily_recall_fts(passage_id, persona_id, source_kind, entity_id,"
        " revision_id, paragraph_no, parser_version, generation, tokenizer_version, tokens)"
        " VALUES('rp1','p1','atomic_memory','a1','r1','1','p1','1','tok1','凌晨 三点 聊 项目')"
    )
    assert conn.execute(
        "SELECT count(*) FROM daily_recall_fts WHERE daily_recall_fts MATCH '凌晨'"
    ).fetchone()[0] == 1
    conn.execute("DELETE FROM daily_recall_fts WHERE passage_id='rp1'")
    assert conn.execute("SELECT count(*) FROM daily_recall_fts").fetchone()[0] == 0

    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    conn.close()


def test_upgrade_v128_rejects_wrong_version(old_v127):
    conn = sqlite3.connect(old_v127)
    conn.execute("UPDATE meta SET value='126'")
    conn.commit()
    conn.close()
    with pytest.raises(RuntimeError, match="不允许跳版"):
        migration.upgrade(old_v127)


def test_upgrade_v128_schema_matches_fresh_baseline(old_v127):
    migration.upgrade(old_v127)
    conn = sqlite3.connect(old_v127)
    fresh = sqlite3.connect(":memory:")
    fresh.executescript((ROOT / "scripts/migrations/schema_v132.sql").read_text(encoding="utf-8"))
    for tbl in (
        "daily_recall_passage_embeddings",
        "daily_recall_cue_embeddings",
        "daily_recall_fts",
    ):
        assert conn.execute(f"PRAGMA table_info({tbl})").fetchall() == fresh.execute(
            f"PRAGMA table_info({tbl})"
        ).fetchall(), f"table mismatch: {tbl}"
    conn.close()
    fresh.close()


def test_upgrade_v128_refuses_active_work(old_v127):
    """交接文档写了"拒绝活动处理"，脚本就得真有这条检查（审计 P2-5）。

    有活动夜间任务时升级，建虚表/补列的写窗口会跟正在跑的任务叠在一起。
    """
    conn = sqlite3.connect(old_v127)
    conn.execute(
        "INSERT INTO daily_nightly_runs(id,persona_id,run_date,status,created_at,updated_at) "
        "VALUES('n1','p1','2026-11-22','executing','now','now')"
    )
    conn.commit()
    conn.close()
    with pytest.raises(RuntimeError, match="存在活动处理"):
        migration.upgrade(old_v127)
    conn = sqlite3.connect(old_v127)
    assert conn.execute(
        "SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "127"
    conn.close()
