"""v115→v116 迁移回归：数据保全、表重建、幂等。走 subprocess 调真实脚本。"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from pathlib import Path

from app.db import connect
from historical_schema_fixtures import read_historical_schema

VENV_PY = sys.executable
SCRIPT = str(Path(__file__).resolve().parents[3] / "scripts/upgrade_v116.py")


def _make_v115_like(tmp: Path) -> Path:
    """Build the frozen v115 schema, independent of the current runtime schema."""
    db = tmp / "mig.db"
    conn = connect(db)
    conn.executescript(read_historical_schema(115))
    with conn:
        conn.execute("INSERT INTO meta VALUES('schema_version','115','2026-01-01')")
        conn.execute(
            "INSERT INTO daily_personas (id,label,ai_persona,user_persona,"
            "created_at,updated_at) VALUES ('p1','旧人格','','','2026-01-01','2026-01-01')"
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
