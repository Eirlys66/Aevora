"""Schema v154 -> v155 explicit migration test (Phase 4C bidirectional invitations)."""

from __future__ import annotations

import hashlib
import importlib.util
import sqlite3
from pathlib import Path

import pytest

from app.db import SCHEMA_VERSION, init_db

V154_SHA256 = "d4127ad21322d164339b1dd3a7e94c9b600e8c82bc4168159fd285301993a70f"


def _load_upgrade_v155(repo_root: Path):
    spec = importlib.util.spec_from_file_location("upgrade_v155", repo_root / "scripts/upgrade_v155.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _schema_signature(conn: sqlite3.Connection) -> dict[str, set[str]]:
    tables = {
        str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
    }
    indexes = {
        str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'")
    }
    return {"tables": tables, "indexes": indexes}


def test_upgrade_v154_to_v155_and_idempotent(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[3]
    v154_sql = repo_root / "scripts/migrations/schema_v154.sql"
    assert hashlib.sha256(v154_sql.read_bytes()).hexdigest() == V154_SHA256

    upgraded_db = tmp_path / "upgraded.db"
    conn = sqlite3.connect(upgraded_db)
    conn.executescript(v154_sql.read_text(encoding="utf-8"))
    conn.execute(
        "INSERT INTO meta (key, value, updated_at) VALUES ('schema_version', '154', '2026-12-27T00:00:00Z') "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
    )
    conn.commit()
    conn.close()

    upg = _load_upgrade_v155(repo_root)
    assert upg.upgrade(upgraded_db) == "upgraded"
    assert upg.upgrade(upgraded_db) == "already_v155"

    fresh_db = tmp_path / "fresh.db"
    init_db(fresh_db)
    assert int(SCHEMA_VERSION) >= 155

    with sqlite3.connect(upgraded_db) as c_upg, sqlite3.connect(fresh_db) as c_fresh:
        assert c_upg.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "155"
        spec156 = importlib.util.spec_from_file_location("upgrade_v156", repo_root / "scripts/upgrade_v156.py")
        upg156 = importlib.util.module_from_spec(spec156)
        spec156.loader.exec_module(upg156)
        assert upg156.upgrade(upgraded_db) == "upgraded"
        from migration_fixtures import load_upgrade
        assert load_upgrade(157).upgrade(upgraded_db) == "upgraded"
        assert load_upgrade(158).upgrade(upgraded_db) == "upgraded"
        assert _schema_signature(c_upg) == _schema_signature(c_fresh)
        assert c_upg.execute("PRAGMA foreign_key_check").fetchall() == []
        assert c_upg.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_upgrade_v155_rejects_wrong_version(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[3]
    bad_db = tmp_path / "bad.db"
    conn = sqlite3.connect(bad_db)
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)")
    conn.execute("INSERT INTO meta VALUES ('schema_version', '153', '2026-12-27T00:00:00Z')")
    conn.commit()
    conn.close()

    upg = _load_upgrade_v155(repo_root)
    with pytest.raises(RuntimeError, match="禁止跳版"):
        upg.upgrade(bad_db)
