"""Targeted audit-fix regression tests for P1-1, P1-2, P2-3, P2-4, and P2-5."""
from __future__ import annotations

import json
import uuid

import pytest

from app.db import connect, tx
from app.errors import Conflict, Forbidden, InvalidRequest
from app.services import (
    daily_external_tools,
    daily_personas,
    daily_tool_dispatch,
    daily_tool_experience_store as exp_store,
    daily_tool_knowledge,
    daily_toolset,
    notification_attention,
    tool_packages,
)
from test_daily_toolset_batch2 import _body, _call


def _setup_env(settings, monkeypatch):
    pa = daily_personas.create_persona(settings, {"label": "阿青"})["id"]
    pb = daily_personas.create_persona(settings, {"label": "溯光"})["id"]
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
            "label": f"小花园论坛-{uuid.uuid4().hex[:6]}",
            "summary": "读写帖子",
            "instructions": "遵守论坛规范",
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
        allowed_tools=["read_post", "write_reply"],
    )
    return pa, pb, pkg_id


def test_p1_shared_experience_never_leaks_previous_body_or_internal_fields_to_other_persona(
    client, settings, monkeypatch,
):
    pa, pb, pkg_id = _setup_env(settings, monkeypatch)
    orig_marker = "SECRET_ORIG_PERSONAL_DRAFT_9911"
    approved_marker = "CLEAN_APPROVED_SHARED_BODY_2288"

    # Persona A saves personal experience with suggest_share=True
    saved = exp_store.save_experience(
        settings, pkg_id, f"发帖技巧：{orig_marker}",
        scope="personal", persona_id=pa, tool_key="read_post",
        author_kind="ai", suggest_share=True, idempotency_key="idem-secret-key-01",
    )
    proposal_id = saved["share_proposal_id"]

    # User edits the pending shared proposal to strip personal text, then approves & publishes
    revised_prop = exp_store.revise_experience(
        settings, proposal_id, f"通用技巧：{approved_marker}",
        expected_revision=1, actor_kind="user",
    )
    daily_tool_knowledge.review_experience(
        settings, proposal_id, publish=True, actor="owner",
        expected_sha256=revised_prop["body_sha256"],
    )

    # 1. Persona B calls list_tool_experiences via model tool dispatcher
    raw_model_out = daily_tool_dispatch._execute_memory_tool(
        settings, pb, "turn_b", 1, "list_tool_experiences",
        {"package_id": pkg_id, "tool_name": "read_post", "status": "all"},
        set(), {"used": 0},
    )
    serialized = json.dumps(raw_model_out, ensure_ascii=False)
    assert approved_marker in serialized
    assert orig_marker not in serialized
    for forbidden_key in (
        "previous_body", "previous_body_sha256", "source_experience_id",
        "evidence_execution_id", "idempotency_key", "reviewed_by",
        "reviewed_at", "author_persona_id", saved["id"],
    ):
        assert forbidden_key not in serialized, f"Leaked {forbidden_key} to Persona B"

    # 2. describe_load, describe_schema, and failure related_experiences for Persona B also never leak
    load_out = json.dumps(daily_toolset.describe_load(settings, pb, pkg_id, ["read_post"]), ensure_ascii=False)
    schema_out = json.dumps(daily_toolset.describe_schema(settings, pb, "read_post", pkg_id), ensure_ascii=False)
    assert approved_marker in load_out and orig_marker not in load_out
    assert approved_marker in schema_out and orig_marker not in schema_out

    ts_b = daily_toolset.build_toolset(settings, pb)
    fail_out = daily_external_tools._run_external_tool(
        settings, pb, "unused", "unused",
        _call("call_package_tool", {"package_id": pkg_id, "tool_name": "read_post", "arguments": {"id": 123}}),
        toolset=ts_b, loaded={},
    )
    assert approved_marker in fail_out and orig_marker not in fail_out

    # 3. User management API STILL retains previous_body & source_experience_id for admin review/rollback
    admin_detail = client.get(f"/api/daily/tool-experiences/{proposal_id}").json()
    assert orig_marker in (admin_detail["previous_body"] or "")
    assert admin_detail["source_experience_id"] == saved["id"]
    assert admin_detail["has_previous"] is True


