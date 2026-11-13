"""v116→v117 迁移回归：daily_turns 加 topic_ids、数据保全、幂等。

基线库用 c217b54（v116）的 schema.sql 原文构建——不能用 init_db 再
DROP COLUMN 模拟：SQLite 重建表会丢掉 DEFERRABLE 外键属性，行为不等价。
"""

from __future__ import annotations

import sqlite3
import subprocess
from pathlib import Path

VENV_PY = "/opt/aevora/backend/.venv/bin/python"
SCRIPT = "/opt/aevora/scripts/upgrade_v117.py"
REPO = "/opt/aevora"
V116_COMMIT = "c217b54"


def _make_v116_like(tmp: Path) -> Path:
    schema = subprocess.run(
        ["git", "-C", REPO, "show", f"{V116_COMMIT}:backend/app/schema.sql"],
        capture_output=True, text=True, check=True,
    ).stdout
    db = tmp / "mig.db"
    conn = sqlite3.connect(str(db), isolation_level=None)
    conn.executescript(schema)
    # schema.sql 不含 meta 初始行（由 init_db 写入），v116 基线手动补。
    conn.execute(
        "INSERT INTO meta (key, value, updated_at) "
        "VALUES ('schema_version', '116', datetime('now'))"
    )
    conn.execute("BEGIN")
    conn.execute(
        "INSERT INTO daily_personas (id,label,created_at,updated_at) "
        "VALUES ('p1','旧人格',datetime('now'),datetime('now'))"
    )
    conn.execute(
        "INSERT INTO daily_conversations (id,persona_id,title,created_at,updated_at) "
        "VALUES ('c1','p1','会话',datetime('now'),datetime('now'))"
    )
    conn.execute(
        "INSERT INTO daily_turns (id,conversation_id,idempotency_key,request_digest,"
        "status,user_message_id,created_at,updated_at) "
        "VALUES ('t1','c1','key-00000001','d','completed','m1',datetime('now'),datetime('now'))"
    )
    conn.execute(
        "INSERT INTO daily_source_messages (id,conversation_id,turn_id,content,created_at) "
        "VALUES ('m1','c1','t1','你好',datetime('now'))"
    )
    conn.execute("COMMIT")
    conn.execute("UPDATE meta SET value='116' WHERE key='schema_version'")
    conn.close()
    return db


def _run(db: Path) -> subprocess.CompletedProcess:
    return subprocess.run([VENV_PY, SCRIPT, str(db)], capture_output=True, text=True)


def test_upgrade_v117_adds_topic_ids_and_is_idempotent(tmp_path):
    db = _make_v116_like(tmp_path)
    conn = sqlite3.connect(str(db))
    before = conn.execute("SELECT COUNT(*) FROM daily_turns").fetchone()[0]
    conn.close()
    assert before == 1

    result = _run(db)
    assert result.returncode == 0, result.stderr

    conn = sqlite3.connect(str(db))
    version = conn.execute(
        "SELECT value FROM meta WHERE key='schema_version'"
    ).fetchone()[0]
    columns = {
        row[1] for row in conn.execute("PRAGMA table_info(daily_turns)")
    }
    after = conn.execute("SELECT COUNT(*) FROM daily_turns").fetchone()[0]
    legacy = conn.execute(
        "SELECT idempotency_key FROM daily_turns WHERE id='t1'"
    ).fetchone()[0]
    conn.close()
    assert version == "117"
    assert "topic_ids" in columns
    assert after == before  # 旧数据保全
    assert legacy == "key-00000001"

    again = _run(db)  # 幂等：重复执行直接退出
    assert again.returncode == 0
    assert "幂等" in again.stdout
