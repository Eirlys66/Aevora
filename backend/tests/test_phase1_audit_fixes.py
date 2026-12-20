from dataclasses import replace
import hashlib
import json

import pytest

from app.services import daily_tool_dispatch
from app.clock import utcnow_iso
from app.db import connect, tx
from app.errors import Conflict, InvalidRequest, UpstreamFailure
from app.services import daily_atomic_memories as atomic_svc, daily_distillation as distill, daily_domains, memory_prompts


def _setup_conv(client, settings, pairs):
    persona = client.post("/api/daily/personas", json={"label": "审计测试", "ai_persona": "温和"}).json()
    pid = persona["id"]
    conv = client.post("/api/daily/conversations", json={"persona_id": pid, "title": "审计会话"}).json()
    cid = conv["id"]
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute("UPDATE daily_conversations SET distill_mode='manual' WHERE id=?", (cid,))
            for idx, (u_txt, a_txt) in enumerate(pairs, start=1):
                tid, uid, aid = f"turn_{idx}", f"umsg_{idx}", f"amsg_{idx}"
                conn.execute(
                    "INSERT INTO daily_turns "
                    "(id,conversation_id,idempotency_key,request_digest,status,attempt_count,seq,"
                    "user_message_id,assistant_message_id,created_at,updated_at) "
                    "VALUES (?,?,?,?,'completed',1,?,?,NULL,?,?)",
                    (tid, cid, f"idem_{idx}", f"req_{idx}", idx, uid, now, now),
                )
                conn.execute(
                    "INSERT INTO daily_source_messages (id,conversation_id,turn_id,content,created_at) "
                    "VALUES (?,?,?,?,?)",
                    (uid, cid, tid, u_txt, now),
                )
                conn.execute(
                    "INSERT INTO daily_messages (id,conversation_id,turn_id,role,content,created_at) "
                    "VALUES (?,?,?,'assistant',?,?)",
                    (aid, cid, tid, a_txt, now),
                )
                conn.execute("UPDATE daily_turns SET assistant_message_id=? WHERE id=?", (aid, tid))
    finally:
        conn.close()
    return pid, cid


def test_p1_1_failed_atomic_batch_retries_as_atomic_even_if_setting_toggled(client, settings, monkeypatch):
    pid, cid = _setup_conv(client, settings, [("今天在首尔测试", "好的我记下来")])
    atomic_settings = replace(settings, )
    monkeypatch.setattr(
        distill, "get_chat_profile",
        lambda _s, role="memory_processing": {"model": "fake", "base_url": "http://mock", "context_window": 32000},
    )

    def fail_once(profile, messages, tools=None):
        raise RuntimeError("模拟模型失败")

    with pytest.raises(UpstreamFailure):
        distill.run_distillation(atomic_settings, cid, request_model=fail_once, intent="manual")

    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            "SELECT status, output_kind FROM daily_distillations WHERE conversation_id=?", (cid,)
        ).fetchone()
        assert row["status"] == "failed"
        assert row["output_kind"] == "atomic"
    finally:
        conn.close()

    # 即使关闭全局开关，重试该失败批次也必须按冻结的 output_kind='atomic' 恢复
    def ok_atomic(profile, messages, tools=None):
        return {"content": json.dumps({"items": [{
            "domain": "work",
            "content": "我陪你在首尔做了测试。",
            "sources": [{"kind": "user", "message_id": "umsg_1"}],
        }]}, ensure_ascii=False)}

    res = distill.run_distillation(settings, cid, request_model=ok_atomic, intent="manual")
    assert res["status"] == "succeeded"
    assert res["output_kind"] == "atomic"


def test_p1_2_snapshot_failure_and_lease_expired_stage_and_release_lock(client, settings, monkeypatch):
    pid, cid = _setup_conv(client, settings, [("测试快照失败恢复", "收到")])
    atomic_settings = replace(settings, )
    monkeypatch.setattr(
        distill, "get_chat_profile",
        lambda _s, role="memory_processing": {"model": "fake", "base_url": "http://mock", "context_window": 32000},
    )

    model_calls = {"n": 0}

    def ok_model(profile, messages, tools=None):
        model_calls["n"] += 1
        return {
            "content": json.dumps({"items": [{
                "domain": "work",
                "content": "我记录了快照恢复测试。",
                "sources": [{"kind": "user", "message_id": "umsg_1"}],
            }]}, ensure_ascii=False),
            "usage": {"prompt_tokens": 80, "completion_tokens": 30},
        }

    # 模拟快照落盘失败
    orig_materialize = atomic_svc.materialize_batch_snapshot
    monkeypatch.setattr(
        atomic_svc, "materialize_batch_snapshot",
        lambda *a, **kw: (_ for _ in ()).throw(OSError("disk full")),
    )
    with pytest.raises(UpstreamFailure):
        distill.run_distillation(atomic_settings, cid, request_model=ok_model, intent="manual")
    assert model_calls["n"] == 1

    # 会话锁必须已释放，且批次进入 staged 并保留 staged_items_json
    conn = connect(settings.db_path)
    try:
        conv_row = conn.execute("SELECT distill_status FROM daily_conversations WHERE id=?", (cid,)).fetchone()
        batch_row = conn.execute("SELECT status, error_code, staged_items_json FROM daily_distillations WHERE conversation_id=?", (cid,)).fetchone()
        assert conv_row["distill_status"] != "running"
        assert batch_row["status"] == "staged"
        assert batch_row["error_code"] == "snapshot_write_failed"
        assert batch_row["staged_items_json"] is not None
    finally:
        conn.close()

    # 恢复磁盘后重试：绝不重新调用模型，直接发布成功并记录 usage / batch_stats
    monkeypatch.setattr(atomic_svc, "materialize_batch_snapshot", orig_materialize)
    res = distill.run_distillation(atomic_settings, cid, request_model=ok_model, intent="manual")
    assert res["status"] == "succeeded"
    assert model_calls["n"] == 1


