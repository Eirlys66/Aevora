from dataclasses import replace
import json

import pytest

from app.clock import utcnow_iso
from app.db import connect, tx
from app.services import (
    daily_atomic_memories as atomic_svc,
    daily_distillation as distill,
    daily_recall_index,
)
from app.services import memory_prompt_defaults


def _setup_conv_with_turns(client, settings, turn_pairs: list[tuple[str, str]]):
    persona = client.post("/api/daily/personas", json={"label": "蒸馏测试", "ai_persona": "温和"}).json()
    pid = persona["id"]
    conv = client.post("/api/daily/conversations", json={"persona_id": pid, "title": "测试会话"}).json()
    cid = conv["id"]
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "UPDATE daily_conversations SET distill_mode='manual' WHERE id=?",
                (cid,),
            )
            for idx, (u_text, a_text) in enumerate(turn_pairs, start=1):
                tid = f"turn_{idx}"
                uid = f"umsg_{idx}"
                aid = f"amsg_{idx}"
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
                    (uid, cid, tid, u_text, now),
                )
                conn.execute(
                    "INSERT INTO daily_messages (id,conversation_id,turn_id,role,content,created_at) "
                    "VALUES (?,?,?,'assistant',?,?)",
                    (aid, cid, tid, a_text, now),
                )
                conn.execute("UPDATE daily_turns SET assistant_message_id=? WHERE id=?", (aid, tid))
    finally:
        conn.close()
    return pid, cid


