"""Readable failures must reflect persisted evidence, never infer recovery from attempts."""
from contextlib import closing
import json

import pytest

from app.db import connect, tx
from app.services.daily_distillation import _event
from test_notifications import batch
from test_notification_activity import activities, conversation
from test_daily_nightly_execution import _domain, _plan_item, _run


def atomic_card(client):
    return next(i for i in activities(client)['items'] if i['kind'] == 'atomic')


@pytest.mark.parametrize('code,stage', [
    ('profile_unavailable', '准备整理模型'), ('media_failed', '理解图片'),
    ('missing_sources', '检查记忆依据'), ('model_failed', '生成或检查记忆'),
    ('unknown-/secret/token', '整理记忆'),
])
def test_atomic_failure_translation_and_real_pause(client, settings, conversation, code, stage):
    with closing(connect(settings.db_path)) as c, tx(c):
        batch(c, conversation)
        c.execute('UPDATE daily_distillations SET error_code=?', (code,))
        c.execute('UPDATE daily_conversations SET distill_auto_paused=1 WHERE id=?', (conversation['id'],))
    issues = atomic_card(client)['stats']['issues']
    assert len(issues) == 1 and issues[0]['stage'] == stage
    assert issues[0]['outcome'] == '自动整理已暂停'
    assert '不会自动重试' in issues[0]['next_step']
    assert code not in json.dumps(issues, ensure_ascii=False)


def test_staged_failure_survives_same_row_retry_and_receipt_stays_read(client, settings, conversation):
    with closing(connect(settings.db_path)) as c, tx(c):
        batch(c, conversation, state='staged')
        c.execute("UPDATE daily_distillations SET error_code='snapshot_write_failed'")
        _event(c, conversation['id'], 'daily.distillation.staged',
               {'batch_id': 'batch-a', 'code': 'snapshot_write_failed', 'reason': '/private/not-for-ui'})
    card = atomic_card(client)
    issue = card['stats']['issues'][0]
    assert issue['outcome'] == '结果已暂存' and '无需重新生成' in issue['next_step']
    client.post('/api/starcore/activities/read', json={'ids': [card['id']]})
    receipt = atomic_card(client)['read_at']
    with closing(connect(settings.db_path)) as c, tx(c):
        c.execute("UPDATE daily_distillations SET status='running',error_code=NULL,attempt_count=2")
    assert atomic_card(client)['stats']['issues'][0]['outcome'] == '等待整理结果'
    with closing(connect(settings.db_path)) as c, tx(c):
        c.execute("UPDATE daily_distillations SET status='succeeded',atomic_count=1,remainder_messages=0")
    result = atomic_card(client)
    assert result['read_at'] == receipt and result['id'] == card['id']
    assert result['stats']['issues'][0]['outcome'] == '已恢复'
    assert '/private' not in json.dumps(result)


def test_other_scope_success_does_not_hide_failed_batch_and_get_is_readonly(client, settings, conversation):
    with closing(connect(settings.db_path)) as c, tx(c):
        batch(c, conversation, state='failed')
        batch(c, conversation, 'other', 'succeeded', 'b'*64)
        c.execute("UPDATE daily_distillations SET operation_id='op'")
        c.execute("UPDATE daily_distillations SET error_code='scope_changed' WHERE id='batch-a'")
    with closing(connect(settings.db_path)) as c:
        before = list(c.iterdump())
    issues = atomic_card(client)['stats']['issues']
    assert len(issues) == 1 and issues[0]['outcome'] == '需重新整理'
    assert '原始材料' in issues[0]['message']
    with closing(connect(settings.db_path)) as c:
        assert list(c.iterdump()) == before


def seed_nightly(settings, conversation, states):
    with closing(connect(settings.db_path)) as c, tx(c):
        _domain(c, pid=conversation['persona_id'], skey=None)
        _run(c, pid=conversation['persona_id'])
        for index, (state, code) in enumerate(states):
            _plan_item(c, pid=conversation['persona_id'], iid=f'i{index}', tid=f't{index}', status=state)
            c.execute('UPDATE daily_nightly_plan_items SET error_code=?,error_detail=?,attempts=2 WHERE id=?',
                      (code, '/private/path bearer=secret private-body', f'i{index}'))


def nightly_card(client):
    return next(i for i in activities(client)['items'] if i['kind'] == 'nightly')


def test_nightly_failure_retry_recovery_and_no_raw_error_details(client, settings, conversation):
    seed_nightly(settings, conversation, [
        ('planned', 'TimeoutError'), ('artifact_ready', 'OSError'),
        ('failed', 'retries_exhausted'), ('invalidated', 'stale_reference'),
        ('succeeded', 'RuntimeError'), ('no_change', 'RuntimeError'),
        ('planned', None), ('succeeded', None), ('artifact_ready', None),
    ])
    with closing(connect(settings.db_path)) as c, tx(c):
        c.execute("INSERT OR REPLACE INTO meta(key,value,updated_at) VALUES('daily_background_settings',?, 'now')",
                  (json.dumps({'nightly_consolidation_enabled': True}),))
    card = nightly_card(client)
    issues = card['stats']['issues']
    assert len(issues) == 6  # Plain staged work and extra attempts alone are not failures.
    assert '后台后续轮次会尝试继续' in issues[0]['next_step']
    assert issues[1]['stage'] == '发布主题摘要' and '无需重新生成' in issues[1]['next_step']
    assert issues[2]['outcome'] == '本项已停止' and '不会继续自动重试' in issues[2]['next_step']
    assert issues[3]['outcome'] == '旧计划已失效'
    assert issues[4]['outcome'] == issues[5]['outcome'] == '已恢复'
    assert '无需新增摘要' in issues[5]['next_step']
    for secret in ('secret', '/private', 'private-body', 'TimeoutError', 'OSError', 'RuntimeError'):
        assert secret not in json.dumps(card)
    with closing(connect(settings.db_path)) as c, tx(c):
        c.execute("UPDATE meta SET value=? WHERE key='daily_background_settings'",
                  (json.dumps({'nightly_consolidation_enabled': False}),))
    assert '开关已关闭' in nightly_card(client)['stats']['issues'][0]['next_step']


def test_nightly_stopped_run_does_not_promise_pending_items_will_retry(client, settings, conversation):
    seed_nightly(settings, conversation, [('artifact_ready', 'OSError')])
    with closing(connect(settings.db_path)) as c, tx(c):
        c.execute("UPDATE daily_nightly_runs SET status='failed',fail_count=3,note='/private/secret'")
    issues = nightly_card(client)['stats']['issues']
    assert len(issues) == 2 and '不会再自动续跑' in issues[0]['next_step']
    assert issues[1]['outcome'] == '本轮已停止' and '连续续跑失败 3 次' in issues[1]['message']


def test_nightly_planning_failure_has_no_fabricated_exact_stage(client, settings, conversation):
    seed_nightly(settings, conversation, [])
    with closing(connect(settings.db_path)) as c, tx(c):
        c.execute("UPDATE daily_nightly_runs SET status='planning',fail_count=1")
    issue = nightly_card(client)['stats']['issues'][0]
    assert issue['stage'] == '规划整理任务' and issue['outcome'] == '等待继续整理'
