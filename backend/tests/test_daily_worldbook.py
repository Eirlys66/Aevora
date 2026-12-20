"""世界书重构与缓存边界回归测试。"""

from __future__ import annotations

from app.services import daily_chat_context

import asyncio
import json

import pytest

from app.services import daily_tool_dispatch
from app.config import Settings
from app.db import connect, init_db
from app.services import daily_personas
from app.services import daily_context
from app.services import daily_worldbook


def _setup(tmp_path):
    db = tmp_path / "wb.db"
    init_db(db)
    settings = Settings(db_path=db)
    return settings, db


def test_core_persona_decoupling_and_legacy_rejection(client):
    # 首页创建核心人格
    r = client.post("/api/daily/personas", json={
        "home_card": "soren",
        "label": "Fixture A",
        "ai_persona": "测试身份字段甲。",
        "user_persona": "测试用户字段乙。",
    })
    assert r.status_code == 201
    p = r.json()
    pid = p["id"]
    assert p["core_revision"] == 1
    assert "ai_persona_sections" not in p
    assert "system_prompt" not in p

    # 拒绝旧分节字段
    bad = client.post("/api/daily/personas", json={
        "label": "Bad",
        "ai_persona_sections": {"identity_core": "old"},
    })
    assert bad.status_code == 422

    bad_patch = client.patch(f"/api/daily/personas/{pid}", json={"system_prompt": "old"})
    assert bad_patch.status_code == 422

    # 核心读取不含自定义块，且仅改名称不覆盖 ai_persona / user_persona
    core = client.get(f"/api/daily/personas/{pid}/core").json()
    assert "worldbook_blocks" not in core
    assert core["ai_persona"] == "测试身份字段甲。"
    assert core["user_persona"] == "测试用户字段乙。"

    u1 = client.patch(f"/api/daily/personas/{pid}/core", json={
        "label": "Fixture A V2",
        "expected_revision": 1,
    })
    assert u1.status_code == 200
    assert u1.json()["core_revision"] == 2
    assert u1.json()["ai_persona"] == "测试身份字段甲。"
    assert u1.json()["user_persona"] == "测试用户字段乙。"

    # 过期版本冲突 409
    conflict = client.patch(f"/api/daily/personas/{pid}/core", json={
        "label": "Stale",
        "expected_revision": 1,
    })
    assert conflict.status_code == 409


def test_identity_vs_user_profile_isolation(isolated_settings):
    settings = isolated_settings
    persona = daily_personas.create_persona(settings, {
        "label": "Fixture B",
        "ai_persona": "AI核心人设文本",
        "user_persona": "用户私人资料文本",
    })
    pid = persona["id"]
    daily_worldbook.create_block(settings, pid, title="自定义块", content="自定义规则正文", mode="active")

    ident = daily_worldbook.get_persona_identity(settings, pid)
    assert ident["ai_persona"] == "AI核心人设文本"
    assert "user_persona" not in ident
    assert "blocks" not in ident
    assert "用户私人资料文本" not in daily_worldbook.render_persona_identity(ident)

    uprof = daily_worldbook.get_user_profile(settings, pid)
    assert uprof["user_persona"] == "用户私人资料文本"
    assert "ai_persona" not in uprof
    assert "AI核心人设文本" not in daily_worldbook.render_user_profile(uprof)