def test_p1_revoked_grant_or_disabled_package_blocks_all_model_experience_queries_and_mutations(
    client, settings, monkeypatch,
):
    pa, pb, pkg_id = _setup_env(settings, monkeypatch)
    exp_read = exp_store.save_experience(
        settings, pkg_id, "read_post 专属经验",
        scope="personal", persona_id=pa, tool_key="read_post", author_kind="ai",
    )
    exp_write = exp_store.save_experience(
        settings, pkg_id, "write_reply 专属经验",
        scope="personal", persona_id=pa, tool_key="write_reply", author_kind="ai",
    )
    # Retire write_reply experience so we verify still-authorized tool CAN read its own retired history
    exp_store.retire_experience(settings, exp_write["id"], reason="测试历史", actor_kind="ai", persona_id=pa)

    # 1. Revoke single tool read_post (keep write_reply authorized)
    tool_packages.set_persona_package(
        settings, pa, pkg_id, enabled=True, fixed_injection=False, on_demand=True,
        allowed_tools=["write_reply"],
    )
    for st in ("active", "all", "retired", "stale", "inactive"):
        res = daily_tool_dispatch._execute_memory_tool(
            settings, pa, "t1", 1, "list_tool_experiences",
            {"package_id": pkg_id, "status": st}, set(), {"used": 0},
        )
        assert not any(it["id"] == exp_read["id"] for it in res["items"]), f"Revoked tool leaked under status={st}"

    # Still-authorized write_reply CAN query its own retired history
    res_hist = daily_tool_dispatch._execute_memory_tool(
        settings, pa, "t1", 2, "list_tool_experiences",
        {"package_id": pkg_id, "tool_name": "write_reply", "status": "all"}, set(), {"used": 0},
    )
    assert any(it["id"] == exp_write["id"] for it in res_hist["items"])

    # AI cannot revise or retire experience of a revoked tool
    with pytest.raises(Forbidden):
        daily_tool_dispatch._execute_memory_tool(
            settings, pa, "t1", 3, "revise_tool_experience",
            {"experience_id": exp_read["id"], "expected_revision": 1, "body": "越权修改"},
            set(), {"used": 0},
        )
    with pytest.raises(Forbidden):
        daily_tool_dispatch._execute_memory_tool(
            settings, pa, "t1", 4, "retire_tool_experience",
            {"experience_id": exp_read["id"], "expected_revision": 1, "reason": "越权停用"},
            set(), {"used": 0},
        )

    # 2. Disable entire package -> ALL experiences blocked across status=all & status=active
    tool_packages.set_persona_package(
        settings, pa, pkg_id, enabled=False, fixed_injection=False, on_demand=True,
        allowed_tools=[],
    )
    for st in ("active", "all", "retired", "inactive"):
        res = daily_tool_dispatch._execute_memory_tool(
            settings, pa, "t2", 1, "list_tool_experiences",
            {"package_id": pkg_id, "status": st}, set(), {"used": 0},
        )
        assert res["items"] == []

    # User management API still sees all records (revocation never deletes data)
    admin_list = client.get(f"/api/daily/tool-packages/{pkg_id}/experiences?include_all=true&persona_id={pa}").json()
    assert {it["id"] for it in admin_list["experiences"]} >= {exp_read["id"], exp_write["id"]}

    # 3. Re-authorize read_post -> becomes visible again
    tool_packages.set_persona_package(
        settings, pa, pkg_id, enabled=True, fixed_injection=False, on_demand=True,
        allowed_tools=["read_post"],
    )
    res_re = daily_tool_dispatch._execute_memory_tool(
        settings, pa, "t3", 1, "list_tool_experiences",
        {"package_id": pkg_id, "status": "active"}, set(), {"used": 0},
    )
    assert any(it["id"] == exp_read["id"] for it in res_re["items"])


