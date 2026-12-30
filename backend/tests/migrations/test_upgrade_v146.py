"""Frozen schema_v145 -> v146 upgrade verification, atomicity, NULL preservation, parity and idempotency."""
from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

import pytest

from app.db import init_db
from migration_fixtures import open_frozen_schema

ROOT = Path(__file__).parents[3]
FROZEN_V145_SHA = "586858b7d7f1a1d8b62dd1ca719eca5ab8c9d92829e4bffa60e7ce7fc18c77bf"

spec = importlib.util.spec_from_file_location("upgrade146", ROOT / "scripts/upgrade_v146.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


@pytest.fixture
def old_v145(tmp_path: Path) -> Path:
    path = tmp_path / "v145.db"
    with open_frozen_schema("schema_v145.sql", path, expected_sha256=FROZEN_V145_SHA) as conn:
        conn.execute("INSERT INTO meta(key, value, updated_at) VALUES ('schema_version', '145', '2026-12-20T00:00:00Z')")
        conn.execute("INSERT INTO meta(key, value, updated_at) VALUES ('preserve_key', 'keep_v145', '2026-12-20T00:00:00Z')")
        conn.execute(
            "INSERT INTO daily_personas (id, label, created_at, updated_at) "
            "VALUES ('p1', '旧人格', '2026-12-20T00:00:00Z', '2026-12-20T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO studio_persona_controls (persona_id, enabled, daily_delegation_limit, updated_at) "
            "VALUES ('p1', 1, 5, '2026-12-20T00:00:00Z')"
        )
    return path


def test_upgrade_v145_to_v146_preserves_null_defaults_idempotency_and_rollback(old_v145: Path, tmp_path: Path, monkeypatch):
    with pytest.raises(RuntimeError, match="v145"):
        init_db(old_v145)

    # Atomic rollback on injected validation failure leaves source DB byte-identical.
    with sqlite3.connect(old_v145) as c:
        before_fail = list(c.iterdump())
    with monkeypatch.context() as m:
        m.setattr(mod, "_validate", lambda _c: (_ for _ in ()).throw(RuntimeError("injected_v146_error")))
        with pytest.raises(RuntimeError, match="injected_v146_error"):
            mod.upgrade(old_v145)
    with sqlite3.connect(old_v145) as c:
        assert list(c.iterdump()) == before_fail

    assert mod.upgrade(old_v145) == "upgraded"
    fresh = tmp_path / "fresh_v146.db"
    init_db(fresh)

    with sqlite3.connect(old_v145) as c, sqlite3.connect(fresh) as n:
        assert c.execute("SELECT value FROM meta WHERE key='preserve_key'").fetchone() == ("keep_v145",)
        # Existing persona row MUST keep codex_model = NULL and codex_reasoning_effort = NULL (NO default filled!)
        row = c.execute(
            "SELECT enabled, daily_delegation_limit, codex_model, codex_reasoning_effort "
            "FROM studio_persona_controls WHERE persona_id='p1'"
        ).fetchone()
        assert row == (1, 5, None, None)
        for tbl in ("studio_persona_controls", "studio_turns"):
            old_cols = {r[1] for r in c.execute(f"PRAGMA table_info({tbl})")}
            new_cols = {r[1] for r in n.execute(f"PRAGMA table_info({tbl})")}
            assert old_cols == new_cols, f"column mismatch on {tbl}: {old_cols} vs {new_cols}"
        snapshot = list(c.iterdump())

    assert mod.upgrade(old_v145) == "already_v146"
    with sqlite3.connect(old_v145) as c:
        assert list(c.iterdump()) == snapshot
    from migration_fixtures import load_upgrade
    assert load_upgrade(147).upgrade(old_v145) == "upgraded"
    assert load_upgrade(148).upgrade(old_v145) == "upgraded"
    from migration_fixtures import upgrade_after_v148
    upgrade_after_v148(old_v145)
    init_db(old_v145)


def test_upgrade_v146_rejects_version_jump(old_v145: Path):
    with sqlite3.connect(old_v145) as c:
        c.execute("UPDATE meta SET value='144' WHERE key='schema_version'")
        c.commit()
    with pytest.raises(RuntimeError, match="仅支持从 v145"):
        mod.upgrade(old_v145)
