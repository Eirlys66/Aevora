"""Atomic input is dialogue plus image descriptions; tool transcripts stay outside.

Exercise actual outbound requests, legacy recovery and durable transcript retention.
"""

from __future__ import annotations

import json

import pytest

from app.db import connect, tx
from app.errors import UpstreamFailure
from app.services import daily_distillation as dd
from app.services import daily_turn_context as dtc


# ── 夹具 ────────────────────────────────────────────────────


def _persona_and_conversation(client, **options):
    persona = client.post(
        "/api/daily/personas", json={"label": "白名单人格", "ai_persona": "准确"},
    ).json()
    conversation = client.post(
        "/api/daily/conversations", json={"persona_id": persona["id"], **options},
    ).json()
    return persona, conversation


def _configure_models(client):
    for role in ("assistant_primary", "memory_processing"):
        response = client.put(
            f"/api/daily/model-profiles/{role}",
            json={"base_url": "https://provider.invalid/v1", "model": f"test-{role}",
                  "api_key": "k", "max_input_tokens": 2_000_000, "hard_input_tokens": 2_000_000},
        )
        assert response.status_code == 200, response.text


def _send(client, conversation_id, content, key):
    return client.post(
        f"/api/daily/conversations/{conversation_id}/turns",
        json={"content": content, "idempotency_key": key},
    )


def _seed_turn_with_items(settings, conversation_id: str, seq: int, key: str,
                          user_text: str, assistant_text: str,
                          *, tool_name: str | None = None,
                          tool_result: str | None = None,
                          trust_class: str = "tool_data"):
    """造一个完整回合；可选落一条 tool_call_batch + tool_result（execution_state）。"""
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            turn_id, attempt_id = f"t{seq}", f"a{seq}"
            conn.execute(
                "INSERT INTO daily_turns (id,conversation_id,idempotency_key,request_digest,"
                "status,seq,user_message_id,created_at,updated_at) "
                f"VALUES ('{turn_id}','{conversation_id}','{key}','d','completed',{seq},'m{seq}',"
                "datetime('now'),datetime('now'))"
            )
            conn.execute(
                "INSERT INTO daily_source_messages (id,conversation_id,turn_id,content,created_at) "
                f"VALUES ('m{seq}','{conversation_id}','{turn_id}',?,datetime('now'))",
                (user_text,),
            )
            conn.execute(
                "INSERT INTO daily_messages (id,conversation_id,turn_id,role,content,"
                "source_kind,model_role,model_name,created_at) "
                f"VALUES ('r{seq}','{conversation_id}','{turn_id}','assistant',?,"
                "'model_output','assistant_primary','test',datetime('now'))",
                (assistant_text,),
            )
            conn.execute(
                "INSERT INTO daily_turn_attempts (id,turn_id,attempt_no,status,created_at) "
                f"VALUES ('{attempt_id}','{turn_id}',1,'completed',datetime('now'))"
            )
            if tool_name is not None and tool_result is not None:
                dtc.record_item(
                    conn, turn_id=turn_id, attempt_id=attempt_id, ordinal=0,
                    kind="tool_call_batch",
                    payload={"content": None, "tool_calls": [
                        {"id": f"call-{seq}", "type": "function",
                         "function": {"name": tool_name, "arguments": "{}"}},
                    ]},
                    trust_class="assistant_output", material_role="execution_state",
                )
                dtc.record_item(
                    conn, turn_id=turn_id, attempt_id=attempt_id, ordinal=1,
                    kind="tool_result",
                    payload={"tool_call_id": f"call-{seq}", "content": tool_result},
                    trust_class=trust_class, material_role="execution_state",
                    call_id=f"call-{seq}",
                )
        return turn_id
    finally:
        conn.close()


def _seed_background_items(settings, conversation_id: str, turn_id: str):
    """往回合里塞后台注入材料：召回快照与主题快照（绝不能进蒸馏）。"""
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            attempt_id = dtc.successful_attempt_id(conn, turn_id)
            assert attempt_id is not None
            dtc.record_item(
                conn, turn_id=turn_id, attempt_id=attempt_id, ordinal=10,
                kind="recalled_memory",
                payload={"keys": [["batch", "memX", "revX", 1]],
                         "content": "SECRET_RECALLED_BODY 旧记忆正文"},
                trust_class="recalled_background", material_role="memory_background",
                source_kind="batch", entity_id="memX", revision_id="revX",
                paragraph_no=1, sent_at="2026-11-08T00:00:00",
            )
            dtc.record_item(
                conn, turn_id=turn_id, attempt_id=attempt_id, ordinal=11,
                kind="explicit_topic",
                payload={"topic_id": "topicX", "title": "主题X",
                         "content": "SECRET_TOPIC_BODY 主题摘要正文", "keys": []},
                trust_class="recalled_background", material_role="memory_background",
                source_kind="topic_digest", entity_id="topicX",
                revision_id="trevX", sent_at="2026-11-08T00:00:00",
            )
    finally:
        conn.close()


