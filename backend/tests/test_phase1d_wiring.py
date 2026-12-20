import asyncio
from dataclasses import replace
import json

from app.clock import utcnow_iso
from app.db import connect, tx
from app.services import (
    daily_atomic_memories as atomic_svc,
    daily_distillation as distill,
    daily_domains,
    daily_memory_browser,
    daily_recall_engine,
    memory_prompts,
)


def test_distill_atomic_prompt_supports_override_and_rollback_without_touching_other_stages(client, settings, monkeypatch):
    # 1. 全局提示词接口列出 distill_atomic；批次蒸馏（distill）已于 2026-12-05 退役，不再出现
    res_list = client.get("/api/daily/memory-prompts")
    assert res_list.status_code == 200
    items = {item["key"]: item for item in res_list.json()["items"]}
    assert "distill_atomic" in items
    assert "distill" not in items

    orig_other = memory_prompts.load(settings, "nightly_digest")

    # 2. 修改 distill_atomic 并测试两版回退
    first_view = items["distill_atomic"]
    save_res = client.put(
        "/api/daily/memory-prompts/distill_atomic",
        json={
            "body": "CUSTOM_ATOMIC_PROMPT_MARKER：请保持第一人称并注意细节。",
            "expected_revision": first_view["revision"],
            "request_id": "req-save-atomic-001",
        },
    )
    assert save_res.status_code == 200
    assert "CUSTOM_ATOMIC_PROMPT_MARKER" in save_res.json()["body"]
    assert memory_prompts.load(settings, "nightly_digest").body == orig_other.body

    # 3. 蒸馏模型调用真实读取到了覆盖后的 distill_atomic 提示词
    persona = client.post("/api/daily/personas", json={"label": "提示词测试", "ai_persona": "温和"}).json()
    pid = persona["id"]
    conv = client.post("/api/daily/conversations", json={"persona_id": pid, "title": "会话"}).json()
    cid = conv["id"]
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute("UPDATE daily_conversations SET distill_mode='manual' WHERE id=?", (cid,))
            conn.execute(
                "INSERT INTO daily_turns "
                "(id,conversation_id,idempotency_key,request_digest,status,attempt_count,seq,"
                "user_message_id,assistant_message_id,created_at,updated_at) "
                "VALUES ('t1',?,'k1','r1','completed',1,1,'u1',NULL,?,?)",
                (cid, now, now),
            )
            conn.execute(
                "INSERT INTO daily_source_messages (id,conversation_id,turn_id,content,created_at) "
                "VALUES ('u1',?,'t1','今天调试提示词',?)",
                (cid, now),
            )
            conn.execute(
                "INSERT INTO daily_messages (id,conversation_id,turn_id,role,content,created_at) "
                "VALUES ('a1',?,'t1','assistant','好，我记下来',?)",
                (cid, now),
            )
            conn.execute("UPDATE daily_turns SET assistant_message_id='a1' WHERE id='t1'")
    finally:
        conn.close()

    seen_prompts = []

    def fake_model(profile, messages, tools=None):
        seen_prompts.append(messages[0]["content"])
        return {"content": '{"items": []}', "usage": {"prompt_tokens": 20, "completion_tokens": 5}}

    monkeypatch.setattr(
        distill,
        "get_chat_profile",
        lambda _s, role: {"model": "fake-distill", "base_url": "http://mock", "context_window": 32000},
    )
    atomic_settings = replace(settings, )
    res = distill.run_distillation(atomic_settings, cid, request_model=fake_model, intent="manual")
    assert res["status"] == "succeeded"
    assert len(seen_prompts) == 1
    assert "CUSTOM_ATOMIC_PROMPT_MARKER" in seen_prompts[0]

    # 4. 回退一版恢复默认
    rb = client.post(
        "/api/daily/memory-prompts/distill_atomic/rollback",
        json={"expected_revision": save_res.json()["revision"], "request_id": "req-rb-atomic-001"},
    )
    assert rb.status_code == 200
    assert "CUSTOM_ATOMIC_PROMPT_MARKER" not in rb.json()["body"]


