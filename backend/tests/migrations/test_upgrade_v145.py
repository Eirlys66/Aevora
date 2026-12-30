"""Frozen schema_v144 -> v145 upgrade verification, atomicity, parity, constraints and idempotency."""
from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

import pytest

from app.db import init_db
from migration_fixtures import open_frozen_schema

ROOT = Path(__file__).parents[3]
FROZEN_V144_SHA = "c652024486bdb8175845ae2c67069c5e52a80c3e8b7d48b16e55d413277596fd"

spec = importlib.util.spec_from_file_location("upgrade145", ROOT / "scripts/upgrade_v145.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


@pytest.fixture
def old_v144(tmp_path: Path) -> Path:
    path = tmp_path / "v144.db"
    with open_frozen_schema("schema_v144.sql", path, expected_sha256=FROZEN_V144_SHA) as conn:
        conn.execute("INSERT INTO meta(key, value, updated_at) VALUES ('schema_version', '144', '2026-12-20T00:00:00Z')")
        conn.execute("INSERT INTO meta(key, value, updated_at) VALUES ('preserve_key', 'keep_v144', '2026-12-20T00:00:00Z')")
    return path


def test_upgrade_v144_to_v145_parity_idempotency_and_atomic_rollback(old_v144: Path, tmp_path: Path, monkeypatch):
    with pytest.raises(RuntimeError, match="v144"):
        init_db(old_v144)

    # Atomic rollback on injected validation failure leaves source DB byte-identical.
    with sqlite3.connect(old_v144) as c:
        before_fail = list(c.iterdump())
    with monkeypatch.context() as m:
        m.setattr(mod, "_validate", lambda _c: (_ for _ in ()).throw(RuntimeError("injected_v145_error")))
        with pytest.raises(RuntimeError, match="injected_v145_error"):
            mod.upgrade(old_v144)
    with sqlite3.connect(old_v144) as c:
        assert list(c.iterdump()) == before_fail

    assert mod.upgrade(old_v144) == "upgraded"
    from migration_fixtures import load_upgrade
    assert load_upgrade(146).upgrade(old_v144) == "upgraded"
    assert load_upgrade(147).upgrade(old_v144) == "upgraded"
    assert load_upgrade(148).upgrade(old_v144) == "upgraded"
    fresh = tmp_path / "fresh_v148.db"
    init_db(fresh)

    with sqlite3.connect(old_v144) as c, sqlite3.connect(fresh) as n:
        assert c.execute("SELECT value FROM meta WHERE key='preserve_key'").fetchone() == ("keep_v144",)
        sql_q = "SELECT sql FROM sqlite_master WHERE name=?"
        for tbl in mod.REQUIRED_TABLES:
            c_cols = {r[1]: r[2:] for r in c.execute(f"PRAGMA table_info({tbl})")}
            n_cols = {r[1]: r[2:] for r in n.execute(f"PRAGMA table_info({tbl})")}
            assert c_cols == n_cols, tbl
        for idx in mod.REQUIRED_INDEXES:
            assert c.execute(sql_q, (idx,)).fetchone() == n.execute(sql_q, (idx,)).fetchone(), idx
        snapshot = list(c.iterdump())

    assert load_upgrade(148).upgrade(old_v144) == "already_v148"
    with sqlite3.connect(old_v144) as c:
        assert list(c.iterdump()) == snapshot
    from migration_fixtures import upgrade_after_v148
    upgrade_after_v148(old_v144)
    init_db(old_v144)


def test_upgrade_v145_rejects_version_jump(old_v144: Path):
    with sqlite3.connect(old_v144) as c:
        c.execute("UPDATE meta SET value='143' WHERE key='schema_version'")
        c.commit()
    with pytest.raises(RuntimeError, match="仅支持从 v144"):
        mod.upgrade(old_v144)


def test_v145_studio_persona_controls_constraints(tmp_path: Path):
    db = tmp_path / "c145.db"
    init_db(db)
    conn = sqlite3.connect(db)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(
            "INSERT INTO daily_personas (id, label, created_at, updated_at) "
            "VALUES ('p1', '甲', '2026-12-20T00:00:00Z', '2026-12-20T00:00:00Z')"
        )
        # Reject out-of-range limits (0 and 11)
        for bad_limit in (0, 11):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO studio_persona_controls (persona_id, daily_delegation_limit, updated_at) "
                    "VALUES ('p1', ?, '2026-12-20T00:00:00Z')",
                    (bad_limit,),
                )
        # Reject unknown disabled_reason
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO studio_persona_controls (persona_id, enabled, disabled_reason, updated_at) "
                "VALUES ('p1', 0, 'bogus', '2026-12-20T00:00:00Z')"
            )
        # Reject unknown persona FK
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO studio_persona_controls (persona_id, updated_at) "
                "VALUES ('nonexistent', '2026-12-20T00:00:00Z')"
            )
        # Valid row succeeds
        conn.execute(
            "INSERT INTO studio_persona_controls (persona_id, enabled, daily_delegation_limit, updated_at) "
            "VALUES ('p1', 1, 10, '2026-12-20T00:00:00Z')"
        )
        conn.commit()
    finally:
        conn.close()