# ── Actual model input and legacy recovery ─────────────────────────────


def _capture_model(captured):
    def model(profile, messages, tools=None):
        captured.append(messages)
        return {"content": json.dumps({"items": []})}
    return model


@pytest.mark.parametrize('tool,trust', [
    ('save_core_memory', 'tool_data'), ('read_memory', 'tool_data'),
    ('call_internal_tool', 'tool_data'), ('load_internal_tools', 'tool_data'),
    ('call_package_tool', 'external_data'), ('forum_read_thread', 'external_data'),
])
def test_all_tool_results_are_excluded_and_transcripts_preserved(client, settings, tool, trust):
    persona, conversation = _persona_and_conversation(client, distill_mode='manual')
    _configure_models(client)
    turn = _seed_turn_with_items(settings, conversation['id'], 1, 'dialogue-only-0001',
        '帮我看看帖子。', '我已经查看，帖子暂未开放回复。', tool_name=tool,
        tool_result='TOOL_ONLY_DETAILS_不要进入T1', trust_class=trust)
    _seed_background_items(settings, conversation['id'], turn)
    conn = connect(settings.db_path)
    before = [tuple(row) for row in conn.execute('SELECT * FROM daily_turn_context_items ORDER BY id')]
    conn.close()
    captured = []
    outcome = dd.run_distillation(settings, conversation['id'], request_model=_capture_model(captured), intent='manual')
    assert outcome['status'] == 'succeeded' and len(captured) == 1
    payload = json.loads(captured[0][1]['content'])
    assert [{k:m[k] for k in ('role','content')} for m in payload['messages']] == [
        {'role': 'user', 'content': '帮我看看帖子。'},
        {'role': 'assistant', 'content': '我已经查看，帖子暂未开放回复。'}]
    assert 'tool_records' not in captured[0][0]['content']
    conn = connect(settings.db_path)
    try:
        assert [tuple(row) for row in conn.execute('SELECT * FROM daily_turn_context_items ORDER BY id')] == before
        scope = json.loads(conn.execute('SELECT scope_json FROM daily_distillations WHERE id=?',
                                      (outcome['batch_id'],)).fetchone()[0])
        assert scope['format_version'] == 3 and scope['input_policy'] == 'dialogue_and_images'
        assert 'context_items' not in scope and len(scope['messages']) == 2
    finally:
        conn.close()


def test_failed_attempt_and_orphan_tool_results_remain_outside_t1(client, settings):
    _, conversation = _persona_and_conversation(client, distill_mode='manual')
    _configure_models(client)
    turn = _seed_turn_with_items(settings, conversation['id'], 1, 'failed-tools-0001', '请执行。', '结果尚未确认。',
                                 tool_name='save_emotion_card', tool_result='FIRST_ATTEMPT_DETAILS')
    conn = connect(settings.db_path)
    with tx(conn):
        conn.execute("INSERT INTO daily_turn_attempts (id,turn_id,attempt_no,status,created_at) "
                     "VALUES ('failed-attempt',?,2,'failed',datetime('now'))", (turn,))
        for ordinal, call_id in enumerate(('known-failed-call', 'orphan-call')):
            if ordinal == 0:
                dtc.record_item(conn, turn_id=turn, attempt_id='failed-attempt', ordinal=0,
                    kind='tool_call_batch', payload={'tool_calls': [{
                        'id': call_id, 'type': 'function', 'function': {'name': 'call_package_tool', 'arguments': '{}'}}]},
                    trust_class='assistant_output', material_role='execution_state')
            dtc.record_item(conn, turn_id=turn, attempt_id='failed-attempt', ordinal=ordinal + 1,
                kind='tool_result', payload={'content': 'FAILED_OR_ORPHAN_TOOL_DETAILS', 'tool_call_id': call_id},
                trust_class='external_data', material_role='execution_state', call_id=call_id)
    before = [tuple(row) for row in conn.execute('SELECT * FROM daily_turn_context_items ORDER BY id')]
    conn.close()
    captured = []
    dd.run_distillation(settings, conversation['id'], request_model=_capture_model(captured), intent='manual')
    assert 'ATTEMPT_DETAILS' not in json.dumps(captured, ensure_ascii=False)
    assert 'FAILED_OR_ORPHAN_TOOL_DETAILS' not in json.dumps(captured, ensure_ascii=False)
    conn = connect(settings.db_path)
    assert [tuple(row) for row in conn.execute('SELECT * FROM daily_turn_context_items ORDER BY id')] == before
    conn.close()