def test_recall_engine_prepare_excludes_injected_atomic_and_recalls_older_atomic(client, settings, monkeypatch):
    persona = client.post("/api/daily/personas", json={"label": "召回接线", "ai_persona": "温和"}).json()
    pid = persona["id"]
    conv = client.post("/api/daily/conversations", json={"persona_id": pid, "title": "会话"}).json()
    cid = conv["id"]
    domains = daily_domains.list_domains(settings, pid)
    work_id = next(d["id"] for d in domains if d["system_key"] == "work")
    now = utcnow_iso()

    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_distillations "
                "(id,conversation_id,persona_id,status,retain_count,first_turn_seq,last_turn_seq,"
                "message_count,char_count,digest,scope_json,output_kind,created_at,updated_at) "
                "VALUES ('b_old',?,?,'succeeded',0,1,1,2,40,'d_old','{}','atomic',?,?)",
                (cid, pid, now, now),
            )
            created = atomic_svc.insert_batch_atomic_memories_tx(
                conn,
                settings,
                batch_id="b_old",
                persona_id=pid,
                conversation_id=cid,
                items=[
                    {
                        "content": "早期项目记录：我们在首尔部署了 Prometheus 监控告警系统。",
                        "domain_id": work_id,
                        "event_date": "2026-11-10",
                        "event_date_precision": "day",
                        "epistemic_status": "confirmed",
                        "sources": [],
                    },
                    {
                        "content": "最新直注记录：今天刚完成数据库备份校验。",
                        "domain_id": work_id,
                        "event_date": "2026-11-22",
                        "event_date_precision": "day",
                        "epistemic_status": "confirmed",
                        "sources": [],
                    },
                ],
                enqueue_index=False,
            )
            conn.execute(
                "INSERT INTO daily_turns "
                "(id,conversation_id,idempotency_key,request_digest,status,attempt_count,seq,"
                "user_message_id,assistant_message_id,created_at,updated_at) "
                "VALUES ('turn_now',?,'k_now','r_now','pending',1,2,'u_now',NULL,?,?)",
                (cid, now, now),
            )
            conn.execute(
                "INSERT INTO daily_source_messages (id,conversation_id,turn_id,content,created_at) "
                "VALUES ('u_now',?,'turn_now','之前首尔部署的 Prometheus 监控告警系统怎么配的？',?)",
                (cid, now),
            )
    finally:
        conn.close()

    old_atom_id, latest_atom_id = created[0]["id"], created[1]["id"]

    # 记忆中心概览统计包含 atomic 数量
    ov = daily_memory_browser.overview(settings, pid)
    assert ov["counts"]["atomic"] == 2

    from app.services import daily_recall_rank
    fake_profile = {"model": "fake-chat", "base_url": "http://mock", "context_window": 32000}
    monkeypatch.setattr(daily_recall_engine, "get_chat_profile", lambda _s, role="memory_processing": fake_profile)
    monkeypatch.setattr(daily_recall_rank, "get_chat_profile", lambda _s, role="reranker": fake_profile)

    async def fake_route(req, prof, msg):
        return True

    monkeypatch.setattr(daily_recall_engine.daily_recall_shared, "_route", fake_route)

    def fake_rank_model(profile, messages, tools=None):
        user_msg = messages[-1]["content"]
        # 给 Prometheus 原子记忆高分
        return {
            "content": json.dumps({
                "scores": [{"ref": 1, "score": 0.92 if "Prometheus" in user_msg else 0.1, "redundant_with": []}]
            })
        }

    prepared = asyncio.run(
        daily_recall_engine.prepare(
            settings,
            pid,
            cid,
            "turn_now",
            "之前首尔部署的 Prometheus 监控告警系统怎么配的？",
            fake_rank_model,
            exclude_atomic_ids={latest_atom_id},
        )
    )
    injected_ids = [u["source"]["entity_id"] for u in prepared["injected"]]
    assert old_atom_id in injected_ids
    assert latest_atom_id not in injected_ids
    assert "Prometheus" in prepared["context"]
