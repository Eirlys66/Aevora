import json
from dataclasses import replace
import hashlib

import pytest

from app.services import daily_tool_dispatch
from app.clock import utcnow_iso
from app.db import connect, tx
from app.errors import Conflict, InvalidRequest, UpstreamFailure
from app.services import daily_atomic_memories as atomic_svc, daily_distillation as distill, daily_domains
from tests.test_phase1_audit_fixes import _setup_conv


def test_rereview_1_lease_expiry_before_publish_does_not_lock_db_and_stages(client, settings, monkeypatch):
    pid, cid = _setup_conv(client, settings, [("租约过期测试", "收到")])
    atomic_settings = replace(settings, )
    monkeypatch.setattr(
        distill, "get_chat_profile",
        lambda _s, role="memory_processing": {"model": "fake", "base_url": "http://mock", "context_window": 32000},
    )

    calls = {"n": 0}

    def expire_lease_during_model(profile, messages, tools=None):
        calls["n"] += 1
        # 让会话与批次租约在模型返回前过期（模拟慢模型耗时超过租约，但未被他人接管）
        c = connect(settings.db_path)
        try:
            with tx(c):
                c.execute(
                    "UPDATE daily_conversations SET distill_expires_at='2000-01-01T00:00:00Z' WHERE id=?",
                    (cid,),
                )
        finally:
            c.close()
        return {
            "content": json.dumps({"items": [{
                "domain": "work",
                "content": "我记录了租约过期恢复。",
                "sources": [{"kind": "user", "message_id": "umsg_1"}],
            }]}, ensure_ascii=False),
            "usage": {"prompt_tokens": 50, "completion_tokens": 20},
        }

    # 不得报 database is locked，必须进入 staged 并释放会话锁
    with pytest.raises(Conflict, match="租约已过期"):
        distill.run_distillation(atomic_settings, cid, request_model=expire_lease_during_model, intent="manual")
    assert calls["n"] == 1

    conn = connect(settings.db_path)
    try:
        conv_row = conn.execute("SELECT distill_status FROM daily_conversations WHERE id=?", (cid,)).fetchone()
        batch_row = conn.execute("SELECT status, staged_items_json FROM daily_distillations WHERE conversation_id=?", (cid,)).fetchone()
        assert conv_row["distill_status"] != "running"
        assert batch_row["status"] == "staged"
        assert batch_row["staged_items_json"] is not None
    finally:
        conn.close()

    # 重试直接复用 staged 产物，不再调用模型
    res = distill.run_distillation(atomic_settings, cid, request_model=expire_lease_during_model, intent="manual")
    assert res["status"] == "succeeded"
    assert calls["n"] == 1


def test_rereview_2_oversize_atomic_output_fails_cleanly_and_releases_lock(client, settings, monkeypatch):
    pid, cid = _setup_conv(client, settings, [("超长产物测试", "收到")])
    atomic_settings = replace(settings, )
    monkeypatch.setattr(
        distill, "get_chat_profile",
        lambda _s, role="memory_processing": {"model": "fake", "base_url": "http://mock", "context_window": 32000},
    )

    def oversize_model(profile, messages, tools=None):
        return {
            "content": json.dumps({"items": [{
                "domain": "work",
                "content": "超" * 1205,
                "sources": [{"kind": "user", "message_id": "umsg_1"}],
            }]}, ensure_ascii=False),
        }

    with pytest.raises(InvalidRequest, match="拒绝截断发布"):
        distill.run_distillation(atomic_settings, cid, request_model=oversize_model, intent="manual")

    conn = connect(settings.db_path)
    try:
        conv_row = conn.execute("SELECT distill_status FROM daily_conversations WHERE id=?", (cid,)).fetchone()
        batch_row = conn.execute("SELECT status, staged_items_json FROM daily_distillations WHERE conversation_id=?", (cid,)).fetchone()
        assert conv_row["distill_status"] != "running", "锁必须已释放"
        assert batch_row["status"] == "failed"
        assert batch_row["staged_items_json"] is None, "坏产物不得留在 staged_items_json"
    finally:
        conn.close()


