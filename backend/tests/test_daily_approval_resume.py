"""Real turn/stream orchestration; tools and model transport are isolated fakes."""
import json
import time
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor

import pytest
from app.db import connect, tx
from app.services import daily_executor, daily_distillation, daily_tool_approvals
from test_daily_stream import setup, transport, frame, start, until, stream_response


COMMAND = "printf '%s\\n' '完整命令 <script>不应成为HTML</script>'"


def arrange(client, settings, setup, transport, monkeypatch):
    calls, requests = [], []
    monkeypatch.setattr(daily_executor, 'enabled', lambda _: True)
    def execute(_settings, persona, conv, name, arguments):
        calls.append((name, arguments.copy()))
        return {'ok': True, 'stdout': '批准后的结果' if name == 'run_shell' else '前置读取'}
    monkeypatch.setattr(daily_executor, 'call', execute)
    def model(request):
        body = json.loads(request.content); requests.append(body)
        if len(requests) == 1:
            tools = [
                {'index': 0, 'id': 'prior-read', 'type': 'function', 'function': {'name': 'read_file', 'arguments': '{"path":"notes.txt"}'}},
                {'index': 1, 'id': 'waiting-shell', 'type': 'function', 'function': {'name': 'run_shell', 'arguments': json.dumps({'command': COMMAND, 'cwd': '.', 'timeout': 123})}},
            ]
            return stream_response([frame({'tool_calls': tools}), frame(finish='tool_calls'), b'data: [DONE]\n\n'])
        assert any('批准后的结果' in str(m.get('content')) for m in body['messages'])
        return stream_response([frame({'content': '命令执行完了，结果是批准后的结果。'}), frame(finish='stop'), b'data: [DONE]\n\n'])
    transport(model)
    initial = start(client, setup)
    paused = until(client, setup, initial['turn_id'], lambda s: s['state'] == 'completed')
    assert paused['stop_reason'] == 'approval'
    status = client.get(f'/api/daily/conversations/{setup}/tool-status').json()
    card = status['approvals'][0]
    assert status['pending_count'] == 1 and card['display']['arguments']['command'] == COMMAND
    return calls, requests, paused, card


def test_approve_runs_exact_command_once_and_continues_same_turn(client, settings, setup, transport, monkeypatch):
    calls, requests, paused, card = arrange(client, settings, setup, transport, monkeypatch)
    old_answer = next(i['text'] for i in paused['presentation']['items'] if i['kind']=='answer')
    conn = connect(settings.db_path)
    before = dict(conn.execute('SELECT * FROM daily_tool_approvals WHERE id=?', (card['id'],)).fetchone())
    assert all(i['turn_status'] == 'pending' for i in daily_distillation._timeline(conn, setup))
    conn.close()
    assert [name for name, _ in calls] == ['read_file']
    answer = client.post('/api/daily/tool-approvals/'+card['id'], json={'approved': True})
    assert answer.status_code == 200, answer.text
    assert answer.json()['stream']['turn_id'] == paused['turn_id']
    done = until(client, setup, paused['turn_id'], lambda s: s['state'] == 'completed' and s['attempt_id'] != paused['attempt_id'])
    assert calls == [('read_file', {'path':'notes.txt'}), ('run_shell', {'command':COMMAND, 'cwd':'.', 'timeout':123})]
    assert len(requests) == 2, '续跑应先执行冻结命令，不重新向模型索要一次命令'
    repeated = client.post('/api/daily/tool-approvals/'+card['id'], json={'approved': True})
    assert repeated.status_code in (200,409)
    assert len(calls) == 2
    conn = connect(settings.db_path)
    row = dict(conn.execute('SELECT * FROM daily_tool_approvals WHERE id=?', (card['id'],)).fetchone())
    assert row['scope_json'] == before['scope_json'] and row['scope_sha256'] == before['scope_sha256']
    assert row['uses_used'] == 1 and row['resumed_attempt_id'] == done['attempt_id']
    assert conn.execute('SELECT COUNT(*) FROM daily_source_messages').fetchone()[0] == 1
    assert conn.execute('SELECT COUNT(*) FROM daily_turns').fetchone()[0] == 1
    assert len([i for i in daily_distillation._timeline(conn, setup) if i['kind']=='assistant']) == 1
    conn.close()
    visible = client.get(f'/api/daily/conversations/{setup}/messages').json()['messages']
    assert len([m for m in visible if m['role']=='assistant']) == 1
    assert '批准后的结果' in visible[-1]['content']
    previous = client.get(f"/api/daily/conversations/{setup}/turns/{paused['turn_id']}/presentation?attempt_id={paused['attempt_id']}").json()
    assert next(i['text'] for i in previous['items'] if i['kind']=='answer') == old_answer


