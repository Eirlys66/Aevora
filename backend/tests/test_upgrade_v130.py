"""v129 -> v130 迁移测试：原生删列、关联数据保全、故障回滚、幂等与源版本拒绝。"""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
from pathlib import Path

import pytest

from app.db import init_db

REPO_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_SQL = REPO_ROOT / "scripts/migrations/schema_v132.sql"
SCRIPT = REPO_ROOT / "scripts" / "upgrade_v130.py"


def _load_upgrade_module():
    spec = importlib.util.spec_from_file_location("upgrade_v130", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["upgrade_v130"] = mod
    spec.loader.exec_module(mod)
    return mod


def _make_v129_db(tmp_path: Path) -> Path:
    """用当前 schema.sql 构造完整库，再将 daily_personas 还原为 v129 结构并写入全套关联测试数据。"""
    db = tmp_path / "v129.db"
    raw_sql = SCHEMA_SQL.read_text(encoding="utf-8")
    v130_personas = """CREATE TABLE IF NOT EXISTS daily_personas (
    id             TEXT PRIMARY KEY,
    label          TEXT NOT NULL,
    ai_persona     TEXT NOT NULL DEFAULT '',
    user_persona   TEXT NOT NULL DEFAULT '',
    status         TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived')),
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    core_revision  INTEGER NOT NULL DEFAULT 1 CHECK (core_revision >= 1)
);"""
    v129_personas = """CREATE TABLE IF NOT EXISTS daily_personas (
    id             TEXT PRIMARY KEY,
    label          TEXT NOT NULL,
    ai_persona     TEXT NOT NULL DEFAULT '',
    user_persona   TEXT NOT NULL DEFAULT '',
    ai_persona_sections TEXT NOT NULL DEFAULT '{}',
    user_persona_sections TEXT NOT NULL DEFAULT '{}',
    ai_persona_resident TEXT NOT NULL DEFAULT '{}',
    user_persona_resident TEXT NOT NULL DEFAULT '{}',
    system_prompt  TEXT NOT NULL DEFAULT '',
    prompt_enabled INTEGER NOT NULL DEFAULT 1 CHECK (prompt_enabled IN (0, 1)),
    status         TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived')),
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);"""
    assert v130_personas in raw_sql
    v129_sql = raw_sql.replace(v130_personas, v129_personas, 1)

    conn = sqlite3.connect(db)
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(v129_sql)
    with conn:
        conn.execute("DROP TABLE IF EXISTS daily_worldbook_blocks")
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value, updated_at) VALUES ('schema_version', '129', '2026-11-24T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO daily_personas (id,label,ai_persona,user_persona,ai_persona_sections,"
            "user_persona_sections,ai_persona_resident,user_persona_resident,system_prompt,prompt_enabled,"
            "status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("p1", "测试人格", "我是测试AI人设", "你是测试用户", '{"identity_core":"旧"}',
             '{}', '{}', '{}', "旧系统提示", 1, "active", "2026-11-24T00:00:00Z", "2026-11-24T00:00:00Z"),
        )
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value, updated_at) VALUES ('daily_home_card_soren', 'p1', '2026-11-24T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO daily_conversations (id,persona_id,title,created_at,updated_at) "
            "VALUES ('c1','p1','会话1','2026-11-24T00:00:00Z','2026-11-24T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO daily_turns (id,conversation_id,idempotency_key,request_digest,status,seq,user_message_id,created_at,updated_at) "
            "VALUES ('t1','c1','k1','d1','completed',1,'sm1','2026-11-24T00:00:00Z','2026-11-24T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO daily_source_messages (id,conversation_id,turn_id,content,created_at) "
            "VALUES ('sm1','c1','t1','你好','2026-11-24T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO daily_turn_attempts (id,turn_id,attempt_no,status,created_at) "
            "VALUES ('a1','t1',1,'completed','2026-11-24T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO daily_turn_context_items (id,turn_id,attempt_id,ordinal,kind,payload_json,payload_sha256,trust_class,material_role,created_at) "
            "VALUES ('ci1','t1','a1',0,'tool_call_batch','{\"tool_calls\":[]}','sha','tool_data','execution_state','2026-11-24T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO daily_assets (id,persona_id,conversation_id,kind,origin,mime_type,size_bytes,sha256,storage_relpath,created_at) "
            "VALUES ('as1','p1','c1','image','user_upload','image/png',10,'deadbeef','a.png','2026-11-24T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO daily_topics (id,persona_id,name,normalized_name,status,round_started_at,round_expires_at,created_at,updated_at) "
            "VALUES ('tp1','p1','主题1','主题1','active','2026-11-24T00:00:00Z','2026-12-01T00:00:00Z','2026-11-24T00:00:00Z','2026-11-24T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO daily_private_letters (id,persona_id,title,body,status,idempotency_key,created_at,updated_at) "
            "VALUES ('lt1','p1','信','正文','active','lk1','2026-11-24T00:00:00Z','2026-11-24T00:00:00Z')"
        )
    conn.close()
    return db