def test_p2_pagination_over_50_mixed_statuses_consistent(client, settings, monkeypatch):
    pa, _, pkg_id = _setup_env(settings, monkeypatch)

    # Seed 65 mixed-status records: 30 active personal, 25 active shared, 5 proposed, 5 retired
    for i in range(30):
        exp_store.save_experience(
            settings, pkg_id, f"个人活跃经验 #{i:02d}",
            scope="personal", persona_id=pa, tool_key="read_post", author_kind="ai",
        )
    for i in range(25):
        exp_store.save_experience(
            settings, pkg_id, f"共享活跃经验 #{i:02d}",
            scope="shared", tool_key="read_post", author_kind="user", publish_now=True,
        )
    for i in range(5):
        exp_store.save_experience(
            settings, pkg_id, f"待审核共享 #{i:02d}",
            scope="shared", persona_id=pa, tool_key="read_post", author_kind="ai", publish_now=False,
        )
    for i in range(5):
        r = exp_store.save_experience(
            settings, pkg_id, f"已停用个人 #{i:02d}",
            scope="personal", persona_id=pa, tool_key="read_post", author_kind="ai",
        )
        exp_store.retire_experience(settings, r["id"], reason="测试", actor_kind="user")

    # Default non_retired (60 records) paginated with limit=20 -> exact 3 pages, zero dups, consistent total
    seen_ids: list[str] = []
    cursor = 0
    while True:
        resp = client.get(f"/api/daily/tool-packages/{pkg_id}/experiences?persona_id={pa}&limit=20&cursor={cursor}").json()
        assert resp["total"] == 60
        assert resp["counts"] == {"personal": 30, "shared": 25, "proposed": 5, "inactive": 5}
        seen_ids.extend(it["id"] for it in resp["experiences"])
        if not resp["has_more"]:
            assert resp["next_cursor"] is None
            break
        cursor = resp["next_cursor"]
    assert len(seen_ids) == 60 and len(set(seen_ids)) == 60

    # Active personal tab (30 records) with limit=20 -> 20 + 10
    p1 = client.get(f"/api/daily/tool-packages/{pkg_id}/experiences?persona_id={pa}&scope=personal&status=active&limit=20&cursor=0").json()
    assert p1["total"] == 30 and len(p1["experiences"]) == 20 and p1["has_more"] is True and p1["next_cursor"] == 20
    p2 = client.get(f"/api/daily/tool-packages/{pkg_id}/experiences?persona_id={pa}&scope=personal&status=active&limit=20&cursor=20").json()
    assert p2["total"] == 30 and len(p2["experiences"]) == 10 and p2["has_more"] is False and p2["next_cursor"] is None