def test_reject_does_not_execute_or_call_model(client, settings, setup, transport, monkeypatch):
    calls, requests, paused, card = arrange(client, settings, setup, transport, monkeypatch)
    result = client.post('/api/daily/tool-approvals/'+card['id'], json={'approved': False})
    assert result.status_code == 200 and result.json()['status'] == 'rejected'
    assert 'stream' not in result.json() and len(requests)==1 and len(calls)==1


@pytest.mark.parametrize('failure', ['expired','changed_arguments','failed_turn'])
def test_invalid_confirmation_never_dispatches(client, settings, setup, transport, monkeypatch, failure):
    calls, requests, paused, card = arrange(client, settings, setup, transport, monkeypatch)
    conn=connect(settings.db_path)
    with tx(conn):
        if failure=='expired':
            conn.execute("UPDATE daily_tool_approvals SET expires_at='2000-01-01T00:00:00Z' WHERE id=?",(card['id'],))
        elif failure=='changed_arguments':
            data=json.loads(conn.execute('SELECT display_json FROM daily_tool_approvals WHERE id=?',(card['id'],)).fetchone()[0])
            data['arguments']['command']='a different command'
            conn.execute('UPDATE daily_tool_approvals SET display_json=? WHERE id=?',(json.dumps(data),card['id']))
        else:
            conn.execute("UPDATE daily_turns SET status='failed' WHERE id=?",(paused['turn_id'],))
    conn.close()
    if failure=='expired':
        status=client.get(f'/api/daily/conversations/{setup}/tool-status').json()
        assert status['approvals'][0]['status']=='expired' and status['pending_count']==0
    response=client.post('/api/daily/tool-approvals/'+card['id'],json={'approved':True})
    assert response.status_code==409,response.text
    assert len(calls)==1 and len(requests)==1
    if failure=='expired':
        conn=connect(settings.db_path)
        assert conn.execute('SELECT status FROM daily_tool_approvals WHERE id=?',(card['id'],)).fetchone()[0]=='expired'
        conn.close()


def test_grant_is_scoped_to_original_conversation_and_turn(client, settings, setup, transport, monkeypatch):
    calls, requests, paused, card=arrange(client,settings,setup,transport,monkeypatch)
    conn=connect(settings.db_path)
    with tx(conn):daily_tool_approvals.decide(conn,card['id'],approved=True)
    row=dict(conn.execute('SELECT * FROM daily_tool_approvals WHERE id=?',(card['id'],)).fetchone())
    args=dict(persona_id=row['persona_id'],tool_id=row['tool_id'],scope=json.loads(row['scope_json']))
    assert daily_tool_approvals.find_valid(conn,**args,conversation_id='other',turn_id=row['turn_id']) is None
    assert daily_tool_approvals.find_valid(conn,**args,conversation_id=row['conversation_id'],turn_id='other') is None
    conn.close()


def test_concurrent_approve_cannot_execute_twice(client, settings, setup, transport, monkeypatch):
    calls, requests, paused, card=arrange(client,settings,setup,transport,monkeypatch)
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses=list(pool.map(lambda _:client.post('/api/daily/tool-approvals/'+card['id'],json={'approved':True}),range(2)))
    assert any(r.status_code==200 for r in responses)
    until(client,setup,paused['turn_id'],lambda s:s['state']=='completed' and s['attempt_id']!=paused['attempt_id'])
    assert [name for name,_ in calls].count('run_shell')==1


def test_new_message_blocks_stale_command(client, settings, setup, transport, monkeypatch):
    calls, requests, paused, card=arrange(client,settings,setup,transport,monkeypatch)
    response=client.post(f'/api/daily/conversations/{setup}/turns',json={'content':'现在不做之前那件事了','idempotency_key':'newer-turn'})
    assert response.status_code==200,response.text
    response=client.post('/api/daily/tool-approvals/'+card['id'],json={'approved':True})
    assert response.status_code==409 and len(calls)==1


