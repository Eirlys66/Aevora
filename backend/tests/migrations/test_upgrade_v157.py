from contextlib import closing
import sqlite3

import pytest

from app.db import SCHEMA_VERSION, init_db
from migration_fixtures import load_upgrade, open_frozen_schema

upgrade = load_upgrade(157).upgrade
FROZEN = "c7de80723c6e575a1a1a7e586927c1828f9ae48fc94456848a95d220d870736f"


def seed(path, version="156"):
    with open_frozen_schema("schema_v156.sql", path, expected_sha256=FROZEN) as db:
        db.execute("INSERT INTO meta VALUES('schema_version', ?, 'now')", (version,))
        db.execute("INSERT INTO meta VALUES('preserve', 'ok', 'now')")
        db.commit()


def test_bookshop_upgrade(tmp_path):
    old, fresh = tmp_path / "old.db", tmp_path / "fresh.db"
    seed(old)
    assert upgrade(old) == "upgraded"
    assert upgrade(old) == "already_v157"
    assert load_upgrade(158).upgrade(old) == "upgraded"
    init_db(fresh)
    with closing(sqlite3.connect(old)) as db, closing(sqlite3.connect(fresh)) as other:
        assert dict(db.execute("SELECT key,value FROM meta"))["preserve"] == "ok"
        assert db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == SCHEMA_VERSION
        query = "SELECT type,name,sql FROM sqlite_master WHERE tbl_name='reading_bookshop' ORDER BY name"
        assert db.execute(query).fetchall() == other.execute(query).fetchall()
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_bookshop_no_skips_or_partial_ddl(tmp_path):
    path = tmp_path / "old.db"
    seed(path, "155")
    with pytest.raises(RuntimeError, match="禁止跳版"):
        upgrade(path)
    with sqlite3.connect(path) as db:
        db.execute("UPDATE meta SET value='156' WHERE key='schema_version'")
        db.execute("CREATE TABLE idx_reading_bookshop_book (id TEXT)")
    with pytest.raises(sqlite3.OperationalError):
        upgrade(path)
    with sqlite3.connect(path) as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='reading_bookshop'").fetchone()
        assert db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "156"