def test_p2_rollback_preserves_applies_sha_evidence_single_step_and_restore_does_not_bypass_stale(
    isolated_settings, monkeypatch,
):
    settings = isolated_settings
    pa, _, pkg_id = _setup_env(settings, monkeypatch)

    conn = connect(settings.db_path)
    tool_row = conn.execute(
        "SELECT id, schema_sha256 FROM daily_package_tools WHERE package_id=? AND tool_key='read_post'",
        (pkg_id,),
    ).fetchone()
    tool_id, sha_v1 = str(tool_row["id"]), str(tool_row["schema_sha256"])
    with tx(conn):
        conn.execute(
            "INSERT INTO daily_tool_executions (id, model_call_id, persona_id, tool_id, tool_name, args_json, args_sha256, status, created_at) "
            "VALUES ('exec_v1', 'call_v1', ?, ?, 'read_post', '{}', 'h1', 'succeeded', '2026-12-26T00:00:00Z')",
            (pa, tool_id),
        )
    conn.close()

    # 1. Save experience A under sha_v1 with verified execution
    exp_a = exp_store.save_experience(
        settings, pkg_id, "版本A：旧工具接口技巧",
        scope="personal", persona_id=pa, tool_key="read_post",
        author_kind="ai", evidence_call_id="call_v1",
    )
    assert exp_a["applies_sha256"] == sha_v1
    assert exp_a["evidence_source"] == "execution_verified"
    assert exp_a["is_stale"] is False

    # 2. Simulate tool schema upgrade to sha_v2 -> A becomes stale
    sha_v2 = "b" * 64
    conn = connect(settings.db_path)
    with tx(conn):
        conn.execute("UPDATE daily_package_tools SET schema_sha256=? WHERE id=?", (sha_v2, tool_id))
    conn.close()
    a_stale = exp_store.get_experience_detail(settings, exp_a["id"])
    assert a_stale["is_stale"] is True and a_stale["effective_status"] == "stale"

    # 3. User revises A -> B: applies_sha256 updates to sha_v2, old verified evidence cleared!
    exp_b = exp_store.revise_experience(
        settings, exp_a["id"], "版本B：适配新接口的正文",
        expected_revision=1, actor_kind="user",
    )
    assert exp_b["applies_sha256"] == sha_v2
    assert exp_b["is_stale"] is False
    assert exp_b["previous_applies_sha256"] == sha_v1
    assert exp_b["evidence_execution_id"] is None
    assert exp_b["evidence_source"] == "user_correction"
    assert exp_b["has_previous"] is True

    # 4. Rollback B -> A: body AND applies_sha256 restore to sha_v1 -> MUST be stale again, single-step only!
    rolled = exp_store.rollback_experience(settings, exp_a["id"], expected_revision=2, actor_kind="user")
    assert rolled["body"] == "版本A：旧工具接口技巧"
    assert rolled["applies_sha256"] == sha_v1
    assert rolled["is_stale"] is True and rolled["effective_status"] == "stale"
    assert rolled["evidence_source"] == "execution_verified"
    assert rolled["evidence_execution_id"] == "exec_v1"
    assert rolled["has_previous"] is False

    # Consecutive rollback MUST fail until another revision happens
    with pytest.raises(InvalidRequest, match="没有可回退的上一版本"):
        exp_store.rollback_experience(settings, exp_a["id"], expected_revision=3, actor_kind="user")

    # 5. Retire stale experience -> restore MUST NOT overwrite applies_sha256 to bypass stale check
    exp_store.retire_experience(settings, exp_a["id"], reason="暂时停用", actor_kind="user")
    restored = exp_store.restore_experience(settings, exp_a["id"], actor="owner")
    assert restored["status"] == "published"
    assert restored["applies_sha256"] == sha_v1
    assert restored["is_stale"] is True and restored["effective_status"] == "stale"

    # 6. Conservative legacy rollback (previous_applies_sha256 IS NULL) -> marks stale, never guesses valid,
    #    and MUST NOT appear in _related_experiences_for_failure or describe_schema / describe_load!
    exp_c = exp_store.revise_experience(settings, exp_a["id"], "版本C", expected_revision=3, actor_kind="user")
    conn = connect(settings.db_path)
    with tx(conn):
        conn.execute("UPDATE daily_tool_experiences SET previous_applies_sha256=NULL WHERE id=?", (exp_a["id"],))
    conn.close()
    rolled_legacy = exp_store.rollback_experience(settings, exp_a["id"], expected_revision=exp_c["revision"], actor_kind="user")
    assert rolled_legacy["applies_sha256"] is None
    assert rolled_legacy["is_stale"] is True

    # Re-approve tool grant for sha_v2 so the tool itself is authorized; stale experience must STILL be excluded!
    tool_packages.set_persona_package(
        settings, pa, pkg_id, enabled=True, fixed_injection=False, on_demand=True,
        allowed_tools=["read_post", "write_reply"],
    )
    ts_v2 = daily_toolset.build_toolset(settings, pa)
    binding_v2 = daily_toolset.registered_binding(ts_v2, pkg_id, "read_post")
    rel_on_fail = daily_external_tools._related_experiences_for_failure(settings, pa, binding_v2)
    assert not any("版本A" in n["body"] for n in rel_on_fail), f"Stale legacy experience leaked on failure: {rel_on_fail}"
    schema_v2 = daily_toolset.describe_schema(settings, pa, "read_post", pkg_id)
    assert not any("版本A" in n["body"] for n in schema_v2["experience_notes"])
    load_v2 = daily_toolset.describe_load(settings, pa, pkg_id, ["read_post"])
    assert not any("版本A" in n["body"] for n in load_v2["experience_notes"])

    # Package-level experience (tool_id IS NULL, applies_sha256 IS NULL) still works as expected
    exp_store.save_experience(
        settings, pkg_id, "包级通用经验：不绑定单工具版本",
        scope="personal", persona_id=pa, author_kind="ai",
    )
    rel_with_pkg = daily_external_tools._related_experiences_for_failure(settings, pa, binding_v2)
    assert any("包级通用经验" in n["body"] for n in rel_with_pkg)
    assert not any("版本A" in n["body"] for n in rel_with_pkg)