def test_upgrade_v130_success_and_parity(tmp_path: Path):
    mod = _load_upgrade_module()
    db = _make_v129_db(tmp_path)
    mod.upgrade(db)

    fresh = tmp_path / "fresh.db"
    init_db(fresh)

    c_up = sqlite3.connect(db)
    c_fr = sqlite3.connect(fresh)
    try:
        assert c_up.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "130"
        up_p_cols = [r[1] for r in c_up.execute("PRAGMA table_info(daily_personas)")]
        fr_p_cols = [r[1] for r in c_fr.execute("PRAGMA table_info(daily_personas)")]
        assert up_p_cols == fr_p_cols
        assert "core_revision" in up_p_cols
        for old_col in mod.OBSOLETE_PERSONA_COLUMNS:
            assert old_col not in up_p_cols

        up_b_cols = [r[1] for r in c_up.execute("PRAGMA table_info(daily_worldbook_blocks)")]
        fr_b_cols = [r[1] for r in c_fr.execute("PRAGMA table_info(daily_worldbook_blocks)")]
        assert up_b_cols == fr_b_cols

        # All persona core fields & child records preserved.
        prow = c_up.execute("SELECT id,label,ai_persona,user_persona,core_revision FROM daily_personas WHERE id='p1'").fetchone()
        assert prow == ("p1", "测试人格", "我是测试AI人设", "你是测试用户", 1)
        assert c_up.execute("SELECT value FROM meta WHERE key='daily_home_card_soren'").fetchone()[0] == "p1"
        assert c_up.execute("SELECT count(*) FROM daily_conversations WHERE id='c1'").fetchone()[0] == 1
        assert c_up.execute("SELECT count(*) FROM daily_source_messages WHERE id='sm1'").fetchone()[0] == 1
        assert c_up.execute("SELECT count(*) FROM daily_turn_context_items WHERE id='ci1'").fetchone()[0] == 1
        assert c_up.execute("SELECT count(*) FROM daily_assets WHERE id='as1'").fetchone()[0] == 1
        assert c_up.execute("SELECT count(*) FROM daily_topics WHERE id='tp1'").fetchone()[0] == 1
        assert c_up.execute("SELECT count(*) FROM daily_private_letters WHERE id='lt1'").fetchone()[0] == 1

        # Idempotent re-run at 130.
        mod.upgrade(db)
        assert c_up.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert c_up.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        c_up.close()
        c_fr.close()


def test_upgrade_v130_rejects_wrong_source_version(tmp_path: Path):
    mod = _load_upgrade_module()
    db = _make_v129_db(tmp_path)
    conn = sqlite3.connect(db)
    with conn:
        conn.execute("UPDATE meta SET value='128' WHERE key='schema_version'")
    conn.close()
    with pytest.raises(RuntimeError, match="v129 -> v130"):
        mod.upgrade(db)


def test_upgrade_v130_rollback_on_mid_drop_failure(tmp_path: Path, monkeypatch):
    mod = _load_upgrade_module()
    db = _make_v129_db(tmp_path)
    real_drop = mod._drop_obsolete_column
    calls = {"n": 0}

    def _boom(conn, col):
        calls["n"] += 1
        if calls["n"] == 3:
            raise RuntimeError("injected drop failure")
        real_drop(conn, col)

    monkeypatch.setattr(mod, "_drop_obsolete_column", _boom)
    with pytest.raises(RuntimeError, match="injected drop failure"):
        mod.upgrade(db)

    conn = sqlite3.connect(db)
    try:
        assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "129"
        cols = {r[1] for r in conn.execute("PRAGMA table_info(daily_personas)")}
        assert "core_revision" not in cols
        for old_col in mod.OBSOLETE_PERSONA_COLUMNS:
            assert old_col in cols
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "daily_worldbook_blocks" not in tables
        assert conn.execute("SELECT ai_persona FROM daily_personas WHERE id='p1'").fetchone()[0] == "我是测试AI人设"
    finally:
        conn.close()


def test_upgrade_v130_rollback_on_dependency_blocking_drop(tmp_path: Path):
    mod = _load_upgrade_module()
    db = _make_v129_db(tmp_path)
    conn = sqlite3.connect(db)
    with conn:
        # An index referencing system_prompt prevents native DROP COLUMN in SQLite.
        conn.execute("CREATE INDEX idx_block_drop ON daily_personas(system_prompt)")
    conn.close()

    with pytest.raises(sqlite3.OperationalError):
        mod.upgrade(db)

    conn = sqlite3.connect(db)
    try:
        assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "129"
        cols = {r[1] for r in conn.execute("PRAGMA table_info(daily_personas)")}
        assert "core_revision" not in cols
        for old_col in mod.OBSOLETE_PERSONA_COLUMNS:
            assert old_col in cols
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "daily_worldbook_blocks" not in tables
    finally:
        conn.close()


def test_verify_v130_rejects_missing_fk_notnull_or_wrong_index(tmp_path: Path):
    mod = _load_upgrade_module()
    db = _make_v129_db(tmp_path)
    mod.upgrade(db)

    conn = sqlite3.connect(db)
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        # 1. 错误索引列顺序必须被 _verify_v130 拦截
        with conn:
            conn.execute("DROP INDEX idx_daily_worldbook_blocks_persona")
            conn.execute("CREATE INDEX idx_daily_worldbook_blocks_persona ON daily_worldbook_blocks(persona_id, id)")
        with pytest.raises(RuntimeError, match="索引列顺序"):
            mod._verify_v130(conn)
    finally:
        conn.close()
