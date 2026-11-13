"""补 v113 → v114 迁移回归：重建表保全数据、触发器重建、reflection 渠道可用。"""

import sqlite3
import subprocess
import sys
from pathlib import Path


def test_upgrade_v114_from_v113_preserves_data(tmp_path):
    v113_schema = subprocess.run(
        ["git", "show", "7bbf9f7:backend/app/schema.sql"],
        capture_output=True, text=True, check=True, cwd="/opt/aevora",
    ).stdout
    db_path = tmp_path / "v113.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(v113_schema)
    conn.execute(
        "INSERT INTO meta (key,value,updated_at) "
        "VALUES ('schema_version','113','2026-01-01T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO daily_personas (id,label,created_at,updated_at) "
        "VALUES ('p1','旧人格','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO daily_self_awareness (id,persona_id,title,status,origin,"
        "created_at,updated_at) "
        "VALUES ('t3_1','p1','旧认知','active','chat','2026-01-01T00:00:00Z',"
        "'2026-01-01T00:00:00Z')"
    )
    sha = "a" * 64
    conn.execute(
        "INSERT INTO daily_self_awareness_revisions (id,self_awareness_id,persona_id,"
        "revision_no,title,relative_path,sha256,body_chars,request_digest,"
        "idempotency_key,state,created_at) "
        "VALUES ('rev_1','t3_1','p1',1,'旧认知','x.md',?,10,'d','k000000001',"
        "'current','2026-01-01T00:00:00Z')", (sha,),
    )
    conn.execute(
        "UPDATE daily_self_awareness SET current_revision_id='rev_1' WHERE id='t3_1'"
    )
    conn.commit()
    # 触发器在场（挂在 revisions 表、正文引用本表——迁移最容易踩的就是它）
    triggers = {str(row[0]) for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='trigger'")}
    assert "trg_daily_self_awareness_minimum_sources" in triggers
    conn.close()

    script = Path("/opt/aevora/scripts/upgrade_v114.py")
    for _round in range(2):
        result = subprocess.run([sys.executable, str(script), str(db_path)],
                                capture_output=True, text=True)
        assert result.returncode == 0, result.stderr

    conn = sqlite3.connect(str(db_path))
    try:
        version = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]
        kept = conn.execute("SELECT id,origin FROM daily_self_awareness").fetchall()
        revision = conn.execute(
            "SELECT current_revision_id FROM daily_self_awareness WHERE id='t3_1'"
        ).fetchone()[0]
        triggers = {str(row[0]) for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger'")}
        # reflection 渠道真正可用：建一条带卡片出处的条目走完整链路
        conn.execute(
            "INSERT INTO daily_memories (id,persona_id,title,status,created_at,updated_at) "
            "VALUES ('m1','p1','旧记忆','active','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO daily_emotion_cards (id,persona_id,title,status,card_type,"
            "current_revision_id,created_at,updated_at) "
            "VALUES ('c1','p1','反思卡','active','reflection',NULL,"
            "'2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')"
        )
    finally:
        conn.close()
    assert version == "114"
    assert kept == [("t3_1", "chat")]
    assert revision == "rev_1"
    assert "trg_daily_self_awareness_minimum_sources" in triggers