def test_interruption_after_execution_does_not_replay_command(client, settings, setup, transport, monkeypatch):
    from app.services import daily_approval_resume
    calls, requests, paused, card=arrange(client,settings,setup,transport,monkeypatch)
    def failure(*args):raise RuntimeError('synthetic persistence failure')
    monkeypatch.setattr(daily_approval_resume,'save_continued_answer',failure)
    response=client.post('/api/daily/tool-approvals/'+card['id'],json={'approved':True})
    assert response.status_code==200,response.text
    until(client,setup,paused['turn_id'],lambda s:s['state']=='failed')
    response=client.post('/api/daily/tool-approvals/'+card['id'],json={'approved':True})
    assert response.status_code==409
    assert [name for name,_ in calls].count('run_shell')==1


def test_legacy_expired_records_are_visible_but_not_actionable(client, settings, setup, transport, monkeypatch):
    calls, requests, paused, card=arrange(client,settings,setup,transport,monkeypatch)
    conn=connect(settings.db_path)
    with tx(conn):
        for name,conv in [('old-a',setup),('old-b',setup),('foreign','another-conversation')]:
            daily_tool_approvals.request(conn,persona_id='synthetic',tool_id=None,scope={'tool':name},
                 conversation_id=conv,turn_id=name,now=datetime(2020,1,1,tzinfo=timezone.utc))
    conn.close()
    status=client.get(f'/api/daily/conversations/{setup}/tool-status').json()
    assert len(status['approvals'])==3 and status['pending_count']==1
    assert sum(item['status']=='expired' and not item['actionable'] for item in status['approvals'])==2


def test_expiry_boundary_is_not_an_extra_second_of_authorization(client, settings):
    conn=connect(settings.db_path)
    now=datetime(2026,12,5,tzinfo=timezone.utc)
    with tx(conn):
        row=daily_tool_approvals.request(conn,persona_id='synthetic',tool_id=None,scope={'tool':'boundary'},now=now,ttl_seconds=60)
        daily_tool_approvals.decide(conn,row['id'],approved=True,now=now)
    deadline=now+timedelta(seconds=60)
    assert daily_tool_approvals.find_valid(conn,persona_id='synthetic',tool_id=None,scope={'tool':'boundary'},now=deadline) is None
    with tx(conn):
        conn.execute("UPDATE daily_tool_approvals SET status='pending' WHERE id=?",(row['id'],))
        assert daily_tool_approvals.expire_stale(conn,now=deadline)==1
    conn.close()


def test_consumed_or_resumed_approved_record_does_not_flip_to_expired():
    from app.services import daily_approval_resume

    past = '2020-01-01T00:00:00Z'
    now = datetime(2026, 12, 6, tzinfo=timezone.utc)
    base_row = {
        'id': 'a1', 'persona_id': 'synthetic', 'tool_id': None,
        'scope_json': json.dumps({'tool': 'run_shell', 'command': 'ls', 'display': {'command': 'ls'}}),
        'scope_sha256': '0' * 64, 'status': 'approved', 'uses_allowed': 1, 'uses_used': 0,
        'requested_at': '2020-01-01T00:00:00Z', 'expires_at': past,
        'conversation_id': 'c1', 'turn_id': 't1',
        'resumed_attempt_id': None, 'resume_status': None,
    }
    assert daily_approval_resume.view(base_row, now=now)['status'] == 'expired'
    assert daily_approval_resume.view({**base_row, 'resumed_attempt_id': 'att-1'}, now=now)['status'] == 'approved'
    assert daily_approval_resume.view({**base_row, 'uses_used': 1}, now=now)['status'] == 'approved'


def test_resume_input_raises_conflict_when_source_message_missing(client, settings, setup, transport, monkeypatch):
    from app.errors import Conflict
    from app.services import daily_approval_resume

    calls, requests, paused, card = arrange(client, settings, setup, transport, monkeypatch)
    conn = connect(settings.db_path)
    conn.execute("PRAGMA foreign_keys=OFF")
    with tx(conn):
        conn.execute("UPDATE daily_tool_approvals SET status='approved' WHERE id=?", (card['id'],))
        turn = conn.execute("SELECT user_message_id FROM daily_turns WHERE id=?", (paused['turn_id'],)).fetchone()
        conn.execute("DELETE FROM daily_source_messages WHERE id=?", (turn['user_message_id'],))
        row = dict(conn.execute("SELECT * FROM daily_tool_approvals WHERE id=?", (card['id'],)).fetchone())
    conn.close()

    with pytest.raises(Conflict, match='无法找到原始用户消息'):
        daily_approval_resume.resume_input(settings, row)