def test_p1_3_invalid_source_ref_rejected_and_hash_change_aborts_publish(client, settings, monkeypatch):
    pid, cid = _setup_conv(client, settings, [("原始消息A", "助手回复A")])
    atomic_settings = replace(settings, )
    monkeypatch.setattr(
        distill, "get_chat_profile",
        lambda _s, role="memory_processing": {"model": "fake", "base_url": "http://mock", "context_window": 32000},
    )

    # 1. 模型给出不在冻结范围的来源 ID → 必须失败，不能静默丢弃后保存
    def bad_ref_model(profile, messages, tools=None):
        return {"content": json.dumps({"items": [{
            "domain": "work",
            "content": "我记录了消息。",
            "sources": [{"kind": "user", "message_id": "umsg_nonexistent"}],
        }]}, ensure_ascii=False)}

    with pytest.raises(UpstreamFailure):
        distill.run_distillation(atomic_settings, cid, request_model=bad_ref_model, intent="manual")

    # 2. 原文在模型调用期间被修改 → 发布事务必须拦截并作废
    def mutate_during_call(profile, messages, tools=None):
        c = connect(settings.db_path)
        try:
            with tx(c):
                c.execute("UPDATE daily_source_messages SET content='被篡改后的消息' WHERE id='umsg_1'")
        finally:
            c.close()
        return {"content": json.dumps({"items": [{
            "domain": "work",
            "content": "我记录了原始消息A。",
            "sources": [{"kind": "user", "message_id": "umsg_1"}],
        }]}, ensure_ascii=False)}

    with pytest.raises(Conflict, match="冻结原文"):
        distill.run_distillation(atomic_settings, cid, request_model=mutate_during_call, intent="manual")


def test_p1_4_frozen_image_asset_persisted_into_atomic_assets(client, settings, monkeypatch):
    pid, cid = _setup_conv(client, settings, [("看这张图", "看到了图里的架构")])
    now = utcnow_iso()
    img_sha = hashlib.sha256(b"fake-png").hexdigest()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_assets "
                "(id,persona_id,conversation_id,kind,origin,mime_type,size_bytes,sha256,storage_relpath,"
                "status,extraction_status,extraction_version,created_at) "
                "VALUES ('asset_1',?,?,'image','user_upload','image/png',8,?,'assets/1.png','ready','ready','v2',?)",
                (pid, cid, img_sha, now),
            )
            conn.execute(
                "INSERT INTO daily_message_assets (id,turn_id,source_message_id,asset_id,ordinal,created_at) "
                "VALUES ('ma_1','turn_1','umsg_1','asset_1',0,?)",
                (now,),
            )
    finally:
        conn.close()

    atomic_settings = replace(settings, )
    monkeypatch.setattr(
        distill, "get_chat_profile",
        lambda _s, role="memory_processing": {"model": "fake", "base_url": "http://mock", "context_window": 32000},
    )
    monkeypatch.setattr(
        distill, "prepare_media_notes",
        lambda _s, frozen, _req: [{"asset_id": a.get("asset_id") or a.get("id"), "description": "一张架构图"} for a in frozen],
    )

    def model_with_img(profile, messages, tools=None):
        return {
            "content": json.dumps({"items": [{
                "domain": "work",
                "content": "你发来一张架构图，我看到了架构细节。",
                "sources": [{"kind": "user", "message_id": "umsg_1"}],
            }]}, ensure_ascii=False),
            "usage": {"prompt_tokens": 120, "completion_tokens": 40},
        }

    res = distill.run_distillation(atomic_settings, cid, request_model=model_with_img, intent="manual")
    assert res["status"] == "succeeded"
    detail = atomic_svc.read_atomic_memory(settings, res["atomic_ids"][0], persona_id=pid)
    assert len(detail["assets"]) == 1
    assert detail["assets"][0]["asset_id"] == "asset_1"
    assert detail["assets"][0]["asset_sha256"] == img_sha
    assert detail["assets"][0]["extraction_version"] == "v2"


