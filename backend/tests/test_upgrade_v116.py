"""v115→v116 迁移回归：数据保全、表重建、幂等。走 subprocess 调真实脚本。"""

from __future__ import annotations

import sqlite3
import subprocess
from pathlib import Path

from app.db import connect, init_db

VENV_PY = "/opt/aevora/backend/.venv/bin/python"
SCRIPT = "/opt/aevora/scripts/upgrade_v116.py"


def _make_v115_like(tmp: Path) -> Path:
    """用 init_db 出 v116 库，再降回 v115 形态：删新表、meta 改 115。

    v116 是纯增量，这样构造的“v115 库”结构与真实 v115 等价（新表不存在）。
    """
    db = tmp / "mig.db"
    init_db(db)
    conn = connect(db)
    with conn:
        for table in ("daily_turn_context_items", "daily_turn_attempts",
                      "daily_message_assets", "daily_assets"):
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        conn.execute("UPDATE meta SET value='115' WHERE key='schema_version'")
        conn.execute(
            "INSERT INTO daily_personas (id,label,ai_persona,user_persona,prompt_enabled,"
            "system_prompt,created_at,updated_at) VALUES ('p1','旧人格','','',0,'','2026-01-01','2026-01-01')"
        )
    conn.close()
    return db


def _run(db: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [VENV_PY, SCRIPT, str(db)],
        capture_output=True, text=True,
    )


def test_upgrade_v116_preserves_and_is_idempotent(tmp_path):
    db = _make_v115_like(tmp_path)
    conn = connect(db)
    before = conn.execute("SELECT COUNT(*) FROM daily_personas").fetchone()[0]
    conn.close()
    assert before == 1

    result = _run(db)
    assert result.returncode == 0, result.stderr

    conn = sqlite3.connect(str(db))
    version = conn.execute(
        "SELECT value FROM meta WHERE key='schema_version'"
    ).fetchone()[0]
    tables = {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    after = conn.execute("SELECT COUNT(*) FROM daily_personas").fetchone()[0]
    conn.close()
    assert version == "116"
    assert {"daily_assets", "daily_message_assets",
            "daily_turn_attempts", "daily_turn_context_items"} <= tables
    assert after == before  # 旧数据保全

    again = _run(db)  # 幂等：重复执行直接退出
    assert again.returncode == 0
    assert "幂等" in again.stdout
