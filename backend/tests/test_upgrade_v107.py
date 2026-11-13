"""v106 → v107 迁移：两张表要重建，所以验的是**数据与约束**，不是 DDL 文本。

做法：先用真实链路造一份有内容的历史（人格、主题、摘要版本、来源、一次已发布的
综合任务带着产物、两行轮次账本、一条人工操作），再把它**降级**成 v106（DDL 冻结在
本文件里，取值都在 v106 的 CHECK 之内），然后跑迁移。

验四件事：数据保全、结构约束（新的收得下、旧的非法仍被拒）、失败回滚、重复执行幂等。
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest

from app.db import connect
from app.services import daily_topic_digests

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import upgrade_v107  # noqa: E402

from test_topic_digests import (  # noqa: F401 — 复用造数据工具
    FIVE_PARAGRAPHS,
    _configure,
    _create_reply,
    _judge_all,
    _later,
    _memory,
    _persona,
    _register,
    _rows,
    _topic,
)

# ── v106 的两张表：冻结快照，只作为迁移的**输入**，不跟着新结构走 ──
V106_RUNS = """
CREATE TABLE daily_topic_synthesis_runs__v106 (
    id                   TEXT PRIMARY KEY,
    persona_id           TEXT NOT NULL,
    topic_id             TEXT NOT NULL REFERENCES daily_topics (id) ON DELETE RESTRICT,
    round_no             INTEGER NOT NULL CHECK (round_no >= 1),
    attempt_no           INTEGER NOT NULL CHECK (attempt_no >= 1),
    trigger              TEXT NOT NULL DEFAULT 'threshold'
                         CHECK (trigger IN ('threshold', 'retry', 'manual')),
    input_digest         TEXT NOT NULL CHECK (length(input_digest) = 64),
    input_snapshot       TEXT NOT NULL,
    material_count       INTEGER NOT NULL DEFAULT 0 CHECK (material_count >= 0),
    input_chars          INTEGER NOT NULL DEFAULT 0 CHECK (input_chars >= 0),
    model_role           TEXT NOT NULL DEFAULT 'topic_digest',
    model_name           TEXT NOT NULL DEFAULT '',
    prompt_version       TEXT NOT NULL DEFAULT '',
    status               TEXT NOT NULL DEFAULT 'running'
                         CHECK (status IN ('running', 'artifact_ready', 'published',
                                           'declined', 'failed', 'aborted',
                                           'expired_pending', 'discarded')),
    token                TEXT NOT NULL,
    lease_until          TEXT NOT NULL,
    artifact_decision    TEXT CHECK (artifact_decision IN ('CREATE', 'DECLINE')),
    artifact_json        TEXT,
    artifact_body        TEXT,
    artifact_revision_id TEXT,
    artifact_path        TEXT,
    artifact_sha256      TEXT,
    artifact_chars       INTEGER,
    result_digest_revision_id TEXT,
    error                TEXT,
    reason               TEXT,
    started_at           TEXT NOT NULL,
    finished_at          TEXT,
    UNIQUE (topic_id, round_no, attempt_no),
    CHECK (json_valid(input_snapshot)),
    CHECK (artifact_json IS NULL OR json_valid(artifact_json))
);
"""

V106_ROUNDS = """
CREATE TABLE daily_topic_rounds__v106 (
    id            TEXT PRIMARY KEY,
    persona_id    TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    topic_id      TEXT NOT NULL REFERENCES daily_topics (id) ON DELETE RESTRICT,
    round_no      INTEGER NOT NULL CHECK (round_no >= 1),
    started_at    TEXT NOT NULL,
    expires_at    TEXT NOT NULL,
    closed_at     TEXT,
    close_reason  TEXT CHECK (close_reason IN ('published', 'released_expired',
                                              'declined', 'reopened_manually',
                                              'new_material_after_archive')),
    close_detail  TEXT NOT NULL DEFAULT '',
    member_count  INTEGER NOT NULL DEFAULT 0 CHECK (member_count >= 0),
    opened_op_id  TEXT,
    closed_op_id  TEXT,
    UNIQUE (topic_id, round_no)
);
"""

V106_SOURCES = """
CREATE TABLE daily_topic_digest_sources__v106 (
    id                   TEXT PRIMARY KEY,
    revision_id          TEXT NOT NULL
                         REFERENCES daily_topic_digest_revisions (id) ON DELETE RESTRICT,
    persona_id           TEXT NOT NULL,
    topic_id             TEXT NOT NULL,
    material_id          TEXT NOT NULL REFERENCES daily_material_pool (id) ON DELETE RESTRICT,
    material_revision_id TEXT NOT NULL,
    judgement_id         TEXT NOT NULL
                         REFERENCES daily_material_judgements (id) ON DELETE RESTRICT,
    disposition_id       TEXT,
    cited_paragraphs     TEXT NOT NULL,
    created_at           TEXT NOT NULL,
    UNIQUE (revision_id, material_id),
    CHECK (json_valid(cited_paragraphs))
);
"""

RUNS_OLD = upgrade_v107.RUNS_OLD_COLUMNS
ROUNDS_OLD = upgrade_v107.ROUNDS_OLD_COLUMNS


def _downgrade_to_v106(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path), timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DROP TABLE IF EXISTS daily_topic_coverage_items")
        conn.execute("DROP TABLE IF EXISTS daily_topic_coverage_checks")
        conn.execute("DROP INDEX IF EXISTS uq_daily_topic_rounds_open_update")
        conn.execute(V106_RUNS)
        columns = ", ".join(RUNS_OLD)
        conn.execute(
            f"INSERT INTO daily_topic_synthesis_runs__v106 ({columns}) "
            f"SELECT {columns} FROM daily_topic_synthesis_runs"
        )
        conn.execute("DROP TABLE daily_topic_synthesis_runs")
        conn.execute(
            "ALTER TABLE daily_topic_synthesis_runs__v106 RENAME TO daily_topic_synthesis_runs"
        )
        conn.execute(upgrade_v107.ACTIVE_INDEX)
        conn.execute(V106_ROUNDS)
        columns = ", ".join(ROUNDS_OLD)
        conn.execute(
            f"INSERT INTO daily_topic_rounds__v106 ({columns}) "
            f"SELECT {columns} FROM daily_topic_rounds"
        )
        conn.execute("DROP TABLE daily_topic_rounds")
        conn.execute("ALTER TABLE daily_topic_rounds__v106 RENAME TO daily_topic_rounds")
        conn.execute(
            "CREATE INDEX idx_daily_topic_rounds_topic"
            " ON daily_topic_rounds (persona_id, topic_id, round_no DESC)"
        )
        # 来源表也要重建：carried_from_revision_id 是外键列，SQLite 不让直接 DROP。
        source_columns = (
            "id", "revision_id", "persona_id", "topic_id", "material_id",
            "material_revision_id", "judgement_id", "disposition_id",
            "cited_paragraphs", "created_at",
        )
        columns = ", ".join(source_columns)
        conn.execute(V106_SOURCES)
        conn.execute(
            f"INSERT INTO daily_topic_digest_sources__v106 ({columns}) "
            f"SELECT {columns} FROM daily_topic_digest_sources"
        )
        conn.execute("DROP TABLE daily_topic_digest_sources")
        conn.execute(
            "ALTER TABLE daily_topic_digest_sources__v106 RENAME TO daily_topic_digest_sources"
        )
        conn.execute("UPDATE meta SET value='106' WHERE key='schema_version'")
        conn.execute("COMMIT")
    finally:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.close()


def _build_history(client, settings) -> dict:
    """一条完整的历史：摘要、来源、已发布任务（带产物）、两行轮次账本。"""
    persona = _persona(client)
    _configure(client, "material_judge")
    _configure(client, "topic_digest")
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "mig")
    material = _register(settings, persona["id"], memory)
    _judge_all(settings, persona["id"], "周末买菜")
    out = daily_topic_digests.run_synthesis(
        settings, persona_id=persona["id"],
        request_model=lambda profile, messages: _create_reply(
            [{"material_id": material["id"], "paragraphs": [1, 2, 3]}],
            body="第一版摘要正文：买菜、做饭、收拾厨房。",
        ),
        now=_later(0),
    )
    assert out["status"] == "published", out
    topic = _topic(settings, persona["id"], "周末买菜")

    conn = connect(settings.db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        # 一条人工操作 + 一行由它开出来的第二轮：迁移要能保住这条关联。
        conn.execute(
            "INSERT INTO daily_topic_manual_ops "
            "(id,persona_id,topic_id,kind,idempotency_key,state,request,result,note,"
            "created_at,finished_at) VALUES ('manualop_mig',?,?,'reopen_round','mig-key',"
            "'done','{}','{\"round_no\":2}','迁移测试',?,?)",
            (persona["id"], topic["id"], _later(0), _later(0)),
        )
        conn.execute(
            "INSERT INTO daily_topic_rounds "
            "(id,persona_id,topic_id,round_no,started_at,expires_at,closed_at,"
            "close_reason,close_detail,member_count,opened_op_id) "
            "VALUES ('topicround_mig2',?,?,2,?,?,?,'reopened_manually','人工重开',0,"
            "'manualop_mig')",
            (persona["id"], topic["id"], _later(0), _later(14), _later(1)),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()
    return {"persona": persona, "topic": topic, "digest": out}


def _v106_copy(client, settings, tmp_path: Path) -> Path:
    _build_history(client, settings)
    _downgrade_to_v106(settings.db_path)
    target = tmp_path / "v106.db"
    shutil.copyfile(settings.db_path, target)
    return target


def _version(db_path: Path) -> str:
    conn = sqlite3.connect(str(db_path))
    try:
        return str(conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()[0])
    finally:
        conn.close()


def _tables(db_path: Path) -> set[str]:
    conn = sqlite3.connect(str(db_path))
    try:
        return {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
    finally:
        conn.close()


def _fingerprint(db_path: Path, table: str, columns: tuple[str, ...]) -> str:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        return upgrade_v107._fingerprint(conn, table, columns)
    finally:
        conn.close()


# ── 数据保全 ＋ 结构约束 ───────────────────────────────────
def test_upgrade_keeps_history_and_relaxes_only_the_checks(client, settings, tmp_path):
    db = _v106_copy(client, settings, tmp_path)
    assert _version(db) == "106"

    runs_print = _fingerprint(db, "daily_topic_synthesis_runs", RUNS_OLD)
    rounds_print = _fingerprint(db, "daily_topic_rounds", ROUNDS_OLD)
    conn = sqlite3.connect(str(db))
    before = {
        "runs": conn.execute("SELECT COUNT(*) FROM daily_topic_synthesis_runs").fetchone()[0],
        "rounds": conn.execute("SELECT COUNT(*) FROM daily_topic_rounds").fetchone()[0],
        "sources": conn.execute("SELECT COUNT(*) FROM daily_topic_digest_sources").fetchone()[0],
        "ops": conn.execute("SELECT COUNT(*) FROM daily_topic_manual_ops").fetchone()[0],
    }
    assert before["runs"] == 1 and before["rounds"] == 2 and before["sources"] == 1
    conn.close()

    assert upgrade_v107.upgrade(db) == 0
    assert _version(db) == "107"

    # ① 数据保全：行数、主键、原有列的逐行指纹都不变（产物正文、冻结输入都在里面）
    assert _fingerprint(db, "daily_topic_synthesis_runs", RUNS_OLD) == runs_print
    assert _fingerprint(db, "daily_topic_rounds", ROUNDS_OLD) == rounds_print
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM daily_topic_synthesis_runs"
        ).fetchone()[0] == before["runs"]
        assert conn.execute(
            "SELECT COUNT(*) FROM daily_topic_rounds"
        ).fetchone()[0] == before["rounds"]
        assert conn.execute(
            "SELECT COUNT(*) FROM daily_topic_digest_sources"
        ).fetchone()[0] == before["sources"]
        assert conn.execute(
            "SELECT COUNT(*) FROM daily_topic_manual_ops"
        ).fetchone()[0] == before["ops"]

        run = dict(conn.execute("SELECT * FROM daily_topic_synthesis_runs").fetchone())
        assert run["kind"] == "create"           # 新列按 DEFAULT 填，不补造历史
        assert run["base_revision_id"] is None
        assert run["artifact_decision"] == "CREATE"
        assert run["artifact_body"]              # 产物正文还在
        assert json.loads(run["input_snapshot"])
        assert run["result_digest_revision_id"]

        rounds = [dict(row) for row in conn.execute(
            "SELECT * FROM daily_topic_rounds ORDER BY round_no"
        )]
        assert [row["kind"] for row in rounds] == ["candidate", "candidate"]
        assert rounds[0]["close_reason"] == "published"
        assert rounds[1]["close_reason"] == "reopened_manually"
        assert rounds[1]["opened_op_id"] == "manualop_mig"
        assert rounds[1]["closed_at"]

        source = dict(conn.execute("SELECT * FROM daily_topic_digest_sources").fetchone())
        assert source["carried_from_revision_id"] is None

        # ② 结构约束：新的收得下
        conn.execute(
            "INSERT INTO daily_topic_rounds "
            "(id,persona_id,topic_id,round_no,kind,started_at,expires_at) "
            "VALUES ('round_upd',?,?,3,'update',?,?)",
            (run["persona_id"], run["topic_id"], _later(0), _later(7)),
        )
        conn.execute(
            "UPDATE daily_topic_rounds SET closed_at=?, close_reason='updated' "
            "WHERE id='round_upd'", (_later(1),),
        )
        conn.execute(
            "INSERT INTO daily_topic_synthesis_runs "
            "(id,persona_id,topic_id,round_no,attempt_no,kind,trigger,base_revision_id,"
            "input_digest,input_snapshot,status,token,lease_until,artifact_decision,"
            "started_at) "
            "VALUES ('run_upd',?,?,3,1,'update','update_timeout',?,'"
            + "0" * 64 + "','{}','artifact_ready','tok',?, 'UPDATE', ?)",
            (run["persona_id"], run["topic_id"], run["result_digest_revision_id"],
             _later(1), _later(0)),
        )
        # 旧的非法取值仍然被拒：放宽的是取值集合，不是把 CHECK 删了。
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE daily_topic_rounds SET close_reason='whatever' WHERE id='round_upd'"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE daily_topic_synthesis_runs SET artifact_decision='BOGUS'")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE daily_topic_synthesis_runs SET trigger='whatever'")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO daily_topic_rounds "
                "(id,persona_id,topic_id,round_no,kind,started_at,expires_at) "
                "VALUES ('round_bad',?,?,9,'bogus',?,?)",
                (run["persona_id"], run["topic_id"], _later(0), _later(7)),
            )
        conn.rollback()

        # ③ 覆盖检查两张表建好了，且是空的（本批只建不写）
        assert {"daily_topic_coverage_checks", "daily_topic_coverage_items"} <= _tables(db)
        assert conn.execute(
            "SELECT COUNT(*) FROM daily_topic_coverage_checks"
        ).fetchone()[0] == 0
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        conn.close()


# ── 失败回滚 ───────────────────────────────────────────────
@pytest.mark.parametrize("step", ["runs", "rounds", "sources", "coverage"])
def test_upgrade_failure_leaves_v106_intact(client, settings, tmp_path, step):
    db = _v106_copy(client, settings, tmp_path)
    runs_print = _fingerprint(db, "daily_topic_synthesis_runs", RUNS_OLD)
    rounds_print = _fingerprint(db, "daily_topic_rounds", ROUNDS_OLD)

    with pytest.raises(RuntimeError):
        upgrade_v107.upgrade(db, _fail_after=step)

    assert _version(db) == "106"
    tables = _tables(db)
    assert not any(name.endswith("__v107") for name in tables), tables
    assert "daily_topic_coverage_checks" not in tables
    assert _fingerprint(db, "daily_topic_synthesis_runs", RUNS_OLD) == runs_print
    assert _fingerprint(db, "daily_topic_rounds", ROUNDS_OLD) == rounds_print
    conn = sqlite3.connect(str(db))
    try:
        columns = [row[1] for row in conn.execute(
            "PRAGMA table_info(daily_topic_digest_sources)"
        )]
        if step in {"runs", "rounds"}:
            assert "carried_from_revision_id" not in columns
    finally:
        conn.close()


# ── 重复执行幂等 ───────────────────────────────────────────
def test_upgrade_is_idempotent(client, settings, tmp_path):
    db = _v106_copy(client, settings, tmp_path)
    assert upgrade_v107.upgrade(db) == 0
    runs_print = _fingerprint(db, "daily_topic_synthesis_runs", RUNS_OLD)
    rounds_print = _fingerprint(db, "daily_topic_rounds", ROUNDS_OLD)

    assert upgrade_v107.upgrade(db) == 0
    assert _version(db) == "107"
    assert _fingerprint(db, "daily_topic_synthesis_runs", RUNS_OLD) == runs_print
    assert _fingerprint(db, "daily_topic_rounds", ROUNDS_OLD) == rounds_print


def test_upgrade_refuses_unknown_source_version(client, settings, tmp_path):
    db = _v106_copy(client, settings, tmp_path)
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("UPDATE meta SET value='105' WHERE key='schema_version'")
        conn.commit()
    finally:
        conn.close()
    assert upgrade_v107.upgrade(db) == 2
    assert _version(db) == "105"
