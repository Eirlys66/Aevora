import hashlib
import importlib.util
from pathlib import Path
import sqlite3

import pytest

from historical_schema_fixtures import read_historical_schema

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("upgrade126", ROOT / "scripts/upgrade_v126.py")
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)


@pytest.fixture
def old_v125(tmp_path):
    schema = read_historical_schema(125)
    db = tmp_path / "v125.db"
    conn = sqlite3.connect(db)
    conn.executescript(schema)
    conn.execute("INSERT INTO meta VALUES('schema_version','125','now')")
    conn.execute(
        "INSERT INTO daily_personas(id,label,ai_persona,created_at,updated_at) "
        "VALUES('p1','原人格','{}','now','now')"
    )
    conn.execute(
        "INSERT INTO daily_conversations(id,persona_id,title,created_at,updated_at) "
        "VALUES('c1','p1','原会话','now','now')"
    )
    conn.execute(
        "INSERT INTO daily_distillations(id,conversation_id,persona_id,status,retain_count,"
        "first_turn_seq,last_turn_seq,message_count,char_count,digest,scope_json,created_at,updated_at) "
        "VALUES('d1','c1','p1','failed',0,1,1,1,10,'dig1','{}','now','now')"
    )
    sha = hashlib.sha256(b"hello").hexdigest()
    conn.execute(
        "INSERT INTO daily_recall_passages(id,persona_id,source_kind,memory_id,topic_id,digest_id,"
        "entity_id,revision_id,paragraph_no,char_start,char_end,parser_version,generation,"
        "body_sha256,passage_sha256,content,state,created_at) "
        "VALUES('pas1','p1','batch','mem1',NULL,NULL,'mem1','rev1',1,0,5,'v1',1,?,?,'hello','active','now')",
        (sha, sha),
    )
    conn.execute(
        "INSERT INTO daily_recall_passage_embeddings(passage_id,model,dimensions,vector_json,"
        "passage_sha256,created_at) VALUES('pas1','emb-m',2,'[0.1,0.2]',?,'now')",
        (sha,),
    )
    conn.execute(
        "INSERT INTO daily_recall_state(persona_id,source_kind,entity_id,revision_id,updated_at) "
        "VALUES('p1','batch','mem1','rev1','now')"
    )
    conn.commit()
    conn.close()
    return db


def test_upgrade_v126_preserves_data_is_idempotent_and_enables_atomic_memory(old_v125):
    migration.upgrade(old_v125)
    migration.upgrade(old_v125)

    conn = sqlite3.connect(old_v125)
    conn.execute("PRAGMA foreign_keys=ON")
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "126"
    assert conn.execute(
        "SELECT id, output_kind, is_empty_ok FROM daily_distillations WHERE id='d1'"
    ).fetchone() == ("d1", "legacy_t1", 0)
    assert conn.execute(
        "SELECT id, source_kind, memory_id, atomic_memory_id FROM daily_recall_passages WHERE id='pas1'"
    ).fetchone() == ("pas1", "batch", "mem1", None)
    assert conn.execute(
        "SELECT passage_id, model FROM daily_recall_passage_embeddings WHERE passage_id='pas1'"
    ).fetchone() == ("pas1", "emb-m")

    sha = hashlib.sha256(b"atomic").hexdigest()
    conn.execute(
        "INSERT INTO daily_recall_passages(id,persona_id,source_kind,memory_id,topic_id,digest_id,"
        "atomic_memory_id,entity_id,revision_id,paragraph_no,char_start,char_end,parser_version,"
        "generation,body_sha256,passage_sha256,content,state,created_at) "
        "VALUES('pas2','p1','atomic_memory',NULL,NULL,NULL,'atom1','atom1','arev1',1,0,6,'v1',1,?,?,'atomic','active','now')",
        (sha, sha),
    )
    conn.execute(
        "INSERT INTO daily_recall_state(persona_id,source_kind,entity_id,revision_id,updated_at) "
        "VALUES('p1','atomic_memory','atom1','arev1','now')"
    )
    conn.commit()

    fresh = sqlite3.connect(":memory:")
    fresh.executescript((ROOT / "scripts/migrations/schema_v132.sql").read_text(encoding="utf-8"))
    for tbl in (
        "daily_atomic_memories",
        "daily_atomic_memory_revisions",
        "daily_atomic_memory_sources",
        "daily_atomic_memory_assets",
        "daily_atomic_memory_emotion_cards",
        "daily_recall_index_jobs",
        "daily_recall_passages",
        "daily_recall_state",
    ):
        assert conn.execute(f"PRAGMA table_info({tbl})").fetchall() == fresh.execute(
            f"PRAGMA table_info({tbl})"
        ).fetchall(), f"table mismatch: {tbl}"
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    conn.close()
    fresh.close()


def test_upgrade_v126_rejects_wrong_version_and_active_processing(old_v125):
    conn = sqlite3.connect(old_v125)
    conn.execute("UPDATE meta SET value='124'")
    conn.commit()
    conn.close()
    with pytest.raises(RuntimeError, match="不允许跳版"):
        migration.upgrade(old_v125)

    conn = sqlite3.connect(old_v125)
    conn.execute("UPDATE meta SET value='125'")
    conn.execute("UPDATE daily_distillations SET status='running'")
    conn.commit()
    conn.close()
    with pytest.raises(RuntimeError, match="活动处理"):
        migration.upgrade(old_v125)
