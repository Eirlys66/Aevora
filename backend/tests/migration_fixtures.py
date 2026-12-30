"""Session-cached pristine SQLite bytes for frozen migration schemas.

Each frozen ``scripts/migrations/schema_v*.sql`` is compiled into a clean SQLite
file once per pytest process, verified to have no uncheckpointed WAL, and copied
byte-for-byte into each test's isolated ``tmp_path``.

Use :func:`open_frozen_schema` when seeding fixture rows so ``PRAGMA foreign_keys = ON``
is restored on the new connection, matching the original ``executescript(schema_sql)``
behavior.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import sqlite3
import tempfile
from pathlib import Path
from typing import Iterator

ROOT = Path(__file__).parents[2]
_CACHE: dict[str, bytes] = {}


def frozen_schema_bytes(schema_name: str, *, expected_sha256: str | None = None) -> bytes:
    schema_path = ROOT / "scripts" / "migrations" / schema_name
    if expected_sha256 is not None:
        actual = hashlib.sha256(schema_path.read_bytes()).hexdigest()
        assert actual == expected_sha256, f"{schema_name} sha256 mismatch: {actual} != {expected_sha256}"
    cached = _CACHE.get(schema_name)
    if cached is not None:
        return cached
    sql = schema_path.read_text(encoding="utf-8")
    with tempfile.TemporaryDirectory(prefix="aevora-mig-tpl-") as tmp:
        tpl_path = Path(tmp) / f"{schema_name}.db"
        conn = sqlite3.connect(tpl_path)
        try:
            conn.executescript(sql)
            conn.commit()
        finally:
            conn.close()
        wal = Path(f"{tpl_path}-wal")
        assert not wal.exists() or wal.stat().st_size == 0, f"uncheckpointed WAL for {schema_name}"
        raw = tpl_path.read_bytes()
    _CACHE[schema_name] = raw
    return raw


def copy_frozen_schema(schema_name: str, dest: Path, *, expected_sha256: str | None = None) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(frozen_schema_bytes(schema_name, expected_sha256=expected_sha256))
    return dest


@contextmanager
def open_frozen_schema(
    schema_name: str, dest: Path, *, expected_sha256: str | None = None
) -> Iterator[sqlite3.Connection]:
    """Copy a cached frozen schema to ``dest`` and open a connection with foreign keys ON."""
    copy_frozen_schema(schema_name, dest, expected_sha256=expected_sha256)
    conn = sqlite3.connect(dest)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        with conn:
            yield conn
    finally:
        conn.close()


def load_upgrade(version: int):
    """Load ``scripts/upgrade_v{version}.py`` as a module."""
    import importlib.util
    path = ROOT / "scripts" / f"upgrade_v{version}.py"
    spec = importlib.util.spec_from_file_location(f"upgrade{version}", path)
    assert spec is not None and spec.loader is not None, f"cannot load {path}"
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def upgrade_after_v148(path: Path) -> None:
    """Keep historical assertions at v148, then run every published step before current startup."""
    from app.db import SCHEMA_VERSION

    for version in range(149, int(SCHEMA_VERSION) + 1):
        assert load_upgrade(version).upgrade(path) == "upgraded", version
