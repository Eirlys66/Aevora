"""Batch E2 tests: personal/shared scopes, permissions, revisions/rollback, evidence, dedup & secret guard."""
from __future__ import annotations

import pytest

from app.db import connect, tx
from app.errors import Conflict, Forbidden, InvalidRequest
from app.services import (
    daily_personas,
    daily_tool_experience_store as exp_store,
    daily_tool_knowledge,
    tool_packages,
)


def _setup_two_personas(settings, monkeypatch):
    pa = daily_personas.create_persona(settings, {"label": "阿青"})["id"]
    pb = daily_personas.create_persona(settings, {"label": "溯光"})["id"]
    pc = daily_personas.create_persona(settings, {"label": "未授权人格"})["id"]
    raw_tools = [
        {
            "name": "read_post",
            "description": "读取帖子",
            "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
        },
        {
            "name": "write_reply",
            "description": "回复帖子",
            "inputSchema": {"type": "object", "properties": {"body": {"type": "string"}}, "required": ["body"]},
        },
    ]
    tools, _ = tool_packages._normalize_catalog(raw_tools)
    monkeypatch.setattr(tool_packages, "_load_catalog", lambda endpoint, token="": (tools, []))
    pkg = tool_packages.add_package(
        settings,
        {
            "label": "小花园论坛",
            "summary": "读写帖子",
            "instructions": "遵守发帖规范",
            "endpoint": "https://mcp.example/garden",
            "token": "",
        },
    )
    pkg_id = pkg["id"]
    tool_packages.set_persona_package(
        settings, pa, pkg_id, enabled=True, fixed_injection=False, on_demand=True,
        allowed_tools=["read_post", "write_reply"],
    )
    tool_packages.set_persona_package(
        settings, pb, pkg_id, enabled=True, fixed_injection=False, on_demand=True,
        allowed_tools=["read_post"],
    )
    # pc has NO access to pkg_id
    return pa, pb, pc, pkg_id


def test_personal_vs_shared_permissions_and_isolation(isolated_settings, monkeypatch):
    pa, pb, pc, pkg_id = _setup_two_personas(isolated_settings, monkeypatch)

    # 1. AI saves personal experience -> immediately published, no manual approval needed
    exp_a = exp_store.save_experience(
        isolated_settings, pkg_id, "读取帖子必须传数字ID，不能传完整网址。",
        scope="personal", persona_id=pa, tool_key="read_post",
        author_kind="ai", require_persona_auth=True,
    )
    assert exp_a["status"] == "published"
    assert exp_a["scope"] == "personal"
    assert exp_a["persona_id"] == pa
    assert exp_a["evidence_source"] == "unverified"

    # 2. AI CANNOT self-publish shared experience
    with pytest.raises(InvalidRequest, match="不能自行发布共享经验"):
        exp_store.save_experience(
            isolated_settings, pkg_id, "试图私自发布共享",
            scope="shared", persona_id=pa, tool_key="read_post",
            author_kind="ai", publish_now=True,
        )

    # 3. Persona A sees exp_a; Persona B CANNOT see, revise, or retire exp_a
    q_a = exp_store.query_experiences(isolated_settings, package_id=pkg_id, for_persona_id=pa)
    q_b = exp_store.query_experiences(isolated_settings, package_id=pkg_id, for_persona_id=pb)
    assert any(i["id"] == exp_a["id"] for i in q_a["items"])
    assert not any(i["id"] == exp_a["id"] for i in q_b["items"])

    with pytest.raises(Forbidden):
        exp_store.revise_experience(
            isolated_settings, exp_a["id"], "越权修改", expected_revision=1,
            actor_kind="ai", persona_id=pb,
        )
    with pytest.raises(Forbidden):
        exp_store.retire_experience(
            isolated_settings, exp_a["id"], expected_revision=1,
            reason="越权停用", actor_kind="ai", persona_id=pb,
        )

    # 4. User promotes personal experience to independent shared copy
    shared = exp_store.publish_shared_from_personal(
        isolated_settings, exp_a["id"],
        body="公共规范：读取帖子请传纯数字ID。", actor="owner",
    )
    assert shared["scope"] == "shared"
    assert shared["status"] == "published"
    assert shared["source_experience_id"] == exp_a["id"]

    # Authorized Persona B sees shared; unauthorized Persona C does NOT
    q_b2 = exp_store.query_experiences(isolated_settings, package_id=pkg_id, for_persona_id=pb)
    q_c = exp_store.query_experiences(isolated_settings, package_id=pkg_id, for_persona_id=pc)
    assert any(i["id"] == shared["id"] for i in q_b2["items"])
    assert q_c["items"] == []

    # 5. Revising personal experience does NOT modify published shared copy; AI cannot modify shared
    revised_a = exp_store.revise_experience(
        isolated_settings, exp_a["id"], "个人补充：数字ID最稳，短链偶尔超时。",
        expected_revision=1, actor_kind="ai", persona_id=pa,
    )
    assert revised_a["revision"] == 2
    assert revised_a["has_previous"] is True
    shared_after = exp_store.get_experience_detail(isolated_settings, shared["id"])
    assert shared_after["body"] == "公共规范：读取帖子请传纯数字ID。"

    with pytest.raises(Forbidden):
        exp_store.revise_experience(
            isolated_settings, shared["id"], "AI改共享", expected_revision=1,
            actor_kind="ai", persona_id=pa,
        )


