"""Published migration inputs, independent of current schema and app initialization.

schema_v130.sql is byte-for-byte backend/app/schema.sql from
bc44caacc5dd44d7468ad8cba90bc4151c2285a5 (SCHEMA_VERSION=130).
"""
from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3
import tempfile

SCHEMA_V130 = Path(__file__).with_name('fixtures') / 'schema_v130.sql'
SCHEMA_V130_SHA256 = '4448336d743ea90ae5c28f74f85c4acb4c54e11b56fa1daca8624a6f4a31b27c'


# Frozen byte-for-byte from backend/app/schema.sql at the source commits below.
_HISTORICAL_SCHEMA_SHA256 = {
    119: "9f76283bbdfae8478310fd25ae9eacdabf3a457059b9df0607352042c9ad59e0",  # d464d90876a6474a6ee431fd09c0c755e0397719
    120: "a4767408a54c7da153678c6c69c416a7abff29dbccb9231bd676c8b792394ca1",  # 3535986d6849f480dfcd8cf9dbc3866b3ad11cbf
    121: "e40ad2e5361dbd27e5a8a281d8d63ba0fa354f0ab7fef25c22299ee7e5a83cb7",  # b123bb358aef40ce5abbca0e77ff41c669c4da9e
    122: "034d762113a7d7700a67574f15aeba9760432d724677424410e6bc967e7cae4d",  # be68537b0f8a03db14418b2b6d7e9966da001633
    123: "c19c1aa2a3bd14d1ba06dad2c9d814090a93647f35522d6a025aa656ca70797a",  # cf203575acce93da2e34f78371671b526095d971
    124: "96934e59449132d19567676ce56310c52caf3181e603a4475703b65e94185afd",  # 7811672081a2adfb43bb9f11e352ca191b8a8c77
    125: "09bdd6edb5bba51d21410b4aba18c1c44c85b92ec40179585e875d19992cf1fa",  # 196a44aa04d8d93570554b3fe69be856ae80230b
    116: "77c18cb05f758997cff0f3d35f396df035e16fa2c2b3784d11ea7cba814cff5f",  # c217b548aa59b762ae39267c53f6153fd7dfc5c4
    115: "394043b31ddbcf02b826ddb507abc7506c4eef31c2ddaa49d17b00f9d71b824a",  # 6e090eb54e225e9dd83577d48970342330a9cbee
    110: "2fb2816e2dc4f09203b668f22b0ad326bfa15db35e50e3018e7f191419b1f7b3",  # 657e4ef1e3bd19ffa5999ac85a7cd057fcc71951
    111: "fc1b8c7f13f24a8159987720da4c7b783db9942a28a106ea845bb8c8e33f5b50",  # f23eaefe5682d0602e210f7507aedf988f6cceda
    113: "ebb5673ed915e35fe20d0d3f735082ec0bc73de2f76b2ebb28b7b01dabb2ec24",  # 7bbf9f78a5e3b64bb7150d2404e561e00db26636
}


def read_historical_schema(version: int) -> str:
    """Load a pinned migration input without Git or a historical checkout."""
    path = Path(__file__).with_name("fixtures") / f"schema_v{version}.sql"
    ddl = path.read_bytes()
    assert hashlib.sha256(ddl).hexdigest() == _HISTORICAL_SCHEMA_SHA256[version], (
        f"Historical schema fixture checksum mismatch: {path.name}"
    )
    return ddl.decode("utf-8")


def create_v130(path: Path) -> Path:
    assert path.resolve().is_relative_to(Path(tempfile.gettempdir()).resolve())
    assert not path.exists()
    ddl = SCHEMA_V130.read_bytes()
    assert hashlib.sha256(ddl).hexdigest() == SCHEMA_V130_SHA256
    with closing(sqlite3.connect(path)) as conn:
        conn.execute('PRAGMA foreign_keys=ON')
        conn.executescript(ddl.decode())
        conn.execute("INSERT INTO meta(key,value,updated_at) VALUES('schema_version','130','2026-11-26T00:00:00Z')")
        conn.execute("INSERT INTO daily_personas(id,label,created_at,updated_at) VALUES('history-persona','迁移保留','2026-11-26T00:00:00Z','2026-11-26T00:00:00Z')")
        conn.execute("INSERT INTO daily_nightly_runs(id,persona_id,run_date,status,created_at,updated_at) VALUES('history-nightly','history-persona','2026-11-26','completed','2026-11-26T00:00:00Z','2026-11-26T01:00:00Z')")
        conn.commit()
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='daily_chat_display_segments'").fetchone()
        assert 'fail_count' not in {r[1] for r in conn.execute('PRAGMA table_info(daily_nightly_runs)')}
        assert conn.execute("SELECT 1 FROM sqlite_schema WHERE name='daily_material_pool'").fetchone()
    return path


def assert_wrong_version_and_incomplete_target(migration, path, *, wrong_version, target_version):
    """Shared guard scenario; each published upgrade still runs independently."""
    import pytest

    with closing(sqlite3.connect(path)) as conn:
        conn.execute("UPDATE meta SET value=? WHERE key='schema_version'", (str(wrong_version),))
        conn.commit()
    with pytest.raises(RuntimeError, match='不允许跳版'):
        migration.upgrade(path)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("UPDATE meta SET value=? WHERE key='schema_version'", (str(target_version),))
        conn.commit()
    with pytest.raises(RuntimeError, match='结构不完整'):
        migration.upgrade(path)