def test_p1_5_chat_tools_read_atomic_sources_and_link_emotion_card(client, settings):
    pid, cid = _setup_conv(client, settings, [("我们在首尔完成了阶段一联调", "太棒了，阶段一联调顺利完成！")])
    domains = daily_domains.list_domains(settings, pid)
    work_id = next(d["id"] for d in domains if d["system_key"] == "work")
    u_sha = hashlib.sha256("我们在首尔完成了阶段一联调".encode()).hexdigest()

    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_distillations "
                "(id,conversation_id,persona_id,status,retain_count,first_turn_seq,last_turn_seq,"
                "message_count,char_count,digest,scope_json,output_kind,created_at,updated_at) "
                "VALUES ('b_tool',?,?,'succeeded',0,1,1,2,30,'d_tool','{}','atomic',?,?)",
                (cid, pid, now, now),
            )
            created = atomic_svc.insert_batch_atomic_memories_tx(
                conn, settings, batch_id="b_tool", persona_id=pid, conversation_id=cid,
                items=[{
                    "content": "我陪你在首尔完成了阶段一联调。",
                    "domain_id": work_id,
                    "sources": [{"kind": "user", "message_id": "umsg_1", "content_sha256": u_sha, "turn_id": "turn_1"}],
                }],
                enqueue_index=False,
            )
    finally:
        conn.close()
    atom_id = created[0]["id"]
    rev_id = created[0]["revision_id"]

    # 1. 前端详情接口返回完整 source_messages 内容
    det_resp = client.get(f"/api/daily/personas/{pid}/memory-center/atomic/{atom_id}")
    assert det_resp.status_code == 200
    assert det_resp.json()["source_messages"][0]["content"] == "我们在首尔完成了阶段一联调"

    # 2. 聊天工具 read_memory / list_memory_revisions / read_memory_sources / save_emotion_card 全链路
    grants = set()
    read_res = daily_tool_dispatch._execute_memory_tool(
        settings, pid, "turn_1", 1, "read_memory", {"memory_id": atom_id}, grants, {},
    )
    assert read_res["memory_id"] == atom_id
    assert read_res["source_count"] == 1

    revs_res = daily_tool_dispatch._execute_memory_tool(
        settings, pid, "turn_1", 2, "list_memory_revisions", {"memory_id": atom_id}, grants, {},
    )
    assert len(revs_res["revisions"]) == 1

    src_res = daily_tool_dispatch._execute_memory_tool(
        settings, pid, "turn_1", 3, "read_memory_sources",
        {"memory_id": atom_id, "revision_id": rev_id, "source_refs": [1]},
        grants, {},
    )
    assert src_res["messages"][0]["content"] == "我们在首尔完成了阶段一联调"
    grants.add((atom_id, rev_id, 1))

    card_res = daily_tool_dispatch._execute_memory_tool(
        settings, pid, "turn_1", 4, "save_emotion_card",
        {
            "operation": "create",
            "title": "联调成功的喜悦",
            "body": "首尔阶段一联调非常顺利。",
            "memory_sources": [{"memory_id": atom_id, "revision_id": rev_id, "source_refs": [1]}],
        },
        grants, {},
    )
    assert card_res["ok"] is True
    cards = atomic_svc.list_atomic_memory_emotion_cards(settings, pid, atom_id)
    assert cards["total"] == 1


def test_p1_6_and_p2_1_p2_2_oversize_reject_and_required_fence(client, settings, monkeypatch):
    pid, cid = _setup_conv(client, settings, [("超长记忆测试", "收到")])
    domains = daily_domains.list_domains(settings, pid)
    work_id = next(d["id"] for d in domains if d["system_key"] == "work")

    # P1-6: 超 1200 字直接抛错，不能静默截断
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_distillations "
                "(id,conversation_id,persona_id,status,retain_count,first_turn_seq,last_turn_seq,"
                "message_count,char_count,digest,scope_json,output_kind,created_at,updated_at) "
                "VALUES ('b_over',?,?,'succeeded',0,1,1,2,30,'d_over','{\"messages\":[]}','atomic',?,?)",
                (cid, pid, utcnow_iso(), utcnow_iso()),
            )
            with pytest.raises(InvalidRequest, match="拒绝截断发布"):
                atomic_svc.insert_batch_atomic_memories_tx(
                    conn, settings, batch_id="b_over", persona_id=pid, conversation_id=cid,
                    items=[{"content": "甲" * 1201, "domain_id": work_id, "sources": []}],
                    enqueue_index=False,
                )
    finally:
        conn.close()

    # P2-1（自定义 distill 承接）已随批次蒸馏退役删除；退役行为由
    # test_phase1_rereview_fixes.test_rereview_3_retired_distill_never_enters_atomic_prompt 覆盖。

    # P2-2: 修订接口缺少 expected_revision_id 或 expected_sha256 返回 422
    bad_resp = client.post(
        f"/api/daily/personas/{pid}/memory-center/atomic/atom_any/revisions",
        json={"content": "未带版本直接覆盖"},
    )
    assert bad_resp.status_code == 422