def test_blocks_crud_pagination_idempotency_and_move(client):
    pid = client.post("/api/daily/personas", json={"label": "P1", "ai_persona": "AI"}).json()["id"]
    other_pid = client.post("/api/daily/personas", json={"label": "P2", "ai_persona": "AI2"}).json()["id"]

    # 幂等新建
    b1 = client.post(f"/api/daily/personas/{pid}/worldbook-blocks", json={
        "title": "同名块", "content": "内容1", "mode": "active", "idempotency_key": "k-1",
    })
    b1_dup = client.post(f"/api/daily/personas/{pid}/worldbook-blocks", json={
        "title": "同名块", "content": "内容1", "mode": "active", "idempotency_key": "k-1",
    })
    assert b1.status_code == 201 and b1_dup.status_code == 201
    assert b1.json()["id"] == b1_dup.json()["id"]

    b2 = client.post(f"/api/daily/personas/{pid}/worldbook-blocks", json={
        "title": "同名块", "content": "内容2", "mode": "disabled",
    }).json()
    b3 = client.post(f"/api/daily/personas/{pid}/worldbook-blocks", json={
        "title": "按需块", "content": "内容3", "mode": "on_demand",
    }).json()

    # 分页边界：limit=2 时，第2页首项仍 can_move_up=True，第1页第1项 can_move_up=False
    p1 = client.get(f"/api/daily/personas/{pid}/worldbook-blocks?offset=0&limit=2").json()
    p2 = client.get(f"/api/daily/personas/{pid}/worldbook-blocks?offset=2&limit=2").json()
    assert p1["total"] == 3 and p1["active_count"] == 1 and p1["on_demand_count"] == 1 and p1["disabled_count"] == 1
    assert p1["blocks"][0]["can_move_up"] is False and p1["blocks"][0]["can_move_down"] is True
    assert p2["blocks"][0]["id"] == b3["id"]
    assert p2["blocks"][0]["can_move_up"] is True and p2["blocks"][0]["can_move_down"] is False

    # mode 筛选时禁止排序
    filtered = client.get(f"/api/daily/personas/{pid}/worldbook-blocks?mode=active").json()
    assert filtered["blocks"][0]["can_move_up"] is False and filtered["blocks"][0]["can_move_down"] is False

    # 跨页上移 b3 (只传自己 expected_revision)
    mv = client.post(f"/api/daily/personas/{pid}/worldbook-blocks/{b3['id']}/move", json={
        "direction": "up", "expected_revision": b3["revision"],
    })
    assert mv.status_code == 200 and mv.json()["moved"] is True
    # 响应丢失后拿原版本重试 -> 409，不会重复移动
    mv_retry = client.post(f"/api/daily/personas/{pid}/worldbook-blocks/{b3['id']}/move", json={
        "direction": "up", "expected_revision": b3["revision"],
    })
    assert mv_retry.status_code == 409

    # 全局首项上移 -> moved=false 且不增版本
    top = client.get(f"/api/daily/personas/{pid}/worldbook-blocks?offset=0&limit=1").json()["blocks"][0]
    noop = client.post(f"/api/daily/personas/{pid}/worldbook-blocks/{top['id']}/move", json={
        "direction": "up", "expected_revision": top["revision"],
    })
    assert noop.status_code == 200 and noop.json()["moved"] is False
    assert noop.json()["items"][0]["revision"] == top["revision"]

    # 越权访问其他人格块 -> 404
    assert client.get(f"/api/daily/personas/{other_pid}/worldbook-blocks/{b3['id']}").status_code == 404