def test_atomic_distillation_end_to_end_empty_batch_delete_and_api(client, settings, monkeypatch):
    pid, cid = _setup_conv_with_turns(client, settings, [
        ("我今天在首尔完成了 Aevora 原子记忆一期开发。", "太棒了，我记下来我们在首尔推进了 Aevora 一期。"),
        ("晚上去吃了烤肉，味道特别好。", "烤肉听起来很香，我记在生活里。"),
    ])
    atomic_settings = replace(settings, distill_atomic_max_messages=50)
    monkeypatch.setattr(
        distill,
        "get_chat_profile",
        lambda _s, role: {"model": "fake-distill", "base_url": "http://mock", "context_window": 32000},
    )

    calls = []

    def fake_model(profile, messages, tools=None):
        calls.append(messages)
        return {
            "content": json.dumps({
                "items": [
                    {
                        "domain": "work",
                        "content": "我陪你在首尔完成了 Aevora 原子记忆一期开发。",
                        "event_date": "2026-11-21",
                        "event_date_precision": "day",
                        "epistemic_status": "confirmed",
                        "cues": ["首尔开发 Aevora 一期"],
                        "entities": ["Aevora", "首尔"],
                        "importance": 0.9,
                        "sources": [
                            {"kind": "user", "message_id": "umsg_1"},
                            {"kind": "assistant", "message_id": "amsg_1"},
                        ],
                    },
                    {
                        "domain": "life",
                        "content": "你晚上去吃了烤肉，觉得味道特别好。",
                        "event_date": "2026-11-21",
                        "event_date_precision": "day",
                        "epistemic_status": "reported",
                        "cues": ["晚上吃烤肉"],
                        "entities": ["烤肉"],
                        "importance": 0.5,
                        "sources": [{"kind": "user", "message_id": "umsg_2"}],
                    },
                ]
            }, ensure_ascii=False),
            "usage": {"prompt_tokens": 500, "completion_tokens": 180},
        }

    res = distill.run_distillation(atomic_settings, cid, request_model=fake_model, intent="manual")
    assert res["status"] == "succeeded"
    assert res["output_kind"] == "atomic"
    assert res["atomic_count"] == 2
    assert len(res["atomic_ids"]) == 2
    assert len(calls) == 1
    browser_base = f"/api/daily/personas/{pid}/memory-center/items/batch/"
    batch_view = client.get(browser_base + res['batch_id'])
    assert batch_view.status_code == 200, batch_view.text
    assert [link['id'] for link in batch_view.json()['links'] if link['kind'] == 'atomic'] == res['atomic_ids']
    assert '首尔' in batch_view.json()['body'] and '烤肉' in batch_view.json()['body']

    # 1. 直注整组包含 2 条原子记忆
    inj1 = distill.select_atomic_memories_for_injection(atomic_settings, cid)
    assert [i["atomic_memory_id"] for i in inj1["injected"]] == res["atomic_ids"]

    # 2. 追加纯寒暄回合，合法产出 0 条原子记忆（is_empty_ok=1）
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_turns "
                "(id,conversation_id,idempotency_key,request_digest,status,attempt_count,seq,"
                "user_message_id,assistant_message_id,created_at,updated_at) "
                "VALUES ('turn_3',?,'idem_3','req_3','completed',1,3,'umsg_3',NULL,?,?)",
                (cid, now, now),
            )
            conn.execute(
                "INSERT INTO daily_source_messages (id,conversation_id,turn_id,content,created_at) "
                "VALUES ('umsg_3',?,'turn_3','早安呀',?)",
                (cid, now),
            )
            conn.execute(
                "INSERT INTO daily_messages (id,conversation_id,turn_id,role,content,created_at) "
                "VALUES ('amsg_3',?,'turn_3','assistant','早安！',?)",
                (cid, now),
            )
            conn.execute("UPDATE daily_turns SET assistant_message_id='amsg_3' WHERE id='turn_3'")
    finally:
        conn.close()

    def fake_empty_model(profile, messages, tools=None):
        return {"content": '{"items": []}', "usage": {"prompt_tokens": 100, "completion_tokens": 10}}

    res_empty = distill.run_distillation(atomic_settings, cid, request_model=fake_empty_model, intent="manual")
    assert res_empty["status"] == "succeeded"
    assert res_empty["atomic_count"] == 0
    assert res_empty["is_empty_ok"] is True
    empty_view = client.get(browser_base + res_empty['batch_id'])
    assert empty_view.status_code == 200, empty_view.text
    assert '整理成功，合法产出 0 条' in empty_view.json()['body']

    # 3. 合法 0 条批次推进了已整理进度，且不冲掉上一次有效整理组的直注！
    conn = connect(settings.db_path)
    try:
        distilled_ids = distill._distilled_message_ids(conn, cid)
        assert {"umsg_1", "amsg_1", "umsg_2", "amsg_2", "umsg_3", "amsg_3"} <= distilled_ids
    finally:
        conn.close()
    inj2 = distill.select_atomic_memories_for_injection(atomic_settings, cid)
    assert [i["atomic_memory_id"] for i in inj2["injected"]] == res["atomic_ids"]

    # 4. 人工删除第 1 条原子记忆不导致批次重抽，原消息仍算已整理
    del_resp = client.delete(f"/api/daily/personas/{pid}/memory-center/atomic/{res['atomic_ids'][0]}")
    assert del_resp.status_code == 200
    conn = connect(settings.db_path)
    try:
        assert "umsg_1" in distill._distilled_message_ids(conn, cid)
    finally:
        conn.close()

    # 5. REST API 列表、详情、修订接口工作正常
    list_resp = client.get(f"/api/daily/personas/{pid}/memory-center/atomic")
    assert list_resp.status_code == 200
    assert list_resp.json()["total"] == 1
    rem_id = res["atomic_ids"][1]
    det = client.get(f"/api/daily/personas/{pid}/memory-center/atomic/{rem_id}").json()
    rev_resp = client.post(
        f"/api/daily/personas/{pid}/memory-center/atomic/{rem_id}/revisions",
        json={
            "content": "你晚上去吃了韩式烤肉，味道特别好。",
            "expected_revision_id": det["revision_id"],
            "expected_sha256": det["content_sha256"],
        },
    )
    assert rev_resp.status_code == 200
    assert rev_resp.json()["revision_no"] == 2

    # 6. 基础索引任务已登记且可构建成功
    jobs = daily_recall_index.claim_jobs(settings, limit=10)
    assert any(j["entity_id"] == rem_id and j["source_kind"] == "atomic_memory" for j in jobs)
    for j in jobs:
        daily_recall_index.run_job(settings, j)


