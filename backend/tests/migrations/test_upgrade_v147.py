"""Frozen schema_v146 -> v147 explicit upgrade script test."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.db import init_db
from migration_fixtures import load_upgrade, open_frozen_schema

FROZEN_V146_SHA = "e93cb684cb227130d05d997004478b545491f71f1f58e1f5247bd2c702e84ffb"
mod = load_upgrade(147)


@pytest.fixture
def old_v146(tmp_path: Path) -> Path:
    path = tmp_path / "legacy_v146.db"
    with open_frozen_schema("schema_v146.sql", path, expected_sha256=FROZEN_V146_SHA) as conn:
        conn.execute("INSERT INTO meta (key, value, updated_at) VALUES ('schema_version', '146', '2026-01-01T00:00:00Z')")
        conn.execute(
            "INSERT INTO daily_tool_packages (id, name, purpose, transport, endpoint, status, created_at, updated_at) "
            "VALUES ('tp_legacy', 'Legacy', 'test', 'remote_mcp', 'https://example.invalid', 'ready', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO daily_tool_experiences (id, package_id, body, body_sha256, status, created_at) "
            "VALUES ('ex_old', 'tp_legacy', '旧版经验', 'abc', 'published', '2026-01-02T00:00:00Z')"
        )
    return path


def test_upgrade_v146_to_v147_idempotent_and_preserves_legacy_rows(old_v146: Path):
    assert mod.upgrade(old_v146) == "upgraded"
    assert mod.upgrade(old_v146) == "already_v147"

    conn = sqlite3.connect(old_v146)
    conn.row_factory = sqlite3.Row
    try:
        ver = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()["value"]
        assert ver == "147"
        row = conn.execute("SELECT * FROM daily_tool_experiences WHERE id='ex_old'").fetchone()
        assert row["scope"] == "shared"
        assert row["author_kind"] == "user"
        assert row["revision"] == 1
        assert row["updated_at"] == "2026-01-02T00:00:00Z"
        assert row["evidence_source"] == "unverified"
    finally:
        conn.close()

    # Chain through v148 before handing to init_db version guard.
    assert load_upgrade(148).upgrade(old_v146) == "upgraded"
    assert load_upgrade(149).upgrade(old_v146) == "upgraded"
    assert load_upgrade(150).upgrade(old_v146) == "upgraded"
    assert load_upgrade(151).upgrade(old_v146) == "upgraded"
    assert load_upgrade(152).upgrade(old_v146) == "upgraded"
    assert load_upgrade(153).upgrade(old_v146) == "upgraded"
    assert load_upgrade(154).upgrade(old_v146) == "upgraded"
    assert load_upgrade(155).upgrade(old_v146) == "upgraded"
    assert load_upgrade(156).upgrade(old_v146) == "upgraded"
    assert load_upgrade(157).upgrade(old_v146) == "upgraded"
    assert load_upgrade(158).upgrade(old_v146) == "upgraded"
    init_db(old_v146)


def test_upgrade_v147_rejects_wrong_source_version(old_v146: Path):
    with sqlite3.connect(old_v146) as conn:
        conn.execute("UPDATE meta SET value='145' WHERE key='schema_version'")
        conn.commit()

    with pytest.raises(RuntimeError, match="禁止跳版"):
        mod.upgrade(old_v146)
