"""Batch 1 equivalence, foreign-key & isolation verification for cached frozen schemas."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from migration_fixtures import ROOT, copy_frozen_schema, open_frozen_schema

FROZEN_SCHEMAS = [
    "schema_v133.sql",
    "schema_v134.sql",
    "schema_v135.sql",
    "schema_v136.sql",
    "schema_v137.sql",
    "schema_v139.sql",
]


@pytest.mark.parametrize("schema_name", FROZEN_SCHEMAS)
def test_cached_frozen_schema_matches_direct_executescript_and_enforces_foreign_keys(
    tmp_path: Path, schema_name: str
):
    sql = (ROOT / "scripts/migrations" / schema_name).read_text(encoding="utf-8")
    direct = tmp_path / f"direct_{schema_name}.db"
    conn_direct = sqlite3.connect(direct)
    try:
        conn_direct.executescript(sql)
        direct_fk = conn_direct.execute("PRAGMA foreign_keys").fetchone()[0]
        assert direct_fk == 1
        with pytest.raises(sqlite3.IntegrityError):
            conn_direct.execute(
                "INSERT INTO daily_conversations(id, persona_id, title, created_at, updated_at) "
                "VALUES ('fk_bad', 'missing_persona', 'bad', 'now', 'now')"
            )
        direct_dump = list(conn_direct.iterdump())
    finally:
        conn_direct.close()

    cached = tmp_path / f"cached_{schema_name}.db"
    with open_frozen_schema(schema_name, cached) as conn_cached:
        cached_fk = conn_cached.execute("PRAGMA foreign_keys").fetchone()[0]
        assert cached_fk == direct_fk == 1
        with pytest.raises(sqlite3.IntegrityError):
            conn_cached.execute(
                "INSERT INTO daily_conversations(id, persona_id, title, created_at, updated_at) "
                "VALUES ('fk_bad', 'missing_persona', 'bad', 'now', 'now')"
            )
        assert conn_cached.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        cached_dump = list(conn_cached.iterdump())

    assert cached_dump == direct_dump


def test_cached_frozen_schema_copies_are_strictly_isolated(tmp_path: Path):
    copy_a = tmp_path / "a.db"
    with open_frozen_schema("schema_v134.sql", copy_a) as c:
        c.execute("INSERT INTO meta(key,value,updated_at) VALUES ('leak_marker','dirty','now')")

    copy_b = copy_frozen_schema("schema_v134.sql", tmp_path / "b.db")
    with sqlite3.connect(copy_b) as c:
        row = c.execute("SELECT value FROM meta WHERE key='leak_marker'").fetchone()
        assert row is None, "Mutation in copy A leaked into copy B"