def test_atomic_staged_recovery_does_not_recall_model_and_eviction_requires_index(client, settings, monkeypatch):
    pid, cid = _setup_conv_with_turns(client, settings, [
        ("第一轮聊项目规划。", "收到，我来记下项目规划。"),
        ("第二轮聊部署方案。", "收到，我来记下部署方案。"),
    ])
    atomic_settings = replace(
        settings,
        distill_atomic_max_messages=2,
        distill_atomic_target_tokens=500,
    )
    monkeypatch.setattr(
        distill,
        "get_chat_profile",
        lambda _s, role: {"model": "fake-distill", "base_url": "http://mock", "context_window": 32000},
    )

    batch_num = {"n": 0}

    def fake_multi(profile, messages, tools=None):
        batch_num["n"] += 1
        uid = f"umsg_{batch_num['n']}"
        return {
            "content": json.dumps({
                "items": [{
                    "domain": "work",
                    "content": f"第 {batch_num['n']} 批工作进展：" + ("详细记录" * 20),
                    "event_date": "2026-11-21",
                    "event_date_precision": "day",
                    "epistemic_status": "confirmed",
                    "sources": [{"kind": "user", "message_id": uid}],
                }]
            }, ensure_ascii=False),
        }

    res = distill.run_distillation(atomic_settings, cid, request_model=fake_multi, intent="manual")
    assert res["status"] == "succeeded"
    assert len(res["batches"]) == 2

    # 未建基础索引前，即使超硬预算也禁止退出最早批（记录在 unindexed_blocked）
    inj_before = distill.select_atomic_memories_for_injection(atomic_settings, cid, hard_budget_tokens=10)
    assert len(inj_before["evicted_budget"]) == 0
    assert len(inj_before["unindexed_blocked"]) == 1

    # 构建索引后，超硬预算允许按最早批退出，并在 evicted_budget 中明确可见
    for j in daily_recall_index.claim_jobs(settings, limit=10):
        daily_recall_index.run_job(settings, j)
    inj_after = distill.select_atomic_memories_for_injection(atomic_settings, cid, hard_budget_tokens=10)
    assert len(inj_after["evicted_budget"]) == 1
    assert len(inj_after["injected"]) == 1


# ─────────────────────────────────────────────────────────────
# 相对时间换算（2026-11-23）：提示词第 6 条 + 载荷带消息时间戳
# ─────────────────────────────────────────────────────────────


def test_atomic_payload_carries_message_timestamps_for_relative_dates():
    """“昨天/上周”要换算成绝对日期，模型必须先看到每条消息的时间戳。"""
    messages = [
        {"kind": "user", "message_id": "msg_aaa", "content": "昨天把服务器迁移完了。",
         "created_at": "2026-11-22T10:00:00+08:00"},
        {"kind": "assistant", "message_id": "msg_bbb", "content": "记下了，迁移完成。",
         "created_at": "2026-11-22T10:00:05+08:00"},
    ]
    payload = distill._distill_payload(messages, with_time=True)
    assert [m["created_at"] for m in payload["messages"]] == [
        "2026-11-22T10:00:00+08:00", "2026-11-22T10:00:05+08:00"]
    assert [m["role"] for m in payload["messages"]] == ["user", "assistant"]
    assert payload["messages"][0]["content"] == "昨天把服务器迁移完了。"
    # 提示词要求 sources 用 message_id 引用，载荷必须给出可抄的 id。
    assert [m["message_id"] for m in payload["messages"]] == ["msg_aaa", "msg_bbb"]

    assert distill._distill_payload(messages) == payload

    # 第 6 条要求：相对时间换算 + 按实际精度降级，不许为粗粒度编造具体某日。
    body = memory_prompt_defaults.SPECS["distill_atomic"]["body"]
    assert "结合每条对话消息的时间戳" in body
    assert "month（YYYY-MM）、year（YYYY）或 unknown（null）" in body
    assert "严禁为粗粒度日期编造具体某日" in body


def test_atomic_source_refs_must_quote_payload_message_ids():
    """模型只能用载荷里的 message_id 引用来源；拿时间戳顶替必须被拒绝。

    2026-11-26 线上实测：载荷不带 message_id，模型把 created_at 当 id 填，
    validate_source_refs 整批拒绝 —— 表现为“记忆整理模型调用失败”。
    """
    messages = [
        {"kind": "user", "message_id": "msg_aaa", "content": "昨天迁完了。",
         "created_at": "2026-11-22T10:00:00+08:00", "turn_id": "turn_1"},
        {"kind": "assistant", "message_id": "msg_bbb", "content": "记下了。",
         "created_at": "2026-11-22T10:00:05+08:00", "turn_id": "turn_1"},
    ]
    payload = distill._distill_payload(messages, with_time=True)
    assert [m["message_id"] for m in payload["messages"]] == ["msg_aaa", "msg_bbb"]

    validated = atomic_svc.validate_source_refs(
        [{"kind": "user", "message_id": "msg_aaa"}], frozen_messages=messages)
    assert [v["message_id"] for v in validated] == ["msg_aaa"]

    with pytest.raises(ValueError):
        atomic_svc.validate_source_refs(
            [{"kind": "user", "message_id": "2026-11-22T10:00:00+08:00"}],
            frozen_messages=messages)


