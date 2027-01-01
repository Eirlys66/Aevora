from contextlib import closing
import sqlite3

import pytest

from app.config import Settings
from app.db import SCHEMA_VERSION, init_db
from app.services import reading_export_backup
from migration_fixtures import load_upgrade, open_frozen_schema

upgrade = load_upgrade(158).upgrade
FROZEN = "3b56f8c805108b856d7d202c82e442a9aeca917bbeb27833c0c6984112563c65"


def _seed(path, version="157"):
    with open_frozen_schema("schema_v157.sql", path, expected_sha256=FROZEN) as db:
        db.execute("INSERT INTO meta VALUES('schema_version', ?, 'now')", (version,))
        db.execute(
            "INSERT INTO daily_personas(id,label,ai_persona,created_at,updated_at) "
            "VALUES ('p1','旅伴','test','now','now')"
        )
        db.execute(
            "INSERT INTO reading_bookshop(id,persona_id,title,source,work_id,created_at) "
            "VALUES ('w_empty','p1','心愿','','','now')"
        )
        db.execute(
            "INSERT INTO reading_bookshop(id,persona_id,title,source,work_id,created_at,received_at) "
            "VALUES ('w_local','p1','本地书','local','','now','now')"
        )
        db.execute(
            "INSERT INTO reading_bookshop(id,persona_id,title,source,work_id,created_at,received_at) "
            "VALUES ('w_zh','p1','桃花源記','zh_wikisource','page:260','now','now')"
        )
        db.commit()


def test_v158_preserves_data_is_idempotent_and_matches_fresh(tmp_path):
    old, fresh = tmp_path / "old.db", tmp_path / "fresh.db"
    _seed(old)
    assert upgrade(old) == "upgraded"
    assert upgrade(old) == "already_v158"
    init_db(fresh)
    with closing(sqlite3.connect(old)) as db, closing(sqlite3.connect(fresh)) as other:
        assert db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == SCHEMA_VERSION == "158"
        rows = dict(db.execute("SELECT id,source FROM reading_bookshop").fetchall())
        assert rows == {"w_empty": "", "w_local": "local", "w_zh": "zh_wikisource"}
        query = "SELECT type,name,sql FROM sqlite_master WHERE tbl_name='reading_bookshop' ORDER BY name"
        assert db.execute(query).fetchall() == other.execute(query).fetchall()

        # 允许新开放书源 slug
        for idx, src in enumerate(("en_wikisource", "thoth_oa")):
            db.execute(
                "INSERT INTO reading_bookshop(id,persona_id,title,source,work_id,created_at) "
                "VALUES (?,'p1','书',?,'id','now')",
                (f"w_new_{idx}", src),
            )
        # 拒绝非法 source（URL / 大写 / 空格 / 超长）
        for bad in ("https://evil.invalid", "UpperCase", "bad source", "a" * 65):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(
                    "INSERT INTO reading_bookshop(id,persona_id,title,source,work_id,created_at) "
                    "VALUES ('w_bad','p1','坏',?,'id','now')",
                    (bad,),
                )
        db.commit()
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"

    # 备份恢复兼容新来源 slug
    s = Settings(
        root=tmp_path, db_path=old, projects_dir=tmp_path / "p", artifacts_dir=tmp_path / "a",
        daily_media_dir=tmp_path / "m", owner_id="owner", owner_display_name="所有者",
        owner_timezone="Asia/Shanghai", api_host="127.0.0.1", api_port=0, worker_id="w",
        frontend_dist=tmp_path / "d", debug=False, api_token="t",
        max_upload_bytes=25 * 1024 * 1024, daily_media_max_request_bytes=40 * 1024 * 1024,
        daily_media_image_estimated_tokens=1024, reading_data_dir=tmp_path / "reading",
    )
    bundle, _ = reading_export_backup.create_reading_backup_bundle(s)
    with closing(sqlite3.connect(old)) as db:
        db.execute("DELETE FROM reading_bookshop")
        db.commit()
    reading_export_backup.restore_reading_backup_bundle(s, bundle, confirm=True)
    with closing(sqlite3.connect(old)) as db:
        sources = {r[0] for r in db.execute("SELECT source FROM reading_bookshop").fetchall()}
        assert {"", "local", "zh_wikisource", "en_wikisource", "thoth_oa"} <= sources


def test_v158_no_skips_and_rollback_on_failure(tmp_path):
    path = tmp_path / "old.db"
    _seed(path, "156")
    with pytest.raises(RuntimeError, match="禁止跳版"):
        upgrade(path)
    with sqlite3.connect(path) as db:
        db.execute("UPDATE meta SET value='157' WHERE key='schema_version'")
        db.execute("CREATE TABLE reading_bookshop__v158 (id TEXT)")
        db.commit()
    with pytest.raises(sqlite3.OperationalError):
        upgrade(path)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "157"
        assert db.execute("SELECT COUNT(*) FROM reading_bookshop").fetchone()[0] == 3
