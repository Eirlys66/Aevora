"""Frozen schema_v153 -> v154 explicit upgrade script test."""
from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from app.db import init_db
from migration_fixtures import load_upgrade, open_frozen_schema

FROZEN_V153_SHA = "5dd36ddadd3f6de6211ec601025cb750f39048c767edff2a603bbe9cc27a7956"
mod = load_upgrade(154)


@pytest.fixture
def old_v153(tmp_path: Path) -> Path:
    path = tmp_path / "v153.db"
    with open_frozen_schema("schema_v153.sql", path, expected_sha256=FROZEN_V153_SHA) as conn:
        conn.execute("INSERT INTO meta (key, value, updated_at) VALUES ('schema_version', '153', '2026-12-27T00:00:00Z')")
        conn.execute(
            "INSERT INTO daily_personas (id, label, ai_persona, created_at, updated_at) "
            "VALUES ('p_153', '鸯青', '温柔', '2026-12-27T00:00:00Z', '2026-12-27T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO reading_books (id, title, format, source_sha256, import_status, created_at, updated_at) "
            "VALUES ('bk_153', '自主阅读测试', 'txt', 'sha153', 'ready', '2026-12-27T00:00:00Z', '2026-12-27T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO reading_spaces (id, book_id, space_kind, persona_id, status, persona_access_allowed, boundary_mode, allow_ahead, free_reading_enabled, created_at, updated_at) "
            "VALUES ('sp_153', 'bk_153', 'coread', 'p_153', 'active', 1, 'accompany', 0, 1, '2026-12-27T00:00:00Z', '2026-12-27T00:00:00Z')"
        )
        conn.commit()
    return path


def test_upgrade_v153_to_v154_and_idempotent(old_v153: Path) -> None:
    assert mod.upgrade(old_v153) == "upgraded"
    assert mod.upgrade(old_v153) == "already_v154"
    with closing(sqlite3.connect(old_v153)) as conn:
        ver = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]
        assert ver == "154"
        sp_cols = {r[1] for r in conn.execute("PRAGMA table_info(reading_spaces)")}
        assert {"allow_auto_note", "allow_auto_reply", "persona_reading_state"} <= sp_cols
        oj_cols = {r[1] for r in conn.execute("PRAGMA table_info(reading_organize_jobs)")}
        assert {"claimed_by", "claimed_at"} <= oj_cols
        row = conn.execute(
            "SELECT allow_auto_note, allow_auto_reply, persona_reading_state FROM reading_spaces WHERE id='sp_153'"
        ).fetchone()
        assert row == (1, 1, "active")


def test_upgrade_v154_rejects_wrong_version(tmp_path: Path) -> None:
    db_path = tmp_path / "wrong.db"
    init_db(db_path)
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("UPDATE meta SET value='152' WHERE key='schema_version'")
        conn.commit()
    with pytest.raises(RuntimeError, match="仅支持从 v153"):
        mod.upgrade(db_path)


def test_fresh_init_db_is_v154(tmp_path: Path) -> None:
    db_path = tmp_path / "fresh.db"
    init_db(db_path)
    with closing(sqlite3.connect(db_path)) as conn:
        assert int(conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]) >= 154
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"reading_autonomy_policies", "reading_autonomy_usage"} <= tables