def test_snapshot_tools_cache_boundary_and_history_folding(isolated_settings):
    settings = isolated_settings
    db = settings.db_path
    p = daily_personas.create_persona(settings, {"label": "Fixture A", "ai_persona": "身份样本", "user_persona": "用户乙"})
    pid = p["id"]
    b_active = daily_worldbook.create_block(settings, pid, title="常驻规约", content="保持自然口吻", mode="active")
    b_demand = daily_worldbook.create_block(settings, pid, title="详细背景", content="长篇城市背景设定", mode="on_demand")
    b_off = daily_worldbook.create_block(settings, pid, title="已停用", content="不该出现", mode="disabled")

    conn = connect(db)
    try:
        snap = daily_worldbook.take_snapshot(conn, pid)
    finally:
        conn.close()

    # 稳定部分与动态部分分离，不含时间戳/版本
    msgs = daily_chat_context._openai_messages(snap, [{"role": "user", "content": "hi"}], memory_tools=True, recall_context="动态召回")
    assert len(msgs) == 3
    seg = msgs[0]["_cache_segments"]
    assert "身份样本" in seg["stable"] and "保持自然口吻" in seg["stable"]
    assert "长篇城市背景设定" not in seg["stable"] and "不该出现" not in seg["stable"]
    assert "动态召回" not in seg["dynamic"] and "动态召回" not in seg["stable"]
    assert msgs[1] == {"role": "system", "content": "动态召回"}

    # 快照工具列目录与读取
    listed = daily_tool_dispatch._execute_memory_tool(
        settings, pid, "t1", 1, "list_worldbook_sections", {}, set(), {"used": 0}, worldbook_snapshot=snap,
    )
    ids = {s["block_id"] for s in listed["sections"]}
    assert ids == {b_active["id"], b_demand["id"]}
    read_res = daily_tool_dispatch._execute_memory_tool(
        settings, pid, "t1", 2, "read_worldbook_section", {"block_id": b_demand["id"]}, set(), {"used": 0}, worldbook_snapshot=snap,
    )
    assert read_res["content"] == "长篇城市背景设定"

    # disabled 块不可读
    with pytest.raises(Exception):
        daily_tool_dispatch._execute_memory_tool(
            settings, pid, "t1", 3, "read_worldbook_section", {"block_id": b_off["id"]}, set(), {"used": 0}, worldbook_snapshot=snap,
        )

    # 历史折叠：同版保留，改版/停用折叠
    rows = [
        {
            "kind": "tool_call_batch",
            "payload": {"tool_calls": [{"id": "c1", "function": {"name": "read_worldbook_section", "arguments": json.dumps({"block_id": b_demand["id"]})}}]},
        },
        {
            "kind": "tool_result",
            "payload": {"tool_call_id": "c1", "content": json.dumps({"block_id": b_demand["id"], "revision": b_demand["revision"], "content": "长篇城市背景设定"}, ensure_ascii=False)},
        },
    ]
    same = daily_context._fold_worldbook_rows(rows, snap)
    assert "长篇城市背景设定" in same[1]["payload"]["content"]

    daily_worldbook.update_block(settings, pid, b_demand["id"], expected_revision=b_demand["revision"], content="新版背景设定")
    conn = connect(db)
    try:
        snap2 = daily_worldbook.take_snapshot(conn, pid)
    finally:
        conn.close()
    folded = daily_context._fold_worldbook_rows(rows, snap2)
    f_payload = json.loads(folded[1]["payload"]["content"])
    assert f_payload["folded"] is True and f_payload["block_id"] == b_demand["id"]
    assert "长篇城市背景设定" not in folded[1]["payload"]["content"]