@pytest.mark.parametrize('stamp,zone,expected', [
    ('2026-11-27T01:32:13Z', 'Asia/Shanghai', '2026-11-27T09:32:13+08:00'),
    ('2026-11-27T02:50:18Z', 'Asia/Shanghai', '2026-11-27T10:50:18+08:00'),
    ('2026-11-27T03:16:50Z', 'Asia/Shanghai', '2026-11-27T11:16:50+08:00'),
    ('2026-11-26T16:30:00Z', 'Asia/Shanghai', '2026-11-27T00:30:00+08:00'),
    ('2026-11-27T09:32:13+08:00', 'Asia/Shanghai', '2026-11-27T09:32:13+08:00'),
    ('2026-11-27T01:32:13', 'Asia/Shanghai', '2026-11-27T09:32:13+08:00'),
    ('2026-11-27T01:32:13Z', 'America/New_York', '2026-11-26T20:32:13-05:00'),
    ('invalid', 'Asia/Shanghai', None),
    ('', 'Asia/Shanghai', None),
])
def test_atomic_payload_local_time_uses_source_clock_not_extraction(stamp, zone, expected):
    source = {'kind': 'user', 'message_id': 'm1', 'content': '昨天凌晨被吓醒', 'created_at': stamp}
    payload = distill._distill_payload([source], with_time=True, owner_timezone=zone)
    assert payload['timezone'] == zone
    assert payload['messages'][0]['created_at'] == stamp
    assert payload['messages'][0]['local_time'] == expected
    assert payload['messages'][0]['content'] == source['content']
    assert distill._distill_payload([source], owner_timezone=zone) == payload


def test_time_estimate_and_request_use_same_payload(monkeypatch):
    messages = [{'kind': 'user', 'message_id': 'm1', 'content': '刚到公司',
                 'created_at': '2026-11-27T01:32:13Z'}]
    seen = []
    monkeypatch.setattr(distill.token_count, 'count_payload_tokens', lambda request: seen.append(request) or 0)
    distill._request_tokens(messages, '你', with_time=True, owner_timezone='America/New_York')
    assert json.loads(seen[0][-1]['content']) == distill._distill_payload(
        messages, with_time=True, owner_timezone='America/New_York')


@pytest.mark.parametrize('zone,local', [
    ('Asia/Shanghai', '2026-11-27T09:32:13+08:00'),
    ('America/New_York', '2026-11-26T20:32:13-05:00'),
])
def test_atomic_full_request_keeps_custom_prompt_and_utc_source(client, settings, monkeypatch, zone, local):
    from app.services import memory_prompts
    pid, cid = _setup_conv_with_turns(client, settings, [('刚到公司', '记下了')])
    c = connect(settings.db_path)
    for table in ('daily_source_messages', 'daily_messages'):
        c.execute(f'UPDATE {table} SET created_at=?', ('2026-11-27T01:32:13Z',))
    c.close()
    before = memory_prompts.load(settings, 'distill_atomic')
    memory_prompts.change(settings, 'distill_atomic', body='保持我的自定义写作风格。',
                          expected_revision=before.revision, request_id='timezone-custom-prompt-01')
    saved = memory_prompts.load(settings, 'distill_atomic')
    s = replace(settings, owner_timezone=zone)
    monkeypatch.setattr(distill, 'get_chat_profile', lambda *a: {'model': 'mock', 'max_input_tokens': 200000})
    seen = []
    estimates = []
    real_estimate = distill._request_tokens
    def estimate(*a, **kwargs):
        estimates.append(kwargs['owner_timezone'])
        return real_estimate(*a, **kwargs)
    monkeypatch.setattr(distill, '_request_tokens', estimate)
    def request(profile, messages, tools=None):
        seen.append(messages)
        payload = json.loads(messages[-1]['content'])
        assert payload['timezone'] == zone
        assert payload['messages'][0]['local_time'] == local
        assert payload['messages'][0]['created_at'] == '2026-11-27T01:32:13Z'
        assert '保持我的自定义写作风格。' in messages[0]['content']
        assert 'created_at 保留原始存储时间' in messages[0]['content']
        return {'content': json.dumps({'items': [{
            'domain': 'work', 'content': '我记下你到公司的消息。',
            'event_date': local[:10], 'event_date_precision': 'day',
            'epistemic_status': 'reported', 'cues': ['到公司'], 'entities': [], 'importance': 0.5,
            'sources': [{'kind': 'user', 'message_id': 'umsg_1'}],
        }]}), 'usage': {}}
    result = distill.run_distillation(s, cid, request_model=request, intent='manual')
    assert result['status'] == 'succeeded' and len(seen) == 1
    assert estimates and set(estimates) == {zone}
    assert memory_prompts.load(settings, 'distill_atomic') == saved
    c = connect(settings.db_path)
    row = c.execute('SELECT spoken_at FROM daily_atomic_memories WHERE id=?', (result['atomic_ids'][0],)).fetchone()
    assert row['spoken_at'] == '2026-11-27T01:32:13Z'
    c.close()