def _legacy_failed_batch(client, settings):
    _, conversation = _persona_and_conversation(client, distill_mode='manual')
    _configure_models(client)
    _seed_turn_with_items(settings, conversation['id'], 1, 'legacy-freeze-0001', '请先等一等。', '好的，暂时不执行。',
                         tool_name='call_internal_tool', tool_result='LEGACY_TOOL_RESULT')
    def fail(*args):
        raise OSError('synthetic upstream failure')
    with pytest.raises(UpstreamFailure):
        dd.run_distillation(settings, conversation['id'], request_model=fail, intent='manual')
    conn = connect(settings.db_path)
    with tx(conn):
        batch = conn.execute('SELECT * FROM daily_distillations WHERE conversation_id=?', (conversation['id'],)).fetchone()
        record = conn.execute("SELECT id,payload_sha256 FROM daily_turn_context_items WHERE kind='tool_result'").fetchone()
        scope = json.loads(batch['scope_json'])
        scope.pop('input_policy')
        scope['context_items'] = [dict(record) | {'tool': 'call_internal_tool', 'compressed_content': 'LEGACY_COMPRESSED_RESULT'},
                                  {'id': 'missing-tool-record', 'payload_sha256': 'missing'}]
        frozen = json.dumps(scope, ensure_ascii=False)
        conn.execute('UPDATE daily_distillations SET scope_json=? WHERE id=?', (frozen, batch['id']))
    conn.close()
    return conversation['id'], batch['id'], frozen


@pytest.mark.parametrize('state', ['failed', 'expired_running'])
def test_legacy_frozen_tools_never_reenter_retry_request(client, settings, state):
    conversation, batch_id, frozen = _legacy_failed_batch(client, settings)
    if state == 'expired_running':
        conn = connect(settings.db_path)
        with tx(conn):
            conn.execute("UPDATE daily_distillations SET status='running' WHERE id=?", (batch_id,))
            conn.execute("UPDATE daily_conversations SET distill_status='running',distill_owner='old-owner',"
                         "distill_expires_at='2000-01-01T00:00:00Z',distill_batch_id=? WHERE id=?", (batch_id, conversation))
        conn.close()
    captured = []
    outcome = dd.run_distillation(settings, conversation, request_model=_capture_model(captured), intent='manual')
    assert outcome['status'] == 'succeeded' and outcome['batch_id'] == batch_id
    assert len(captured) == 1
    assert set(json.loads(captured[0][1]['content'])) == {'messages','timezone'}
    assert 'LEGACY_' not in json.dumps(captured, ensure_ascii=False)
    conn = connect(settings.db_path)
    assert conn.execute('SELECT scope_json FROM daily_distillations WHERE id=?', (batch_id,)).fetchone()[0] == frozen
    conn.close()


def test_atomic_staged_result_is_saved_without_regenerating(client, settings):
    conversation, batch_id, frozen = _legacy_failed_batch(client, settings)
    conn = connect(settings.db_path)
    conn.execute("UPDATE daily_distillations SET status='staged',staged_items_json='[]' WHERE id=?", (batch_id,))
    conn.close()
    def forbidden(*args):
        pytest.fail('staged output must not cause another model call')
    outcome = dd.run_distillation(settings, conversation, request_model=forbidden, intent='manual')
    assert outcome['output_kind'] == 'atomic' and outcome['is_empty_ok']
    conn = connect(settings.db_path)
    assert conn.execute('SELECT scope_json FROM daily_distillations WHERE id=?', (batch_id,)).fetchone()[0] == frozen
    conn.close()


def test_literal_tool_records_in_dialogue_is_not_filtered(client, settings):
    _, conversation = _persona_and_conversation(client, distill_mode='manual')
    _configure_models(client)
    text = '我想讨论 tool_records 字段和工具结果这几个字。'
    _seed_turn_with_items(settings, conversation['id'], 1, 'literal-dialogue-0001', text, '我们只讨论字段含义。')
    captured = []
    dd.run_distillation(settings, conversation['id'], request_model=_capture_model(captured), intent='manual')
    payload = json.loads(captured[0][1]['content'])
    assert payload['messages'][0]['content'] == text and 'tool_records' not in payload
