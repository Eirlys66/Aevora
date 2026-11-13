"""v107 → v108 迁移：只重建 runs 一张表，验的仍是**数据与约束**。

做法：先用真实链路造一份有内容的历史（人格、主题、摘要版本、一次已发布的综合任务
带着产物与来源、轮次账本、一条引用这张 run 的覆盖检查），再把它**降级**成 v107
（DDL 冻结在本文件里，取值都在 v107 的 CHECK 之内），然后跑迁移。

验四件事：数据保全、结构约束（`coverage_ready` 收得下、旧的非法仍被拒、部分唯一
索引把 `coverage_ready` 也算进"同一主题一个活任务"）、失败回滚、重复执行幂等。
另外单独验一件事：**覆盖检查表的外键在重建之后仍然有效**——它指向的就是重建的
那张表，这是这一版最容易悄悄坏掉的地方。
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

import upgrade_v108  # noqa: E402

from test_topic_digests import (  # noqa: F401 — 复用造数据工具
    FIVE_PARAGRAPHS,
    _configure,
    _create_reply,
    _judge_all,
    _later,
    _memory,
    _persona,
    _register,
    _topic,
)

# ── v107 的 runs 表：冻结快照，只作为迁移的**输入**，不跟着新结构走 ──
V107_RUNS = """
CREATE TABLE daily_topic_synthesis_runs__v107 (
    id                   TEXT PRIMARY KEY,
    persona_id           TEXT NOT NULL,
    topic_id             TEXT NOT NULL REFERENCES daily_topics (id) ON DELETE RESTRICT,
    round_no             INTEGER NOT NULL CHECK (round_no >= 1),
    attempt_no           INTEGER NOT NULL CHECK (attempt_no >= 1),
    kind                 TEXT NOT NULL DEFAULT 'create'
                         CHECK (kind IN ('create', 'update')),
    trigger              TEXT NOT NULL DEFAULT 'threshold'
                         CHECK (trigger IN ('threshold', 'retry', 'manual',
                                            'update_threshold', 'update_timeout')),
    base_revision_id     TEXT,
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
    artifact_decision    TEXT
                         CHECK (artifact_decision IN ('CREATE', 'DECLINE',
                                                      'UPDATE', 'NO_CHANGE')),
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

V107_ACTIVE_INDEX = (
    "CREATE UNIQUE INDEX uq_daily_topic_synthesis_active"
    " ON daily_topic_synthesis_runs (topic_id)"
    " WHERE status IN ('running', 'artifact_ready')"
)

RUNS_OLD = upgrade_v108.RUNS_OLD_COLUMNS


def _downgrade_to_v107(db_path: Path) -> None:
    """把当前结构降级成 v107：重建 runs（去掉 coverage_attempts 与 coverage_ready）。"""
    conn = sqlite3.connect(str(db_path), timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("BEGIN IMMEDIATE")
        columns = ", ".join(RUNS_OLD)
        conn.execute(V107_RUNS)
        conn.execute(
            f"INSERT INTO daily_topic_synthesis_runs__v107 ({columns}) "
            f"SELECT {columns} FROM daily_topic_synthesis_runs"
        )
        conn.execute("DROP INDEX IF EXISTS uq_daily_topic_synthesis_active")
        conn.execute("DROP TABLE daily_topic_synthesis_runs")
        conn.execute(
            "ALTER TABLE daily_topic_synthesis_runs__v107 RENAME TO daily_topic_synthesis_runs"
        )
        conn.execute(V107_ACTIVE_INDEX)
        conn.execute("UPDATE meta SET value='107' WHERE key='schema_version'")
        conn.execute("COMMIT")
    finally:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.close()


def _build_history(client, settings) -> dict:
    """一条完整的历史：摘要、来源、已发布任务（带产物）、一条引用它的覆盖检查。"""
    persona = _persona(client)
    _configure(client, "material_judge")
    _configure(client, "topic_digest")
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "mig8")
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
        revision_id = str(conn.execute(
            "SELECT current_revision_id FROM daily_topic_digests WHERE topic_id=?",
            (str(topic["id"]),),
        ).fetchone()[0])
        run_id = str(conn.execute(
            "SELECT id FROM daily_topic_synthesis_runs WHERE topic_id=?",
            (str(topic["id"]),),
        ).fetchone()[0])
        conn.execute("BEGIN IMMEDIATE")
        # 一条覆盖检查：它的 run_id 外键正指着要被重建的那张表。
        conn.execute(
            "INSERT INTO daily_topic_coverage_checks "
            "(id,persona_id,topic_id,run_id,base_revision_id,base_sha256,model_role,"
            "model_name,prompt_version,input_digest,item_count,covered_count,created_at) "
            "VALUES ('cov_mig',?,?,?,?,?,'material_judge','stub','topic-coverage-v1',?,"
            "1,1,?)",
            (persona["id"], str(topic["id"]), run_id, revision_id, "0" * 64,
             "1" * 64, _later(0)),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()
    return {"persona": persona, "topic": topic, "run_id": run_id,
            "revision_id": revision_id}


def _v107_copy(client, settings, tmp_path: Path) -> Path:
    _build_history(client, settings)
    _downgrade_to_v107(settings.db_path)
    target = tmp_path / "v107.db"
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


def _fingerprint(db_path: Path, table: str, columns: tuple[str, ...]) -> str:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        return upgrade_v108._fingerprint(conn, table, columns)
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


# ── 数据保全 ＋ 结构约束 ───────────────────────────────────
def test_upgrade_keeps_history_and_adds_only_the_stop_state(client, settings, tmp_path):
    db = _v107_copy(client, settings, tmp_path)
    assert _version(db) == "107"
    runs_print = _fingerprint(db, "daily_topic_synthesis_runs", RUNS_OLD)

    assert upgrade_v108.upgrade(db) == 0
    assert _version(db) == "108"

    # ① 数据保全：v107 的全部列逐行指纹不变（产物正文、冻结输入都在里面）
    assert _fingerprint(db, "daily_topic_synthesis_runs", RUNS_OLD) == runs_print
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        run = dict(conn.execute("SELECT * FROM daily_topic_synthesis_runs").fetchone())
        assert run["status"] == "published"
        assert run["artifact_decision"] == "CREATE"
        assert run["artifact_body"]
        assert json.loads(run["input_snapshot"])
        # ② 新列按 DEFAULT 填，不替历史任务编造"检查过几次"
        assert int(run["coverage_attempts"]) == 0
        # ③ 覆盖检查还在，外键仍指向重建后的表
        check = dict(conn.execute("SELECT * FROM daily_topic_coverage_checks").fetchone())
        assert check["run_id"] == run["id"]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        conn.close()

    # ④ 结构约束：新取值收得下，旧的非法取值仍被拒
    conn = sqlite3.connect(str(db), isolation_level=None)
    try:
        conn.execute(
            "UPDATE daily_topic_synthesis_runs SET status='coverage_ready', "
            "coverage_attempts=2 WHERE id=?", (run["id"],)
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE daily_topic_synthesis_runs SET status='whatever' WHERE id=?",
                (run["id"],),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE daily_topic_synthesis_runs SET coverage_attempts=-1 WHERE id=?",
                (run["id"],),
            )
    finally:
        conn.close()


def test_coverage_ready_occupies_the_one_active_run_slot(client, settings, tmp_path):
    """部分唯一索引要管住 coverage_ready：同一主题不能同时有两份活任务。"""
    db = _v107_copy(client, settings, tmp_path)
    assert upgrade_v108.upgrade(db) == 0
    conn = sqlite3.connect(str(db), isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        run = dict(conn.execute("SELECT * FROM daily_topic_synthesis_runs").fetchone())
        conn.execute(
            "UPDATE daily_topic_synthesis_runs SET status='coverage_ready' WHERE id=?",
            (run["id"],),
        )
        columns = ", ".join(RUNS_OLD)
        values = ", ".join("?" for _ in RUNS_OLD)
        payload = [run[column] for column in RUNS_OLD]
        payload[RUNS_OLD.index("id")] = "digestrun_conflict"
        payload[RUNS_OLD.index("attempt_no")] = int(run["attempt_no"]) + 1
        payload[RUNS_OLD.index("status")] = "running"
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                f"INSERT INTO daily_topic_synthesis_runs ({columns}) VALUES ({values})",
                payload,
            )
    finally:
        conn.close()


# ── 失败回滚 ───────────────────────────────────────────────
def test_failure_rolls_back_to_v107_without_half_table(client, settings, tmp_path):
    db = _v107_copy(client, settings, tmp_path)
    runs_print = _fingerprint(db, "daily_topic_synthesis_runs", RUNS_OLD)

    for step in ("runs", "index"):
        with pytest.raises(RuntimeError):
            upgrade_v108.upgrade(db, _fail_after=step)
        assert _version(db) == "107"
        assert "daily_topic_synthesis_runs__v108" not in _tables(db)
        assert _fingerprint(db, "daily_topic_synthesis_runs", RUNS_OLD) == runs_print
        conn = sqlite3.connect(str(db))
        try:
            columns = {row[1] for row in conn.execute(
                "PRAGMA table_info(daily_topic_synthesis_runs)"
            )}
        finally:
            conn.close()
        assert "coverage_attempts" not in columns


# ── 重复执行幂等 ───────────────────────────────────────────
def test_running_twice_is_idempotent(client, settings, tmp_path):
    db = _v107_copy(client, settings, tmp_path)
    assert upgrade_v108.upgrade(db) == 0
    runs_print = _fingerprint(db, "daily_topic_synthesis_runs", RUNS_OLD)
    assert upgrade_v108.upgrade(db) == 0
    assert _version(db) == "108"
    assert _fingerprint(db, "daily_topic_synthesis_runs", RUNS_OLD) == runs_print


# ── 来源版本守卫 ───────────────────────────────────────────
def test_refuses_a_db_that_is_not_v107(client, settings, tmp_path):
    """目标版本已到 → no-op；别的版本 → 拒绝。两边都不许顺手改成"最高版本"。

    注意：仓库当前基线已经不是 v108 了，所以这里先显式降级，不假设"现在的库
    正好是 v108"。否则这条用例会随基线版本号一起变成"测别的东西"。
    """
    _build_history(client, settings)
    target = tmp_path / "current.db"
    shutil.copyfile(settings.db_path, target)
    _downgrade_to_v107(target)
    assert upgrade_v108.upgrade(target) == 0     # 已经是 v108，无需升级
    conn = sqlite3.connect(str(target))
    try:
        conn.execute("UPDATE meta SET value='106' WHERE key='schema_version'")
        conn.commit()
    finally:
        conn.close()
    assert upgrade_v108.upgrade(target) == 2     # 版本不符：拒绝动手