def test_resume_replays_frozen_reasoning_content(client, settings, setup, transport, monkeypatch):
    """DeepSeek thinking 契约：重放的 assistant(tool_calls) 消息必须原样回传
    reasoning_content，缺键会被上游按 invalid_request 400 拒收
    （2026-12-10 审批重放挂的根因：resume_call 丢了思考内容）。"""
    calls, requests = [], []
    monkeypatch.setattr(daily_executor, 'enabled', lambda _: True)
    def execute(_settings, persona, conv, name, arguments):
        calls.append((name, arguments.copy()))
        return {'ok': True, 'stdout': '批准后的结果'}
    monkeypatch.setattr(daily_executor, 'call', execute)
    thinking = '需要跑一条命令，先请求批准。'
    def model(request):
        body = json.loads(request.content); requests.append(body)
        if len(requests) == 1:
            tools = [{'index': 0, 'id': 'waiting-shell', 'type': 'function',
                      'function': {'name': 'run_shell', 'arguments': json.dumps({'command': COMMAND})}}]
            return stream_response([
                frame({'reasoning_content': thinking}),
                frame({'tool_calls': tools}), frame(finish='tool_calls'), b'data: [DONE]\n\n'])
        replayed = [m for m in body['messages']
                    if m.get('role') == 'assistant' and m.get('tool_calls')]
        assert replayed, '重放请求必须含 assistant(tool_calls) 消息'
        for m in replayed:
            assert m.get('reasoning_content') == thinking, \
                '重放消息丢了冻结批次的 reasoning_content（thinking 契约）'
        return stream_response([frame({'content': '命令执行完了。'}), frame(finish='stop'), b'data: [DONE]\n\n'])
    transport(model)
    initial = start(client, setup)
    paused = until(client, setup, initial['turn_id'], lambda s: s['state'] == 'completed')
    assert paused['stop_reason'] == 'approval'
    card = client.get(f'/api/daily/conversations/{setup}/tool-status').json()['approvals'][0]
    answer = client.post('/api/daily/tool-approvals/' + card['id'], json={'approved': True})
    assert answer.status_code == 200, answer.text
    until(client, setup, paused['turn_id'],
          lambda s: s['state'] == 'completed' and s['attempt_id'] != paused['attempt_id'])
    assert len(requests) == 2, '续跑只应有一次模型请求'


@pytest.fixture(autouse=True)
def _enable_run_shell_approval_for_resume_tests(monkeypatch):
    monkeypatch.setenv("AEVORA_RUN_SHELL_REQUIRE_APPROVAL", "1")


# ─────────────────────────────────────────────────────────────
# UI-A01/A02/A04：待处理列表只显示实际可操作的请求（2026-12-15）
# ─────────────────────────────────────────────────────────────


def _attention(client):
    return client.get("/api/starcore/attention").json()


@pytest.mark.parametrize("already_approved", [False, True])
def test_stale_approval_hidden_from_list_still_rejected_on_post(client, settings, setup, transport, monkeypatch, already_approved):
    """UI-A01：旧请求被新回合取代后，列表不再提供批准入口，POST 仍由 validate 拒绝。"""
    calls, requests, paused, card = arrange(client, settings, setup, transport, monkeypatch)
    if already_approved:
        conn = connect(settings.db_path)
        with tx(conn):
            daily_tool_approvals.decide(conn, card['id'], approved=True)
        conn.close()
    response = client.post(f'/api/daily/conversations/{setup}/turns',
                           json={'content': '不做之前那件事了', 'idempotency_key': 'newer-turn'})
    assert response.status_code == 200, response.text
    status = client.get(f'/api/daily/conversations/{setup}/tool-status').json()
    item = next(a for a in status['approvals'] if a['id'] == card['id'])
    assert item['actionable'] is False and item['can_approve'] is False and item['can_reject'] is False
    assert item['eligibility'] == 'history' and '新消息' in item['ineligible_reason']
    assert status['pending_count'] == 0
    answer = client.post('/api/daily/tool-approvals/' + card['id'], json={'approved': True})
    assert answer.status_code == 409 and len(calls) == 1


