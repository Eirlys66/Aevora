"""保留旧版本数据库的显式迁移拒绝与数据保全回归。"""

from __future__ import annotations

from app.db import connect, init_db


def test_old_version_database_is_rejected_without_mutation(tmp_path):
    db_path = tmp_path / "aevora.db"
    init_db(db_path)
    conn = connect(db_path)
    try:
        conn.execute("UPDATE meta SET value='22' WHERE key='schema_version'")
    finally:
        conn.close()

    import pytest

    with pytest.raises(RuntimeError, match="旧版 Aevora 数据库"):
        init_db(db_path)

    conn = connect(db_path)
    try:
        version = conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()["value"]
        tables = {
            row["name"] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
    finally:
        conn.close()
    assert version == "22", "被拒之后不许顺手把版本号改回去"
    assert {"daily_recall_state", "daily_recall_passage_embeddings", "daily_atomic_memories"} <= tables
    assert not {"daily_memory_recall_state", "daily_memory_embeddings"} & tables