def test_audit_fixes_patch_revision_idempotency_and_call_internal_tool_folding(client, settings):
    r = client.post("/api/daily/personas", json={
        "label": "AuditP", "ai_persona": "核心人设", "user_persona": "用户资料",
    })
    assert r.status_code == 201
    pid = r.json()["id"]

    # P2-3: PATCH /personas/{pid} 必须带 expected_revision，不带 422，过期 409
    assert client.patch(f"/api/daily/personas/{pid}", json={"label": "NoRev"}).status_code == 422
    assert client.patch(f"/api/daily/personas/{pid}", json={"label": "Stale", "expected_revision": 99}).status_code == 409
    ok = client.patch(f"/api/daily/personas/{pid}", json={"label": "AuditP2", "expected_revision": 1})
    assert ok.status_code == 200 and ok.json()["core_revision"] == 2

    # P2-4: 同 idempotency_key 换内容返回 409
    b1 = client.post(f"/api/daily/personas/{pid}/worldbook-blocks", json={
        "title": "标题A", "content": "正文A", "mode": "on_demand", "idempotency_key": "idem-x",
    })
    assert b1.status_code == 201
    b1_diff = client.post(f"/api/daily/personas/{pid}/worldbook-blocks", json={
        "title": "标题A", "content": "被改过的正文", "mode": "on_demand", "idempotency_key": "idem-x",
    })
    assert b1_diff.status_code == 409
    bid = b1.json()["id"]
    brev = b1.json()["revision"]

    # P1-2: call_internal_tool 包装与 {"ok":True,"result":...} 返回折叠
    b_active = daily_worldbook.create_block(settings, pid, title="后置约定", content="保持简洁", mode="active")
    conn = connect(settings.db_path)
    try:
        snap = daily_worldbook.take_snapshot(conn, pid)
    finally:
        conn.close()

    rows = [
        {
            "kind": "tool_call_batch",
            "payload": {"tool_calls": [{
                "id": "call_wrap_1",
                "function": {
                    "name": "call_internal_tool",
                    "arguments": json.dumps({"tool_name": "read_worldbook_section", "arguments": {"block_id": bid}}),
                },
            }]},
        },
        {
            "kind": "tool_result",
            "payload": {
                "tool_call_id": "call_wrap_1",
                "content": json.dumps({"ok": True, "result": {"block_id": bid, "revision": brev, "content": "正文A"}}, ensure_ascii=False),
            },
        },
    ]
    kept = daily_context._fold_worldbook_rows(rows, snap)
    assert "正文A" in kept[1]["payload"]["content"]

    daily_worldbook.update_block(settings, pid, bid, expected_revision=brev, mode="disabled")
    conn = connect(settings.db_path)
    try:
        snap_disabled = daily_worldbook.take_snapshot(conn, pid)
    finally:
        conn.close()
    folded = daily_context._fold_worldbook_rows(rows, snap_disabled)
    parsed = json.loads(folded[1]["payload"]["content"])
    assert parsed["ok"] is True and parsed["result"]["folded"] is True
    assert "正文A" not in folded[1]["payload"]["content"]

    # 提示词新顺序：T4 在稳定区、自定义块在工具之后、使用女性“她”
    msgs = daily_chat_context._openai_messages(
        snap_disabled,
        [{"role": "user", "content": "你好"}],
        memory_tools=True,
        resident_context="常驻T4认知",
        external_tool_context="外部工具指南",
        recall_context="【你记得的事情】\n一些回忆",
    )
    seg = msgs[0]["_cache_segments"]
    stable = seg["stable"]
    assert stable.index("【你是谁】") < stable.index("常驻T4认知") < stable.index("【你眼中的对方】")
    assert "对她的理解与了解" in stable
    assert stable.index("【工具与行动能力】") < stable.index("【补充提示与约定】")
    assert "保持简洁" in stable
    assert "外部工具指南" in seg["dynamic"] and "【你记得的事情】" not in seg["dynamic"]
    assert "一些回忆" in msgs[1]["content"]
    assert "常驻T4认知" not in seg["dynamic"]


def test_create_idempotency_uses_initial_request_digest_after_edit(client):
    pid = client.post("/api/daily/personas", json={"label": "IdemP", "ai_persona": "AI"}).json()["id"]
    r1 = client.post(f"/api/daily/personas/{pid}/worldbook-blocks", json={
        "title": "A", "content": "正文A", "mode": "active", "idempotency_key": "idem-imm-1",
    })
    assert r1.status_code == 201
    bid = r1.json()["id"]

    # 后续编辑成 B
    upd = client.patch(f"/api/daily/personas/{pid}/worldbook-blocks/{bid}", json={
        "title": "B", "content": "正文B", "expected_revision": r1.json()["revision"],
    })
    assert upd.status_code == 200

    # 重试最初创建 A 的请求：应按初始请求摘要判定幂等成功，返回当前最新记录 B
    retry_a = client.post(f"/api/daily/personas/{pid}/worldbook-blocks", json={
        "title": "A", "content": "正文A", "mode": "active", "idempotency_key": "idem-imm-1",
    })
    assert retry_a.status_code == 201
    assert retry_a.json()["id"] == bid and retry_a.json()["title"] == "B"

    # 同键换用新内容 B 提交：应拒绝并返回 409
    bad_b = client.post(f"/api/daily/personas/{pid}/worldbook-blocks", json={
        "title": "B", "content": "正文B", "mode": "active", "idempotency_key": "idem-imm-1",
    })
    assert bad_b.status_code == 409