def test_p2_starcore_attention_targets_use_daily_persona_hash_route(isolated_settings, monkeypatch):
    settings = isolated_settings
    pa, _, pkg_id = _setup_env(settings, monkeypatch)
    exp_store.save_experience(
        settings, pkg_id, "建议共享经验",
        scope="personal", persona_id=pa, tool_key="read_post",
        author_kind="ai", suggest_share=True,
    )
    att = notification_attention.collect_attention(settings)
    prop = next(it for it in att["items"] if it["id"].startswith(f"attention:tool_exp_proposal:{pkg_id}:"))
    assert prop["target"].startswith(f"/daily/{pa}?")
    assert "panel=tools" in prop["target"]
    assert f"package_id={pkg_id}" in prop["target"]
    assert "section=experiences" in prop["target"]
    assert "exp_tab=proposed" in prop["target"]



def test_p1_idempotency_key_replay_never_returns_revoked_or_other_tool_experience(isolated_settings, monkeypatch):
    settings = isolated_settings
    pa, _, pkg_id = _setup_env(settings, monkeypatch)

    # 1. Save read_post experience with idempotency_key
    exp_read = exp_store.save_experience(
        settings, pkg_id, "读帖机密技巧：REVOKED_TOOL_BODY_777",
        scope="personal", persona_id=pa, tool_key="read_post",
        author_kind="ai", idempotency_key="idem-reused-key-01", require_persona_auth=True,
    )
    assert exp_read["deduplicated"] is False

    with pytest.raises(Conflict, match="正文不同"):
        exp_store.save_experience(
            settings, pkg_id, "不同的经验", scope="personal", persona_id=pa,
            tool_key="read_post", author_kind="ai", idempotency_key="idem-reused-key-01",
            require_persona_auth=True,
        )

    # 2. Revoke read_post while keeping write_reply authorized
    tool_packages.set_persona_package(
        settings, pa, pkg_id, enabled=True, fixed_injection=False, on_demand=True,
        allowed_tools=["write_reply"],
    )

    # 3. Calling save_tool_experience for write_reply with the old idempotency_key MUST raise Conflict
    #    and NEVER return read_post's experience body!
    with pytest.raises(Conflict, match="idempotency_key"):
        daily_tool_dispatch._execute_memory_tool(
            settings, pa, "turn_idem", 1, "save_tool_experience",
            {
                "package_id": pkg_id,
                "tool_name": "write_reply",
                "body": "回复工具的新经验",
                "idempotency_key": "idem-reused-key-01",
            },
            set(), {"used": 0},
        )