def test_rereview_3_retired_distill_never_enters_atomic_prompt(client, settings, monkeypatch):
    pid, cid = _setup_conv(client, settings, [("提示词格式隔离", "收到")])
    # 批次蒸馏（key=distill）已于 2026-12-05 退役：不再列出、不再可写。
    items = {i["key"]: i for i in client.get("/api/daily/memory-prompts").json()["items"]}
    assert "distill" not in items
    assert client.put(
        "/api/daily/memory-prompts/distill",
        json={"body": "CUSTOM_PROSE_ONLY_MARKER", "expected_revision": "any", "request_id": "req-prose-only-001"},
    ).status_code == 404

    # 即使库里残留旧的 distill 行，也不得再拼进原子抽取提示词。
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_memory_prompts (key,current_body,current_revision,current_saved_at,"
                "last_request_id,last_request_digest) VALUES ('distill','CUSTOM_PROSE_ONLY_MARKER',?,?,?,?)",
                (utcnow_iso(), utcnow_iso(), "legacy-request", "legacy-digest"),
            )
    finally:
        conn.close()

    seen_prompts = []

    def fake_model(profile, messages, tools=None):
        seen_prompts.append(messages[0]["content"])
        return {"content": '{"items": []}'}

    monkeypatch.setattr(
        distill, "get_chat_profile",
        lambda _s, role="memory_processing": {"model": "fake", "base_url": "http://mock", "context_window": 32000},
    )
    res = distill.run_distillation(replace(settings, ), cid, request_model=fake_model, intent="manual")
    assert res["status"] == "succeeded"
    assert "CUSTOM_PROSE_ONLY_MARKER" not in seen_prompts[0]
    assert '{"title": "不超过 40 字的标题"' not in seen_prompts[0]



def test_rereview_4_read_and_list_emotion_card_revisions_on_atomic_memory(client, settings):
    pid, cid = _setup_conv(client, settings, [("心语卡读取测试", "收到")])
    domains = daily_domains.list_domains(settings, pid)
    work_id = next(d["id"] for d in domains if d["system_key"] == "work")
    u_sha = hashlib.sha256("心语卡读取测试".encode()).hexdigest()

    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_distillations "
                "(id,conversation_id,persona_id,status,retain_count,first_turn_seq,last_turn_seq,"
                "message_count,char_count,digest,scope_json,output_kind,created_at,updated_at) "
                "VALUES ('b_ec',?,?,'succeeded',0,1,1,2,20,'d_ec','{\"messages\":[]}','atomic',?,?)",
                (cid, pid, utcnow_iso(), utcnow_iso()),
            )
            created = atomic_svc.insert_batch_atomic_memories_tx(
                conn, settings, batch_id="b_ec", persona_id=pid, conversation_id=cid,
                items=[{
                    "content": "我记录了心语卡读取测试。",
                    "domain_id": work_id,
                    "sources": [{"kind": "user", "message_id": "umsg_1", "content_sha256": u_sha, "turn_id": "turn_1"}],
                }],
                enqueue_index=False,
            )
    finally:
        conn.close()

    atom_id = created[0]["id"]
    rev_id = created[0]["revision_id"]
    grants = {(atom_id, rev_id, 1)}
    saved = daily_tool_dispatch._execute_memory_tool(
        settings, pid, "turn_1", 1, "save_emotion_card",
        {
            "operation": "create",
            "title": "原子心语测试",
            "body": "这是挂在原子记忆上的心语卡正文。",
            "memory_sources": [{"memory_id": atom_id, "revision_id": rev_id, "source_refs": [1]}],
        },
        grants, {},
    )
    card_id = saved["card_id"]

    # list_emotion_card_revisions & read_memory_emotion_card 均可正常读取
    revs = daily_tool_dispatch._execute_memory_tool(
        settings, pid, "turn_1", 2, "list_emotion_card_revisions",
        {"memory_id": atom_id, "card_id": card_id}, grants, {},
    )
    assert revs["total_count"] == 1

    read_card = daily_tool_dispatch._execute_memory_tool(
        settings, pid, "turn_1", 3, "read_memory_emotion_card",
        {"memory_id": atom_id, "card_id": card_id}, grants, {},
    )
    assert read_card["card_id"] == card_id
    assert "这是挂在原子记忆上的心语卡正文" in read_card["body"]