def test_revisions_optimistic_lock_rollback_retire_restore_and_dedup(isolated_settings, monkeypatch):
    pa, _, _, pkg_id = _setup_two_personas(isolated_settings, monkeypatch)

    # Idempotency key & exact body dedup
    e1 = exp_store.save_experience(
        isolated_settings, pkg_id, "第一次经验记录",
        scope="personal", persona_id=pa, tool_key="read_post",
        author_kind="ai", idempotency_key="idem-001", suggest_share=True,
    )
    assert e1["deduplicated"] is False
    assert e1.get("share_proposal_id")
    # Suggest share creates a proposed shared record (NOT auto-published)
    prop = exp_store.get_experience_detail(isolated_settings, e1["share_proposal_id"])
    assert prop["scope"] == "shared" and prop["status"] == "proposed"

    e1_replay = exp_store.save_experience(
        isolated_settings, pkg_id, "第一次经验记录",
        scope="personal", persona_id=pa, tool_key="read_post",
        author_kind="ai", idempotency_key="idem-001",
    )
    assert e1_replay["id"] == e1["id"] and e1_replay["deduplicated"] is True

    e1_dup = exp_store.save_experience(
        isolated_settings, pkg_id, "第一次经验记录",
        scope="personal", persona_id=pa, tool_key="read_post",
        author_kind="ai",
    )
    assert e1_dup["id"] == e1["id"] and e1_dup["deduplicated"] is True

    # Optimistic lock conflict on stale expected_revision
    e2 = exp_store.revise_experience(
        isolated_settings, e1["id"], "第二版经验记录",
        expected_revision=1, actor_kind="ai", persona_id=pa,
    )
    assert e2["revision"] == 2
    with pytest.raises(Conflict, match="版本冲突"):
        exp_store.revise_experience(
            isolated_settings, e1["id"], "基于旧版本覆盖",
            expected_revision=1, actor_kind="ai", persona_id=pa,
        )

    # Rollback to previous version
    rolled = exp_store.rollback_experience(
        isolated_settings, e1["id"], expected_revision=2, actor_kind="user",
    )
    assert rolled["revision"] == 3
    assert rolled["body"] == "第一次经验记录"

    # Retire & restore
    retired = exp_store.retire_experience(
        isolated_settings, e1["id"], expected_revision=3, reason="接口废弃", actor_kind="ai", persona_id=pa,
    )
    assert retired["status"] == "retired" and retired["retired_reason"] == "接口废弃"
    restored = exp_store.restore_experience(isolated_settings, e1["id"], actor="owner")
    assert restored["status"] == "published" and restored["retired_reason"] is None