def test_p1_mcp_is_error_recorded_as_failed_attaches_related_experiences_and_marks_execution_failed(
    isolated_settings, monkeypatch,
):
    settings = isolated_settings
    pa, _, pkg_id = _setup_env(settings, monkeypatch)

    # Seed a helpful personal experience for read_post
    exp_store.save_experience(
        settings, pkg_id, "纠错经验：read_post 的 id 必须传纯数字字符串。",
        scope="personal", persona_id=pa, tool_key="read_post", author_kind="ai",
    )

    # Create a real conversation + turn so execution ledger & events satisfy FK constraints
    conn = connect(settings.db_path)
    conv_id = "conv_mcp_err"
    turn_id = "turn_mcp_err"
    with tx(conn):
        conn.execute(
            "INSERT INTO daily_conversations (id, persona_id, title, created_at, updated_at) "
            "VALUES (?, ?, '测试', '2026-12-26T00:00:00Z', '2026-12-26T00:00:00Z')",
            (conv_id, pa),
        )
        conn.execute(
            "INSERT INTO daily_turns (id, conversation_id, idempotency_key, request_digest, user_message_id, status, created_at, updated_at) "
            "VALUES (?, ?, 'turn-mcp-err-01', 'digest-1', 'msg_mcp_err', 'pending', '2026-12-26T00:00:00Z', '2026-12-26T00:00:00Z')",
            (turn_id, conv_id),
        )
        conn.execute(
            "INSERT INTO daily_source_messages (id, conversation_id, turn_id, content, created_at) "
            "VALUES ('msg_mcp_err', ?, ?, '测试', '2026-12-26T00:00:00Z')",
            (conv_id, turn_id),
        )
    conn.close()

    remote_invocations: list[tuple] = []

    def fake_remote_call(endpoint, token, remote_name, arguments):
        remote_invocations.append((remote_name, arguments))
        return {"isError": True, "content": [{"type": "text", "text": "帖子ID无效"}]}

    monkeypatch.setattr(tool_packages, "call_remote_tool", fake_remote_call)

    ts = daily_toolset.build_toolset(settings, pa)
    raw_res = daily_external_tools._run_external_tool(
        settings, pa, conv_id, turn_id,
        _call("call_package_tool", {"package_id": pkg_id, "tool_name": "read_post", "arguments": {"id": "bad-url"}}) | {"id": "call_mcp_err_1"},
        toolset=ts, loaded={},
    )
    parsed = _body(raw_res)
    assert parsed["isError"] is True
    # Must attach related_experiences on MCP isError failure!
    assert any("纯数字字符串" in n["body"] for n in parsed.get("related_experiences") or [])

    # Execution ledger MUST record status='failed' (NOT 'succeeded')
    conn = connect(settings.db_path)
    exec_row = conn.execute(
        "SELECT id, status, error_code, error_message FROM daily_tool_executions WHERE model_call_id='call_mcp_err_1'",
    ).fetchone()
    conn.close()
    assert exec_row is not None
    assert exec_row["status"] == "failed"
    assert exec_row["error_code"] == "mcp_tool_error"
    assert "帖子ID无效" in (exec_row["error_message"] or "")

    # Saving experience citing this failed execution MUST mark evidence_source='execution_failed' (NOT 'execution_verified')
    saved_after_fail = exp_store.save_experience(
        settings, pkg_id, "观察到传网址会报帖子ID无效。",
        scope="personal", persona_id=pa, tool_key="read_post",
        author_kind="ai", evidence_call_id="call_mcp_err_1", require_persona_auth=True,
    )
    assert saved_after_fail["evidence_source"] == "execution_failed"

    # Non-read write tool returning isError=True must NOT re-execute on identical args in same turn (anti-duplicate guard)
    remote_invocations.clear()
    res_w1, rep_w1 = tool_packages.call_tool(
        settings, pa, pkg_id, "write_reply", {"body": "写操作异常"}, turn_id, model_call_id="call_w1",
    )
    res_w2, rep_w2 = tool_packages.call_tool(
        settings, pa, pkg_id, "write_reply", {"body": "写操作异常"}, turn_id, model_call_id="call_w2",
    )
    assert res_w1["isError"] is True and rep_w1 is False
    assert res_w2["isError"] is True and rep_w2 is True
    assert len(remote_invocations) == 1