def test_attention_counts_only_eligible_and_shell_copy_promises_resume(client, settings, setup, transport, monkeypatch):
    """UI-A02 + shell 文案：有效待审计入星核并承诺续跑；过期后不再计入。"""
    calls, requests, paused, card = arrange(client, settings, setup, transport, monkeypatch)
    att = _attention(client)
    shell_item = next(i for i in att['items'] if i['id'] == 'attention:approval:' + card['id'])
    assert shell_item['diagnostics']['approval_kind'] == 'shell'
    assert '回合才会继续或结束' in shell_item['next_step']
    conn = connect(settings.db_path)
    with tx(conn):
        conn.execute("UPDATE daily_tool_approvals SET expires_at='2020-01-01T00:00:00Z' WHERE id=?",
                     (card['id'],))
    conn.close()
    att = _attention(client)
    assert 'attention:approval:' + card['id'] not in {i['id'] for i in att['items']}
    status = client.get(f'/api/daily/conversations/{setup}/tool-status').json()
    item = next(a for a in status['approvals'] if a['id'] == card['id'])
    assert item['status'] == 'expired' and item['actionable'] is False


@pytest.mark.parametrize("scenario", ["normal", "archive", "overflow"])
def test_external_destructive_approval_registers_authorization_only(client, settings, transport, monkeypatch, scenario):
    """UI-A04：外部破坏性工具批准仅登记授权——星核文案不承诺自动执行，回执无 stream。"""
    from app.services import daily_tool_approvals
    persona = client.post('/api/daily/personas', json={'label': '外部审批'}).json()
    conv = client.post('/api/daily/conversations', json={'persona_id': persona['id']}).json()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_turns (id, conversation_id, idempotency_key, request_digest, status, "
                "user_message_id, created_at, updated_at) VALUES ('turn_ext', ?, 'k_ext', 'd', 'completed', 'msg_ext', "
                "'2026-12-15T04:00:00Z', '2026-12-15T04:00:05Z')", (conv['id'],))
            conn.execute(
                "INSERT INTO daily_source_messages (id, conversation_id, turn_id, content, created_at) "
                "VALUES ('msg_ext', ?, 'turn_ext', '帮我删掉那条帖子', '2026-12-15T04:00:00Z')", (conv['id'],))
            conn.execute(
                "INSERT INTO daily_turn_attempts (id, turn_id, attempt_no, status, context_schema_version, created_at) "
                "VALUES ('att_ext', 'turn_ext', 1, 'completed', '1', '2026-12-15T04:00:00Z')")
            args = {'post_id': '42'}
            scope = {'package_id': 'pkg_forum', 'tool': 'delete_post',
                     'args_sha256': __import__('hashlib').sha256(json.dumps(
                         args, sort_keys=True, separators=(',', ':')).encode()).hexdigest()}
            row = daily_tool_approvals.request(
                conn, persona_id=persona['id'], tool_id='tool_ext', scope=scope,
                conversation_id=conv['id'], turn_id='turn_ext', uses_allowed=1,
                display={'tool_name': 'delete_post', 'package_id': 'pkg_forum',
                         'arguments': args, 'call_id': 'call_ext', 'attempt_id': 'att_ext'})
    finally:
        conn.close()
    status = client.get(f"/api/daily/conversations/{conv['id']}/tool-status").json()
    item = next(a for a in status['approvals'] if a['id'] == row['id'])
    assert item['actionable'] is True and item['can_approve'] is True and item['can_resume'] is False
    att = _attention(client)
    ext_item = next(i for i in att['items'] if i['id'] == 'attention:approval:' + row['id'])
    assert ext_item['diagnostics']['approval_kind'] == 'external'
    assert '登记' in ext_item['next_step'] and '不会自动执行' in ext_item['next_step']
    assert '回合才会继续或结束' not in ext_item['next_step']
    if scenario == 'archive':
        conn = connect(settings.db_path)
        with tx(conn):
            conn.execute("UPDATE daily_conversations SET archived_at=CURRENT_TIMESTAMP WHERE id=?", (conv['id'],))
        answer = client.post('/api/daily/tool-approvals/' + row['id'], json={'approved': True})
        assert answer.status_code == 409
        assert conn.execute("SELECT status FROM daily_tool_approvals WHERE id=?", (row['id'],)).fetchone()[0] == 'pending'
        conn.close()
        return
    if scenario == 'overflow':
        conn = connect(settings.db_path)
        with tx(conn):
            conn.execute("UPDATE daily_tool_approvals SET requested_at='2020-01-01' WHERE id=?", (row['id'],))
            for j in range(101):
                daily_tool_approvals.request(conn, persona_id=persona['id'], tool_id=None,
                    scope={'tool': str(j)}, conversation_id=conv['id'], turn_id='old'+str(j))
        conn.close()
        status = client.get(f"/api/daily/conversations/{conv['id']}/tool-status").json()
        assert status['pending_count'] == 1 and len(status['approvals']) == 100
        assert 'attention:approval:' + row['id'] in {i['id'] for i in _attention(client)['items']}
        return
    answer = client.post('/api/daily/tool-approvals/' + row['id'], json={'approved': True})
    assert answer.status_code == 200, answer.text
    assert 'stream' not in answer.json()
    status = client.get(f"/api/daily/conversations/{conv['id']}/tool-status").json()
    item = next(a for a in status['approvals'] if a['id'] == row['id'])
    assert item['status'] == 'approved' and item['can_resume'] is False
    assert 'attention:approval:' + row['id'] not in {i['id'] for i in _attention(client)['items']}


