"""Frozen schema_v143 -> v144 upgrade verification, atomicity, parity and idempotency."""
from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

import pytest

from app.db import init_db
from migration_fixtures import open_frozen_schema

ROOT = Path(__file__).parents[3]
FROZEN_V143_SHA = "1f0276faf0314361df00ef15fd9e69620c65d78b32b2d41498ce691a3c4f4585"

spec = importlib.util.spec_from_file_location("upgrade144", ROOT / "scripts/upgrade_v144.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


@pytest.fixture
def old_v143(tmp_path: Path) -> Path:
    path = tmp_path / "v143.db"
    with open_frozen_schema("schema_v143.sql", path, expected_sha256=FROZEN_V143_SHA) as conn:
        conn.execute("INSERT INTO meta(key, value, updated_at) VALUES ('schema_version', '143', '2026-12-19T00:00:00Z')")
        conn.execute("INSERT INTO meta(key, value, updated_at) VALUES ('preserve_key', 'keep_v143', '2026-12-19T00:00:00Z')")
    return path


def test_upgrade_v143_to_v144_parity_idempotency_and_atomic_rollback(old_v143: Path, tmp_path: Path, monkeypatch):
    with pytest.raises(RuntimeError, match="v143"):
        init_db(old_v143)

    # Atomic rollback on injected validation failure leaves source DB byte-identical.
    with sqlite3.connect(old_v143) as c:
        before_fail = list(c.iterdump())
    with monkeypatch.context() as m:
        m.setattr(mod, "_validate", lambda _c: (_ for _ in ()).throw(RuntimeError("injected_v144_error")))
        with pytest.raises(RuntimeError, match="injected_v144_error"):
            mod.upgrade(old_v143)
    with sqlite3.connect(old_v143) as c:
        assert list(c.iterdump()) == before_fail

    assert mod.upgrade(old_v143) == "upgraded"
    from migration_fixtures import load_upgrade
    assert load_upgrade(145).upgrade(old_v143) == "upgraded"
    assert load_upgrade(146).upgrade(old_v143) == "upgraded"
    assert load_upgrade(147).upgrade(old_v143) == "upgraded"
    assert load_upgrade(148).upgrade(old_v143) == "upgraded"
    fresh = tmp_path / "fresh_v148.db"
    init_db(fresh)

    with sqlite3.connect(old_v143) as c, sqlite3.connect(fresh) as n:
        assert c.execute("SELECT value FROM meta WHERE key='preserve_key'").fetchone() == ("keep_v143",)
        sql_q = "SELECT sql FROM sqlite_master WHERE name=?"
        for tbl in mod.REQUIRED_TABLES:
            c_cols = {r[1]: r[2:] for r in c.execute(f"PRAGMA table_info({tbl})")}
            n_cols = {r[1]: r[2:] for r in n.execute(f"PRAGMA table_info({tbl})")}
            assert c_cols == n_cols, tbl
        for idx in mod.REQUIRED_INDEXES:
            assert c.execute(sql_q, (idx,)).fetchone() == n.execute(sql_q, (idx,)).fetchone(), idx
        snapshot = list(c.iterdump())

    assert load_upgrade(148).upgrade(old_v143) == "already_v148"
    with sqlite3.connect(old_v143) as c:
        assert list(c.iterdump()) == snapshot
    from migration_fixtures import upgrade_after_v148
    upgrade_after_v148(old_v143)
    init_db(old_v143)


def test_upgrade_v144_rejects_version_jump(old_v143: Path):
    with sqlite3.connect(old_v143) as c:
        c.execute("UPDATE meta SET value='142' WHERE key='schema_version'")
        c.commit()
    with pytest.raises(RuntimeError, match="仅支持从 v143"):
        mod.upgrade(old_v143)