def test_execution_evidence_validation_and_secret_rejection(isolated_settings, monkeypatch):
    pa, pb, _, pkg_id = _setup_two_personas(isolated_settings, monkeypatch)

    # Seed execution records in daily_tool_executions
    conn = connect(isolated_settings.db_path)
    t_read = conn.execute(
        "SELECT id FROM daily_package_tools WHERE package_id=? AND tool_key='read_post'", (pkg_id,),
    ).fetchone()["id"]
    t_write = conn.execute(
        "SELECT id FROM daily_package_tools WHERE package_id=? AND tool_key='write_reply'", (pkg_id,),
    ).fetchone()["id"]
    with tx(conn):
        conn.execute(
            "INSERT INTO daily_tool_executions (id, model_call_id, persona_id, tool_id, tool_name, args_json, args_sha256, status, created_at) "
            "VALUES ('exec_ok_a', 'call_ok_a', ?, ?, 'read_post', '{}', 'h1', 'succeeded', '2026-12-26T00:00:00Z')",
            (pa, t_read),
        )
        conn.execute(
            "INSERT INTO daily_tool_executions (id, model_call_id, persona_id, tool_id, tool_name, args_json, args_sha256, status, created_at) "
            "VALUES ('exec_ok_b', 'call_ok_b', ?, ?, 'read_post', '{}', 'h2', 'succeeded', '2026-12-26T00:00:01Z')",
            (pb, t_read),
        )
        conn.execute(
            "INSERT INTO daily_tool_executions (id, model_call_id, persona_id, tool_id, tool_name, args_json, args_sha256, status, created_at) "
            "VALUES ('exec_denied_a', 'call_denied_a', ?, ?, 'read_post', '{}', 'h3', 'denied', '2026-12-26T00:00:02Z')",
            (pa, t_read),
        )
    conn.close()

    # Valid execution -> execution_verified
    ok_exp = exp_store.save_experience(
        isolated_settings, pkg_id, "经验证：传数字ID可以稳定返回正文。",
        scope="personal", persona_id=pa, tool_key="read_post",
        author_kind="ai", evidence_call_id="call_ok_a",
    )
    assert ok_exp["evidence_execution_id"] == "exec_ok_a"
    assert ok_exp["evidence_source"] == "execution_verified"

    # Another persona's execution -> rejected
    with pytest.raises(InvalidRequest, match="其他人格"):
        exp_store.save_experience(
            isolated_settings, pkg_id, "借用他人记录",
            scope="personal", persona_id=pa, tool_key="read_post",
            author_kind="ai", evidence_call_id="call_ok_b",
        )

    # Wrong tool's execution -> rejected
    with pytest.raises(InvalidRequest, match="目标工具不匹配"):
        exp_store.save_experience(
            isolated_settings, pkg_id, "张冠李戴工具记录",
            scope="personal", persona_id=pa, tool_key="write_reply",
            author_kind="ai", evidence_call_id="call_ok_a",
        )

    # Denied execution -> rejected
    with pytest.raises(InvalidRequest, match="不能作为已验证执行依据"):
        exp_store.save_experience(
            isolated_settings, pkg_id, "把被拒操作当成验证",
            scope="personal", persona_id=pa, tool_key="read_post",
            author_kind="ai", evidence_call_id="call_denied_a",
        )

    # Nonexistent execution -> rejected
    with pytest.raises(InvalidRequest, match="不存在"):
        exp_store.save_experience(
            isolated_settings, pkg_id, "虚构执行号",
            scope="personal", persona_id=pa, tool_key="read_post",
            author_kind="ai", evidence_call_id="call_ghost_999",
        )

    # Obvious secret / token -> rejected
    with pytest.raises(InvalidRequest, match="凭据"):
        exp_store.save_experience(
            isolated_settings, pkg_id, "调用时需要带 Authorization: Bearer sk-1234567890abcdefghijklmnop",
            scope="personal", persona_id=pa, tool_key="read_post", author_kind="ai",
        )

    # Raw JSON dump -> rejected
    with pytest.raises(InvalidRequest, match="原始"):
        exp_store.save_experience(
            isolated_settings, pkg_id,
            '{"a":1,"b":2,"c":3,"d":4,"e":5,"f":6,"g":"' + "x" * 240 + '"}',
            scope="personal", persona_id=pa, tool_key="read_post", author_kind="ai",
        )