def test_timeline_blocking_follows_eligibility(client, settings, setup, transport, monkeypatch):
    """定稿阻塞与资格判断同源：可批准/可续跑才暂缓；过期与被取代的旧请求不阻塞。"""
    calls, requests, paused, card = arrange(client, settings, setup, transport, monkeypatch)
    conn = connect(settings.db_path)
    assert all(i['turn_status'] == 'pending' for i in daily_distillation._timeline(conn, setup))
    # 过期：不再阻塞整理。
    with tx(conn):
        conn.execute("UPDATE daily_tool_approvals SET expires_at='2020-01-01T00:00:00Z' WHERE id=?",
                     (card['id'],))
    assert all(i['turn_status'] != 'pending' for i in daily_distillation._timeline(conn, setup))
    # 恢复有效并批准（未续跑）：真正可续跑的回合保持保护。
    with tx(conn):
        conn.execute("UPDATE daily_tool_approvals SET status='approved', decided_at='2026-12-15T04:00:00Z', "
                     "decided_by='user', expires_at='2099-01-01T00:00:00Z' WHERE id=?", (card['id'],))
    assert all(i['turn_status'] == 'pending' for i in daily_distillation._timeline(conn, setup))
    conn.close()


def test_tool_status_read_does_not_mutate_records(client, settings, setup, transport, monkeypatch):
    """GET（列表）不写库：状态仍由 POST 决定，防重复提交语义不变。"""
    calls, requests, paused, card = arrange(client, settings, setup, transport, monkeypatch)
    for _ in range(2):
        client.get(f'/api/daily/conversations/{setup}/tool-status')
    conn = connect(settings.db_path)
    row = dict(conn.execute('SELECT * FROM daily_tool_approvals WHERE id=?', (card['id'],)).fetchone())
    conn.close()
    assert row['status'] == 'pending' and row['decided_at'] is None


def test_shell_requires_approval_policy_source(monkeypatch, settings):
    """UI-A03：策略判定唯一入口——设置项优先，环境变量兜底。"""
    from app.services.daily_tool_loop import shell_requires_approval
    monkeypatch.delenv('AEVORA_RUN_SHELL_REQUIRE_APPROVAL', raising=False)
    class S:
        run_shell_require_approval = False
    assert shell_requires_approval(S()) is False
    S.run_shell_require_approval = True
    assert shell_requires_approval(S()) is True
    monkeypatch.setenv('AEVORA_RUN_SHELL_REQUIRE_APPROVAL', '1')
    S.run_shell_require_approval = False
    assert shell_requires_approval(S()) is True
    monkeypatch.setenv('AEVORA_RUN_SHELL_REQUIRE_APPROVAL', 'no')
    assert shell_requires_approval(S()) is False