def test_rereview2_db_publish_failure_stages_and_releases_lock(client, settings, monkeypatch):
    pid, cid = _setup_conv(client, settings, [("数据库写入失败测试", "收到")])
    atomic_settings = replace(settings, )
    monkeypatch.setattr(
        distill, "get_chat_profile",
        lambda _s, role="memory_processing": {"model": "fake", "base_url": "http://mock", "context_window": 32000},
    )

    calls = {"n": 0}

    def ok_model(profile, messages, tools=None):
        calls["n"] += 1
        return {
            "content": json.dumps({"items": [{
                "domain": "work",
                "content": "我记录了数据库发布失败恢复测试。",
                "sources": [{"kind": "user", "message_id": "umsg_1"}],
            }]}, ensure_ascii=False),
        }

    orig_insert = atomic_svc.insert_batch_atomic_memories_tx
    monkeypatch.setattr(
        atomic_svc, "insert_batch_atomic_memories_tx",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("sqlite write error")),
    )

    with pytest.raises(UpstreamFailure):
        distill.run_distillation(atomic_settings, cid, request_model=ok_model, intent="manual")
    assert calls["n"] == 1

    conn = connect(settings.db_path)
    try:
        conv_row = conn.execute("SELECT distill_status FROM daily_conversations WHERE id=?", (cid,)).fetchone()
        batch_row = conn.execute(
            "SELECT status, error_code, staged_items_json FROM daily_distillations WHERE conversation_id=?",
            (cid,),
        ).fetchone()
        assert conv_row["distill_status"] is None, "数据库发布失败后必须立即放锁"
        assert batch_row["status"] == "staged"
        assert batch_row["error_code"] == "commit_failed"
        assert batch_row["staged_items_json"] is not None
    finally:
        conn.close()

    # 恢复后重试直接复用 staged 产物，不再调用模型
    monkeypatch.setattr(atomic_svc, "insert_batch_atomic_memories_tx", orig_insert)
    res = distill.run_distillation(atomic_settings, cid, request_model=ok_model, intent="manual")
    assert res["status"] == "succeeded"
    assert calls["n"] == 1


def test_rereview2_generated_assistant_image_survives_staged_recovery(client, settings, monkeypatch):
    pid, cid = _setup_conv(client, settings, [("帮我画一张图", "画好了，发给你")])
    now = utcnow_iso()
    img_sha = hashlib.sha256(b"gen-png").hexdigest()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_assets "
                "(id,persona_id,conversation_id,kind,origin,mime_type,size_bytes,sha256,storage_relpath,"
                "status,extraction_status,extraction_version,created_at) "
                "VALUES ('asset_gen',?,?,'image','model_generated','image/png',7,?,'assets/gen.png','ready','ready','v3',?)",
                (pid, cid, img_sha, now),
            )
            conn.execute(
                "INSERT INTO daily_message_assets "
                "(id,turn_id,source_message_id,assistant_message_id,asset_id,ordinal,purpose,created_at) "
                "VALUES ('ma_gen','turn_1',NULL,'amsg_1','asset_gen',0,'generated_output',?)",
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
        lambda _s, frozen, _req: [{"asset_id": a.get("asset_id") or a.get("id"), "description": "一张生成的配图"} for a in frozen],
    )

    calls = {"n": 0}

    def model_gen(profile, messages, tools=None):
        calls["n"] += 1
        return {
            "content": json.dumps({"items": [{
                "domain": "work",
                "content": "我为你生成了一张配图。",
                "sources": [{"kind": "assistant", "message_id": "amsg_1"}],
            }]}, ensure_ascii=False),
        }

    # 第一次快照落盘失败 → 进入 staged
    orig_materialize = atomic_svc.materialize_batch_snapshot
    monkeypatch.setattr(
        atomic_svc, "materialize_batch_snapshot",
        lambda *a, **kw: (_ for _ in ()).throw(OSError("disk full")),
    )
    with pytest.raises(UpstreamFailure):
        distill.run_distillation(atomic_settings, cid, request_model=model_gen, intent="manual")
    assert calls["n"] == 1

    # 第二次恢复成功 → 不重调模型，且生成图片附件关联必须保留
    monkeypatch.setattr(atomic_svc, "materialize_batch_snapshot", orig_materialize)
    res = distill.run_distillation(atomic_settings, cid, request_model=model_gen, intent="manual")
    assert res["status"] == "succeeded"
    assert calls["n"] == 1
    detail = atomic_svc.read_atomic_memory(settings, res["atomic_ids"][0], persona_id=pid)
    assert len(detail["assets"]) == 1
    assert detail["assets"][0]["asset_id"] == "asset_gen"
    assert detail["assets"][0]["extraction_version"] == "v3"