def test_background_distill_and_nightly_inject_only_ai_identity(isolated_settings, monkeypatch):
    settings = isolated_settings
    from app.services import daily_distillation, daily_nightly_execution, daily_nightly_planning

    p = daily_personas.create_persona(settings, {
        "label": "BgP",
        "ai_persona": "测试身份_BG_AI",
        "user_persona": "用户私密背景_BG_USER_NO_LEAK",
    })
    pid = p["id"]
    daily_worldbook.create_block(settings, pid, title="自定义块", content="自定义规则_BG_CUSTOM_NO_LEAK", mode="active")

    # 1. 原子记忆整理
    seen_atomic = []
    def fake_req(profile, messages, **kwargs):
        seen_atomic.append(messages[0]["content"])
        return {"content": '{"items":[]}', "usage": {}}

    monkeypatch.setattr(daily_distillation, "get_chat_profile", lambda s, r: {"model": "m", "base_url": "http://x", "max_input_tokens": 100000})
    daily_distillation._distill_atomic_with_model(
        settings, pid, fake_req, {"model": "m", "max_input_tokens": 100000},
        [{"turn_id": "t1", "kind": "user", "message_id": "sm1", "content": "hi", "created_at": "2026-11-25T00:00:00Z"}],
    )
    assert "测试身份_BG_AI" in seen_atomic[0] and "【你是谁】" in seen_atomic[0]
    assert "用户私密背景_BG_USER_NO_LEAK" not in seen_atomic[0]
    assert "自定义规则_BG_CUSTOM_NO_LEAK" not in seen_atomic[0]

    # 2. 夜间巩固 coverage & digest
    seen_nightly = []
    def fake_night_req(profile, messages):
        seen_nightly.append(messages[0]["content"])
        if len(seen_nightly) == 1:
            return '{"verdicts":[]}'
        return '{"body":"摘要","cited_atomic_ids":["atomic_bg"],"scope_desc":"范围","new_aliases":[]}'

    monkeypatch.setattr(daily_nightly_execution, "get_chat_profile", lambda s, r: {"model": "m", "base_url": "http://x"})
    monkeypatch.setattr(daily_nightly_execution, "_request", fake_night_req)
    refs = [{"atomic_memory_id": "atomic_bg", "revision_id": "rev_bg", "content": "测试整理事实。"}]
    daily_nightly_execution._model_verdicts(settings, {"persona_id": pid, "atomic_refs": refs})
    daily_nightly_execution.generate_digest_body(settings, pid, "主题", atomic_refs=refs, base_body="", verdicts=[])
    assert len(seen_nightly) == 2
    for sys_prompt in seen_nightly:
        assert "测试身份_BG_AI" in sys_prompt and "【你是谁】" in sys_prompt
        assert "用户私密背景_BG_USER_NO_LEAK" not in sys_prompt
        assert "自定义规则_BG_CUSTOM_NO_LEAK" not in sys_prompt


def test_plan_step1_injects_only_ai_identity(isolated_settings, monkeypatch):
    settings = isolated_settings
    from app.services import daily_nightly_planning

    p = daily_personas.create_persona(settings, {
        "label": "PlanP",
        "ai_persona": "测试身份_PLAN_AI",
        "user_persona": "用户资料_PLAN_USER_NO_LEAK",
    })
    pid = p["id"]
    daily_worldbook.create_block(settings, pid, title="自定义块", content="自定义_PLAN_CUSTOM_NO_LEAK", mode="active")
    conn = connect(settings.db_path)
    try:
        with conn:
            conn.execute(
                "INSERT INTO daily_nightly_runs(id,persona_id,run_date,status,lease_token,reviewed_domains_json,created_at,updated_at) "
                "VALUES ('run_plan_1',?,'2026-11-25','planning','tok','[]','now','now')",
                (pid,),
            )
    finally:
        conn.close()

    seen = []
    def fake_plan_req(profile, messages):
        seen.append(messages[0]["content"])
        return '{"tool":"finish_nightly_planning","arguments":{"note":"done"}}'

    monkeypatch.setattr(daily_nightly_planning, "get_chat_profile", lambda s, r: {"model": "m", "base_url": "http://x"})
    monkeypatch.setattr(daily_nightly_planning, "_request", fake_plan_req)
    daily_nightly_planning.plan_step1(settings, pid, "run_plan_1", "tok")
    assert len(seen) == 1
    assert "测试身份_PLAN_AI" in seen[0] and "【你是谁】" in seen[0]
    assert "用户资料_PLAN_USER_NO_LEAK" not in seen[0]
    assert "自定义_PLAN_CUSTOM_NO_LEAK" not in seen[0]
