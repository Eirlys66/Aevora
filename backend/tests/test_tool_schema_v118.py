"""v118 工具箱治理层的结构约束测试。

只验证"约束真的生效"，不涉及服务逻辑（目录同步、ToolSet 构建属批 2/3）。
覆盖四类最容易在实现期被悄悄放宽的约束：

* ``material_role`` 接受 ``tool_metadata``，且仍拒绝未知值；
* 包名在"存活期内唯一"，逻辑移除后可复用同名；
* 授权绑定具体工具版本（tool_id），不按名字继承；
* ``model_alias`` 只在当前有效版本内唯一，旧版本让位；
* 执行段的 ``pause_reason`` 只接受五种原因；
* ``daily_turns`` / ``daily_turn_attempts`` 的主状态 CHECK 未被本批改动。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.db import SCHEMA_VERSION, init_db

NOW = "2026-11-08T00:00:00Z"


@pytest.fixture()
def db(settings):
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(settings.db_path) + suffix)
        if p.exists():
            p.unlink()
    init_db(settings.db_path)
    conn = sqlite3.connect(str(settings.db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
    finally:
        conn.close()


def _persona(conn: sqlite3.Connection, pid: str = "persona_t") -> str:
    conn.execute(
        "INSERT INTO daily_personas (id, label, created_at, updated_at) VALUES (?,?,?,?)",
        (pid, "测试人格", NOW, NOW),
    )
    conn.commit()
    return pid


def _package(conn: sqlite3.Connection, pid: str = "pkg_1", name: str = "论坛") -> str:
    conn.execute(
        "INSERT INTO daily_tool_packages"
        " (id, name, transport, endpoint, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?)",
        (pid, name, "remote_mcp", "https://example.invalid/mcp", NOW, NOW),
    )
    conn.commit()
    return pid


def _tool(conn: sqlite3.Connection, tool_id: str, package_id: str,
          alias: str, revision: int, sha: str = "sha_a") -> str:
    conn.execute(
        "INSERT INTO daily_package_tools"
        " (id, package_id, tool_key, remote_name, model_alias, catalog_revision,"
        "  input_schema, schema_sha256, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (tool_id, package_id, "read_board", "read_board", alias, revision,
         '{"type":"object","properties":{}}', sha, NOW),
    )
    conn.commit()
    return tool_id


def test_schema_version_matches_current_runtime(db):
    """新建库与当前程序要求一致；具体旧版迁移由各迁移专项验证。"""
    row = db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    assert row[0] == SCHEMA_VERSION


def test_nine_tool_tables_exist(db):
    expected = {
        "daily_tool_packages", "daily_package_tools", "daily_persona_tool_preferences",
        "daily_tool_grants", "daily_tool_guides", "daily_tool_experiences",
        "daily_tool_segments", "daily_tool_executions", "daily_tool_approvals",
    }
    present = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert expected <= present


def test_package_table_carries_restricted_catalog(db):
    """受限工具要能被 GET 读出来，所以清单必须落库，不能只活在响应里。"""
    columns = {r[1] for r in db.execute("PRAGMA table_info(daily_tool_packages)")}
    assert "catalog_restrictions" in columns
    assert "secret_ref" in columns


def test_material_role_accepts_tool_metadata_and_still_rejects_unknown(isolated_settings):
    """只验 CHECK 约束，关外键避免为一条记录构造整条回合链路。"""
    settings = isolated_settings
    conn = sqlite3.connect(str(settings.db_path))
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        base = (
            "INSERT INTO daily_turn_context_items"
            " (id, turn_id, attempt_id, ordinal, kind, payload_json, payload_sha256,"
            "  trust_class, material_role, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)"
        )
        conn.execute(base, (
            "ctx_ok", "turn_x", "attempt_x", 0, "tool_result", "{}", "sha",
            "tool_data", "tool_metadata", NOW,
        ))
        conn.commit()

        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(base, (
                "ctx_bad", "turn_x", "attempt_x", 1, "tool_result", "{}", "sha",
                "tool_data", "tool_catalog", NOW,
            ))
    finally:
        conn.close()


def test_package_name_unique_among_live_but_reusable_after_removal(db):
    _package(db, "pkg_1", "论坛")

    with pytest.raises(sqlite3.IntegrityError):
        _package(db, "pkg_2", "论坛")

    db.execute(
        "UPDATE daily_tool_packages SET removed_at=? WHERE id='pkg_1'", (NOW,)
    )
    db.commit()

    # 逻辑移除后同名可重建。
    assert _package(db, "pkg_3", "论坛") == "pkg_3"
    live = db.execute(
        "SELECT COUNT(*) FROM daily_tool_packages WHERE name='论坛' AND removed_at IS NULL"
    ).fetchone()[0]
    assert live == 1


def test_grant_is_bound_to_tool_version_not_name(db):
    persona = _persona(db)
    _package(db)
    v1 = _tool(db, "tool_v1", "pkg_1", "pkg1_read_board", 1, "sha_v1")

    db.execute(
        "INSERT INTO daily_tool_grants"
        " (id, persona_id, tool_id, approved_sha256, action_class, granted_at)"
        " VALUES (?,?,?,?,?,?)",
        ("grant_1", persona, v1, "sha_v1", "read", NOW),
    )
    db.commit()

    # 目录升版：旧版本先退役（真实刷新流程如此），同名新版本才拿得到 alias。
    db.execute("UPDATE daily_package_tools SET retired_at=? WHERE id='tool_v1'", (NOW,))
    db.commit()
    v2 = _tool(db, "tool_v2", "pkg_1", "pkg1_read_board", 2, "sha_v2")
    granted_for_v2 = db.execute(
        "SELECT COUNT(*) FROM daily_tool_grants WHERE tool_id=? AND revoked_at IS NULL",
        (v2,),
    ).fetchone()[0]
    assert granted_for_v2 == 0

    # 同一人格对同一版本不能重复授权。
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(
            "INSERT INTO daily_tool_grants"
            " (id, persona_id, tool_id, approved_sha256, action_class, granted_at)"
            " VALUES (?,?,?,?,?,?)",
            ("grant_1b", persona, v1, "sha_v1", "read", NOW),
        )


def test_model_alias_unique_among_live_versions(db):
    _package(db)
    _tool(db, "tool_v1", "pkg_1", "pkg1_read_board", 1)

    # 新版本尚未让旧版本退役时，别名冲突。
    with pytest.raises(sqlite3.IntegrityError):
        _tool(db, "tool_v2", "pkg_1", "pkg1_read_board", 2, "sha_v2")

    db.execute("UPDATE daily_package_tools SET retired_at=? WHERE id='tool_v1'", (NOW,))
    db.commit()

    assert _tool(db, "tool_v2b", "pkg_1", "pkg1_read_board", 2, "sha_v2") == "tool_v2b"
    live = db.execute(
        "SELECT COUNT(*) FROM daily_package_tools"
        " WHERE model_alias='pkg1_read_board' AND retired_at IS NULL"
    ).fetchone()[0]
    assert live == 1


def test_catalog_revision_cannot_be_overwritten(db):
    _package(db)
    _tool(db, "tool_v1", "pkg_1", "alias_a", 1, "sha_v1")
    with pytest.raises(sqlite3.IntegrityError):
        _tool(db, "tool_dup", "pkg_1", "alias_b", 1, "sha_other")


def test_segment_pause_reason_enum(settings):
    """只验 CHECK：关外键，不为一条记录构造整条回合链路。

    ``daily_turns.user_message_id`` 与 ``daily_source_messages.turn_id`` 互相引用
    （DEFERRABLE），造真实父子行对本用例没有价值。
    """
    conn = sqlite3.connect(str(settings.db_path))
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute(
            "INSERT INTO daily_turns"
            " (id, conversation_id, idempotency_key, request_digest, status,"
            "  user_message_id, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            ("turn_1", "conv_x", "k1", "d1", "pending", "msg_x", NOW, NOW),
        )
        conn.execute(
            "INSERT INTO daily_turn_attempts"
            " (id, turn_id, attempt_no, status, created_at) VALUES (?,?,?,?,?)",
            ("attempt_1", "turn_1", 1, "running", NOW),
        )
        conn.commit()

        def insert_segment(sid: str, reason: str | None):
            conn.execute(
                "INSERT INTO daily_tool_segments"
                " (id, turn_id, attempt_id, segment_no, status, pause_reason,"
                "  owner_token, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (sid, "turn_1", "attempt_1", 1, "paused", reason, "tok", NOW, NOW),
            )
            conn.commit()

        insert_segment("seg_ok", "budget")
        with pytest.raises(sqlite3.IntegrityError):
            insert_segment("seg_bad", "quota")
    finally:
        conn.close()


def test_turn_and_attempt_status_checks_unchanged(db):
    """本批不动这两张表：paused 只在 segments 上，主状态仍为三值。"""
    turn_sql = db.execute(
        "SELECT sql FROM sqlite_master WHERE name='daily_turns'"
    ).fetchone()[0]
    attempt_sql = db.execute(
        "SELECT sql FROM sqlite_master WHERE name='daily_turn_attempts'"
    ).fetchone()[0]
    assert "'pending', 'failed', 'completed'" in turn_sql
    assert "paused" not in turn_sql
    assert "'running', 'failed', 'completed'" in attempt_sql
    assert "paused" not in attempt_sql