def test_p2_huge_escaped_tool_description_preserves_complete_parameters_within_budget(isolated_settings, monkeypatch):
    settings = isolated_settings
    pa = daily_personas.create_persona(settings, {"label": "阿青"})["id"]
    huge_desc = ('说明文本含大量"引号"\\反斜杠\n换行测试 ' * 700)  # ~17,500 chars; >30,000 after JSON escaping
    expected_schema = {
        "type": "object",
        "properties": {
            "post_id": {"type": "string", "description": "帖子ID"},
            "mode": {"type": "string", "enum": ["brief", "full"]},
        },
        "required": ["post_id"],
        "additionalProperties": False,
    }
    raw_tools = [{
        "name": "huge_desc_tool",
        "description": huge_desc,
        "inputSchema": expected_schema,
    }]
    tools, _ = tool_packages._normalize_catalog(raw_tools)
    monkeypatch.setattr(tool_packages, "_load_catalog", lambda endpoint, token="": (tools, []))
    pkg = tool_packages.add_package(settings, {
        "label": "超长说明测试包",
        "summary": "测试超长转义说明下保留完整参数",
        "instructions": "短指南",
        "endpoint": "https://mcp.example/huge",
        "token": "",
    })
    pkg_id = pkg["id"]
    tool_packages.set_persona_package(
        settings, pa, pkg_id, enabled=True, fixed_injection=False, on_demand=True,
        allowed_tools=["huge_desc_tool"],
    )

    # 1. load_tool_package keeps complete parameters intact and stays well within budget (no outer truncation!)
    loaded = daily_toolset.describe_load(settings, pa, pkg_id, ["huge_desc_tool"])
    encoded = json.dumps(loaded, ensure_ascii=False, separators=(",", ":"))
    assert len(encoded) <= daily_toolset.MAX_LOAD_RESULT_CHARS
    assert loaded["tools"][0]["parameters"] == expected_schema
    assert loaded["tools"][0].get("description_truncated") is True
    assert loaded["tools"][0]["description_original_chars"] == len(huge_desc)
    assert any(w.get("code") == "description_truncated" for w in loaded["warnings"])

    # 2. Through _run_external_tool: NOT truncated by outer _truncate_external_result, parameters remain structured!
    ts = daily_toolset.build_toolset(settings, pa)
    raw = daily_external_tools._run_external_tool(
        settings, pa, "unused", "unused",
        _call("load_tool_package", {"package_id": pkg_id, "tool_names": ["huge_desc_tool"]}),
        toolset=ts, loaded={},
    )
    assert len(raw) <= daily_external_tools.MAX_EXTERNAL_RESULT_CHARS
    parsed = _body(raw)
    assert not parsed.get("truncated")
    assert parsed["tools"][0]["parameters"] == expected_schema

    # 3. describe_schema also preserves full parameters and provides description_next_offset for continuation
    schema_p1 = daily_toolset.describe_schema(settings, pa, "huge_desc_tool", pkg_id)
    assert len(json.dumps(schema_p1, ensure_ascii=False, separators=(",", ":"))) <= daily_toolset.MAX_LOAD_RESULT_CHARS
    assert schema_p1["parameters"] == expected_schema
    assert schema_p1.get("description_truncated") is True
    assert isinstance(schema_p1.get("description_next_offset"), int) and schema_p1["description_next_offset"] > 0

    # Follow the model-facing path, not just the helper.
    offset, chunks = 0, []
    while True:
        page = _body(daily_external_tools._run_external_tool(
            settings, pa, "unused", "unused",
            _call("get_package_tool_schema", {"package_id": pkg_id, "tool_name": "huge_desc_tool",
                                              "description_offset": offset}), toolset=ts, loaded={},
        ))
        assert page["parameters"] == expected_schema and page["description_offset"] == offset
        chunks.append(page["description"])
        if not page["description_truncated"]:
            break
        assert page["description_next_offset"] > offset
        offset = page["description_next_offset"]
    assert "".join(chunks) == huge_desc