def test_atomic_items_without_sources_are_rejected():
    """无来源的原子记忆整批拒绝：2026-12-05 事故就是 10 条全空来源被放行。"""
    with pytest.raises(distill.AtomicSourcesMissing) as exc:
        distill._require_atomic_sources([{"content": "给篕玄记账", "sources": []}])
    assert "第 1 条" in str(exc.value)

    # 有来源的照常通过，不误伤
    distill._require_atomic_sources([
        {"content": "x", "sources": [{"kind": "user", "message_id": "m1"}]}
    ])


def test_atomic_prompt_requires_at_least_one_source():
    """提示词必须把“至少一条”写成硬要求，不能只写上限。"""
    fixed = memory_prompt_defaults.SPECS["distill_atomic"]["fixed"]
    assert "至少 1 条来源" in fixed
    assert "1～16 条" in fixed
    assert "最多 8 条" not in fixed


def test_atomic_prompt_entities_scope_excludes_generic_words():
    """entities 限定为原文真实出现的专名，并明确排除通用词与字段名。"""
    fixed = memory_prompt_defaults.SPECS["distill_atomic"]["fixed"]
    assert "人名/实体名/专有名词/项目名/作品名/特殊词" in fixed
    assert "不要出现通用词以及字段名" in fixed


def test_source_refs_cap_is_sixteen():
    """来源上限 16：在第 17 条处截断，而不是按旧的 8 条截。"""
    frozen = [
        {"kind": "user" if i % 2 == 0 else "assistant", "message_id": f"m{i}"}
        for i in range(20)
    ]
    refs = [{"message_id": f"m{i}"} for i in range(20)]
    out = atomic_svc.validate_source_refs(refs, frozen_messages=frozen)
    assert len(out) == 16
    assert out[0]["message_id"] == "m0" and out[-1]["message_id"] == "m15"
    assert atomic_svc.MAX_SOURCES_PER_ATOMIC == 16


def test_atomic_tool_call_response_is_logged_before_reject(settings):
    """AF-R02：带工具调用的响应也要先落原文再拒绝，不留空档。"""
    def request(profile, messages, tools=None):
        return {"content": "{\"items\": []}", "tool_calls": [{"name": "unexpected"}]}

    with pytest.raises(ValueError):
        distill._distill_atomic_with_model(
            settings, "persona_probe", request,
            {"model": "mock", "max_input_tokens": 200000},
            [{"kind": "user", "message_id": "m1", "content": "刚到公司",
              "created_at": "2026-12-05T01:00:00Z"}],
            address="你", prompt_context=("系统提示", ["work"]),
            batch_id="probe_tool_calls", conversation_id="probe_conv",
        )
    files = list((settings.root / "data" / "model_logs").rglob("*.json"))
    entries = [json.loads(item.read_text(encoding="utf-8")) for item in files]
    hit = [e for e in entries
           if e.get("batch_id") == "probe_tool_calls" and e.get("status") == "rejected"]
    assert hit, [e.get("status") for e in entries]
    assert hit[0]["error"] == "unexpected_tool_calls"
    assert hit[0]["content"] == "{\"items\": []}"
