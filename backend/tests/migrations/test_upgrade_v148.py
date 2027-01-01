"""Frozen schema_v147 -> v148 explicit upgrade script test."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.db import init_db
from migration_fixtures import load_upgrade, open_frozen_schema

FROZEN_V147_SHA = "050ecf12784fd0564a34dd4c156f5a66cb2101f23bb49ffb42c965cacd13caa9"
mod = load_upgrade(148)


@pytest.fixture
def old_v147(tmp_path: Path) -> Path:
    path = tmp_path / "v147.db"
    with open_frozen_schema("schema_v147.sql", path, expected_sha256=FROZEN_V147_SHA) as conn:
        conn.execute("INSERT INTO meta (key, value, updated_at) VALUES ('schema_version', '147', '2026-01-01T00:00:00Z')")
        conn.execute(
            "INSERT INTO daily_tool_packages (id, name, purpose, transport, endpoint, status, created_at, updated_at) "
            "VALUES ('tp_147', 'Pkg147', 'test', 'remote_mcp', 'https://example.invalid', 'ready', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO daily_tool_experiences (id, package_id, body, body_sha256, status, created_at, updated_at, previous_body) "
            "VALUES ('ex_147', 'tp_147', '新版正文', 'abc', 'published', '2026-01-02T00:00:00Z', '2026-01-02T00:00:00Z', '旧版正文')"
        )
    return path


def test_upgrade_v147_to_v148_idempotent_and_preserves_rows(old_v147: Path, tmp_path: Path):
    assert mod.upgrade(old_v147) == "upgraded"
    assert mod.upgrade(old_v147) == "already_v148"

    fresh = tmp_path / "fresh_v148.db"
    init_db(fresh)

    conn = sqlite3.connect(old_v147)
    fresh_conn = sqlite3.connect(fresh)
    conn.row_factory = sqlite3.Row
    try:
        assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()["value"] == "148"
        row = conn.execute("SELECT * FROM daily_tool_experiences WHERE id='ex_147'").fetchone()
        assert row["body"] == "新版正文"
        assert row["previous_body"] == "旧版正文"
        assert row["previous_applies_sha256"] is None
        assert row["previous_evidence_source"] is None
        old_cols = {r[1] for r in conn.execute("PRAGMA table_info(daily_tool_experiences)")}
        new_cols = {r[1] for r in fresh_conn.execute("PRAGMA table_info(daily_tool_experiences)")}
        assert old_cols == new_cols
    finally:
        conn.close()
        fresh_conn.close()

    assert load_upgrade(149).upgrade(old_v147) == "upgraded"
    assert load_upgrade(150).upgrade(old_v147) == "upgraded"
    assert load_upgrade(151).upgrade(old_v147) == "upgraded"
    assert load_upgrade(152).upgrade(old_v147) == "upgraded"
    assert load_upgrade(153).upgrade(old_v147) == "upgraded"
    assert load_upgrade(154).upgrade(old_v147) == "upgraded"
    assert load_upgrade(155).upgrade(old_v147) == "upgraded"
    assert load_upgrade(156).upgrade(old_v147) == "upgraded"
    assert load_upgrade(157).upgrade(old_v147) == "upgraded"
    assert load_upgrade(158).upgrade(old_v147) == "upgraded"
    init_db(old_v147)


def test_upgrade_v148_rejects_wrong_source_version(old_v147: Path):
    with sqlite3.connect(old_v147) as conn:
        conn.execute("UPDATE meta SET value='146' WHERE key='schema_version'")
        conn.commit()

    with pytest.raises(RuntimeError, match="禁止跳版"):
        mod.upgrade(old_v147)
