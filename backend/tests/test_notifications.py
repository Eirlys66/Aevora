"""Notification contract: saved replies, precise reads, issue episodes and recovery."""
from dataclasses import replace
from contextlib import closing
import sqlite3
import pytest
from app.db import connect,tx
from app.clock import utcnow_iso
from app.services import notifications as n,daily,daily_distillation,daily_materials
from test_daily_message_recall import chat


def inbox(client,category=None):
    result=client.get('/api/starcore/notifications',params={'category':category} if category else {})
    assert result.status_code==200,result.text
    return result.json()['items']

@pytest.fixture
def conv(client):
    p=client.post('/api/daily/personas',json={'label':'星核测试'}).json()
    return client.post('/api/daily/conversations',json={'persona_id':p['id']}).json()


def batch(conn,c,ident='batch-a',state='failed',digest='a'*64):
    conn.execute("INSERT INTO daily_distillations(id,conversation_id,persona_id,status,retain_count,first_turn_seq,last_turn_seq,message_count,char_count,digest,scope_json,created_at,updated_at) VALUES(?,?,?,?,0,1,1,1,10,?,'{}',?,?)",(ident,c['id'],c['persona_id'],state,digest,utcnow_iso(),utcnow_iso()))
    return ident


def topic(conn,c):
    conn.execute("INSERT INTO daily_topics(id,persona_id,name,normalized_name,round_started_at,round_expires_at,created_at,updated_at) VALUES('topic-a',?,'窗边','窗边','2026-01-01T00:00:00Z','2099-01-01T00:00:00Z',?,?)",(c['persona_id'],utcnow_iso(),utcnow_iso()))
    return 'topic-a'


def run(conn,c,ident,attempt,status='failed',digest='a'*64,kind='create',reason=None):
    conn.execute("INSERT INTO daily_topic_synthesis_runs(id,persona_id,topic_id,round_no,attempt_no,kind,input_digest,input_snapshot,status,token,lease_until,started_at,reason,result_digest_revision_id) VALUES(?,?,'topic-a',1,?,?,?,'{}',?,'synthetic-token','2099-01-01T00:00:00Z','2026-02-01T00:00:00Z',?,?)",(ident,c['persona_id'],attempt,kind,digest,status,reason,'revision-'+ident if status=='published' else None))


def test_reply_is_registered_only_after_saved_and_seen_is_idempotent(client,chat):
    c,control,calls,send,read=chat
    assert send().status_code==200
    reply,_=read(); notices=inbox(client,'reply'); assert len(notices)==1
    assert reply['id']==notices[0]['message_id'];assert '/daily/' in notices[0]['target']
    # Merely viewing inbox/marking notification preview does not read the reply.
    assert client.post('/api/starcore/read',json={'ids':[notices[0]['id']]}).status_code==200
    assert client.get('/api/starcore/counts').json()['reply']['unread']==1
    for _ in range(2):
        assert client.post(f"/api/starcore/conversations/{c['id']}/seen",json={'message_ids':[reply['id']]}).status_code==200
    assert client.get('/api/starcore/counts').json()['reply']['unread']==0
    assert inbox(client,'reply')==[]
    assert len(calls)==1


def test_failed_reply_does_not_notify_and_retry_deduplicates(client,chat):
    _,control,_,send,_=chat;control['fail']=True
    assert send().status_code>=400;assert inbox(client,'reply')==[]
    control['fail']=False;assert send().status_code==200;assert send().status_code==200
    assert len(inbox(client,'reply'))==1


def test_seen_cannot_read_other_conversation_and_does_not_read_later_reply(client,chat):
    c,_,_,send,read=chat;assert send().status_code==200;reply,_=read()
    other=client.post('/api/daily/conversations',json={'persona_id':c['persona_id']}).json()
    client.post(f"/api/starcore/conversations/{other['id']}/seen",json={'message_ids':[reply['id']]})
    assert client.get('/api/starcore/counts').json()['reply']['unread']==1
    client.post(f"/api/starcore/conversations/{c['id']}/seen",json={'message_ids':[reply['id']]})
    assert send('next-reply-0002').status_code==200
    assert client.get('/api/starcore/counts').json()['reply']['unread']==1


def test_events_share_origin_transaction_and_rollback(client,settings,conv):
    conn=connect(settings.db_path)
    try:
        with pytest.raises(RuntimeError),tx(conn):
            batch(conn,conv)
            conn.execute('UPDATE daily_conversations SET distill_auto_paused=1 WHERE id=?',(conv['id'],))
            daily_distillation._event(conn,conv['id'],'daily.distillation.failed',{'batch_id':'batch-a'})
            assert conn.execute('SELECT COUNT(*) FROM starcore_notifications').fetchone()[0]==1
            raise RuntimeError('rollback')
    finally:conn.close()
    assert inbox(client)==[]


def test_t1_recovery_updates_same_issue_and_resets_read_without_claiming_auto(client,settings,conv):
    with closing(connect(settings.db_path)) as conn,tx(conn):
        batch(conn,conv);conn.execute('UPDATE daily_conversations SET distill_auto_paused=1 WHERE id=?',(conv['id'],))
        daily_distillation._event(conn,conv['id'],'daily.distillation.failed',{'batch_id':'batch-a'})
    notice=inbox(client,'action')[0]
    client.post('/api/starcore/read',json={'ids':[notice['id']]})
    assert client.get('/api/starcore/counts').json()['action']['total']==1
    with closing(connect(settings.db_path)) as conn,tx(conn):
        conn.execute("UPDATE daily_distillations SET status='succeeded' WHERE id='batch-a'")
        daily_distillation._event(conn,conv['id'],'daily.distillation.succeeded',{'batch_id':'batch-a','trigger_source':'manual'})
    assert inbox(client,'action')==[]
    recovered=inbox(client,'recovered');assert len(recovered)==1;assert recovered[0]['id']==notice['id'];assert not recovered[0]['read_at'];assert '手动' in recovered[0]['body']


def test_unrelated_t1_success_is_not_recovery(client,settings,conv):
    with closing(connect(settings.db_path)) as conn,tx(conn):
        batch(conn,conv);daily_distillation._event(conn,conv['id'],'daily.distillation.failed',{'batch_id':'batch-a'})
        batch(conn,conv,'batch-b','succeeded','b'*64);daily_distillation._event(conn,conv['id'],'daily.distillation.succeeded',{'batch_id':'batch-b'})
    assert inbox(client,'recovered')==[]


def test_reconcile_deduplicates_paused_t1_and_read_does_not_resume(client,settings,conv):
    with closing(connect(settings.db_path)) as conn,tx(conn):
        conn.execute("UPDATE daily_conversations SET distill_auto_paused=1,distill_auto_error='private path or provider key' WHERE id=?",(conv['id'],))
    n.reconcile(settings);n.reconcile(settings)
    notices=inbox(client,'action');assert len(notices)==1;assert 'private' not in str(notices)
    client.post('/api/starcore/read',json={'ids':[notices[0]['id']]})
    with closing(connect(settings.db_path)) as conn:
        assert conn.execute('SELECT distill_auto_paused FROM daily_conversations WHERE id=?',(conv['id'],)).fetchone()[0]==1


def test_manual_unpause_is_not_reported_as_success(client,settings,conv):
    with closing(connect(settings.db_path)) as conn,tx(conn):conn.execute('UPDATE daily_conversations SET distill_auto_paused=1 WHERE id=?',(conv['id'],))
    n.reconcile(settings)
    with closing(connect(settings.db_path)) as conn,tx(conn):conn.execute('UPDATE daily_conversations SET distill_auto_paused=0 WHERE id=?',(conv['id'],))
    n.reconcile(settings);assert inbox(client,'action')==[];assert inbox(client,'recovered')==[]

@pytest.mark.parametrize('reason,kind',[('同一输入已失败 3 次','topic_exhausted'),('材料不可读：/secret/path','material_unreadable')])
def test_topic_blocks_are_private_and_persistent(client,settings,conv,reason,kind):
    with closing(connect(settings.db_path)) as conn,tx(conn):
        ident=topic(conn,conv)
        conn.execute('UPDATE daily_topics SET synthesis_blocked_at=?,synthesis_blocked_reason=? WHERE id=?',(utcnow_iso(),reason,ident))
        daily_materials._event(conn,persona_id=conv['persona_id'],event_type='daily.topic.blocked',payload={'topic_id':ident,'reason':reason})
    n.reconcile(settings);notices=inbox(client,'action');assert len(notices)==1;assert notices[0]['kind']==kind;assert '/secret' not in str(notices);assert 'kind=topic' in notices[0]['target']

@pytest.mark.parametrize('same_digest,expected',[(True,1),(False,0)])
def test_topic_success_must_match_failed_input(client,settings,conv,same_digest,expected):
    with closing(connect(settings.db_path)) as conn,tx(conn):
        ident=topic(conn,conv);run(conn,conv,'run-failed',1)
        run(conn,conv,'run-success',2,'published','a'*64 if same_digest else 'b'*64)
        daily_materials._event(conn,persona_id=conv['persona_id'],event_type='daily.topic.digest.created',payload={'topic_id':ident,'revision_id':'revision-run-success'})
    assert len(inbox(client,'recovered'))==expected


def test_unreadable_update_is_collected_without_claiming_model_failure(client,settings,conv):
    with closing(connect(settings.db_path)) as conn,tx(conn):
        ident=topic(conn,conv);run(conn,conv,'run-bad-material',1,'aborted',reason='material_unreadable')
        daily_materials._event(conn,persona_id=conv['persona_id'],event_type='daily.topic.coverage.aborted',payload={'topic_id':ident,'run_id':'run-bad-material','reason':'material_unreadable'})
    n.reconcile(settings);assert len(inbox(client,'action'))==1;assert inbox(client)[0]['kind']=='material_unreadable'


def test_missing_model_only_if_enabled_eligible_task(client,settings,conv,monkeypatch):
    from app.services import daily_topic_digests as digests
    n.reconcile(settings);assert inbox(client)==[]
    with closing(connect(settings.db_path)) as conn,tx(conn):ident=topic(conn,conv)
    enabled=replace(settings,topic_digest_enabled=True)
    monkeypatch.setattr(digests,'digest_settings_state',lambda _: {'configured':False})
    n.reconcile(enabled);assert inbox(client)==[]
    monkeypatch.setattr(digests,'_round_members',lambda *a:[{'judgement_paragraphs':[1,2,3]}])
    n.reconcile(enabled);n.reconcile(enabled);assert len(inbox(client,'action'))==1
    monkeypatch.setattr(digests,'digest_settings_state',lambda _: {'configured':True})
    n.reconcile(enabled);assert inbox(client,'action')==[];assert inbox(client,'recovered')[0]['kind']=='model_configured'


def test_api_auth_validation_and_gets_have_no_side_effects(client,settings):
    assert client.get('/api/starcore/counts',headers={'Authorization':''}).status_code==401
    for query in ['?category=bad','?limit=101','?before=0']:
        assert client.get('/api/starcore/notifications'+query).status_code==422
    assert client.post('/api/starcore/read',json={'ids':[]}).status_code==422
    assert client.post('/api/starcore/conversations/unknown/seen',json={'message_ids':['x']}).status_code==404
    with closing(connect(settings.db_path)) as conn:before=conn.total_changes;source=conn.execute('SELECT COUNT(*) FROM daily_events').fetchone()[0]
    assert inbox(client)==[];client.get('/api/starcore/counts')
    with closing(connect(settings.db_path)) as conn:assert conn.execute('SELECT COUNT(*) FROM daily_events').fetchone()[0]==source;assert conn.execute('SELECT COUNT(*) FROM starcore_notifications').fetchone()[0]==0


def test_same_issue_can_notify_again_after_withdrawal(client,settings,conv):
    for _ in range(2):
        with closing(connect(settings.db_path)) as conn,tx(conn):conn.execute("UPDATE daily_conversations SET distill_auto_paused=1,distill_auto_error='same error' WHERE id=?",(conv['id'],))
        n.reconcile(settings);assert len(inbox(client,'action'))==1
        with closing(connect(settings.db_path)) as conn,tx(conn):conn.execute('UPDATE daily_conversations SET distill_auto_paused=0 WHERE id=?',(conv['id'],))
        n.reconcile(settings);assert inbox(client,'action')==[]
    with closing(connect(settings.db_path)) as conn:assert conn.execute('SELECT COUNT(*) FROM starcore_notifications').fetchone()[0]==2


def test_topic_in_place_retry_uses_saved_failure_event(client,settings,conv):
    with closing(connect(settings.db_path)) as conn,tx(conn):
        ident=topic(conn,conv);run(conn,conv,'run-update',1,'published',kind='update')
        daily_materials._event(conn,persona_id=conv['persona_id'],event_type='daily.topic.update.failed',payload={'topic_id':ident,'run_id':'run-update','attempts':1})
        daily_materials._event(conn,persona_id=conv['persona_id'],event_type='daily.topic.digest.updated',payload={'topic_id':ident,'run_id':'run-update','revision_id':'revision-run-update'})
    assert len(inbox(client,'recovered'))==1
    assert '后台重试' in inbox(client,'recovered')[0]['body']


def test_disabled_missing_model_does_not_claim_configuration_repaired(client,settings,conv,monkeypatch):
    from app.services import daily_topic_digests as digests
    with closing(connect(settings.db_path)) as conn,tx(conn):topic(conn,conv)
    monkeypatch.setattr(digests,'digest_settings_state',lambda _: {'configured':False})
    monkeypatch.setattr(digests,'_round_members',lambda *a:[{'judgement_paragraphs':[1,2,3]}])
    n.reconcile(replace(settings,topic_digest_enabled=True));assert len(inbox(client,'action'))==1
    n.reconcile(replace(settings,topic_digest_enabled=False));assert inbox(client,'recovered')==[];assert inbox(client,'action')==[]


def test_old_replies_are_not_backfilled_and_archived_sources_are_hidden(client,chat,settings):
    c,_,_,send,_=chat;assert send().status_code==200
    with closing(connect(settings.db_path)) as conn,tx(conn):conn.execute('DELETE FROM starcore_notifications')
    n.reconcile(settings);assert inbox(client,'reply')==[]
    assert send('another-reply-0003').status_code==200
    with closing(connect(settings.db_path)) as conn,tx(conn):conn.execute('UPDATE daily_conversations SET archived_at=? WHERE id=?',(utcnow_iso(),c['id']))
    assert inbox(client,'reply')==[];assert client.get('/api/starcore/counts').json()['reply']['unread']==0


def test_pagination_has_no_overlap_and_gets_do_not_mark_read(client,settings,conv):
    with closing(connect(settings.db_path)) as conn,tx(conn):
        for i in range(31):n._insert(conn,key=f'page-{i}',category='recovered',kind='test',title='已恢复',body='合成记录',source_kind='topic',source_id=str(i),persona_id=conv['persona_id'])
    first=client.get('/api/starcore/notifications?category=recovered&limit=20').json()
    second=client.get('/api/starcore/notifications',params={'category':'recovered','limit':20,'before':first['next_before']}).json()
    assert len(first['items'])==20 and len(second['items'])==11
    assert not ({i['id'] for i in first['items']}&{i['id'] for i in second['items']})
    assert client.get('/api/starcore/counts').json()['recovered']['unread']==31


def test_seen_routes_reject_oversized_ids_and_foreign_fields(client,conv):
    assert client.post('/api/starcore/read',json={'ids':[2**64]}).status_code==422
    assert client.post(f"/api/starcore/conversations/{conv['id']}/seen",json={'message_ids':['x'*129]}).status_code==422
    assert client.post('/api/starcore/read',json={'ids':[1],'resolve':True}).status_code==422


def test_missing_model_for_ready_update_even_when_initial_digest_disabled(client,settings,conv,monkeypatch):
    from app.services import daily_topic_digests as digests,daily_topic_synthesis as synthesis
    with closing(connect(settings.db_path)) as conn,tx(conn):
        topic(conn,conv);conn.execute("UPDATE daily_topics SET status='active' WHERE id='topic-a'")
        run(conn,conv,'update-ready',1,'coverage_ready',kind='update');conn.execute("UPDATE daily_topic_synthesis_runs SET lease_until='2026-01-01T00:00:00Z'")
    monkeypatch.setattr(digests,'digest_settings_state',lambda _: {'configured':False})
    monkeypatch.setattr(synthesis,'_handoff',lambda *a:{'problems':[]})
    n.reconcile(replace(settings,topic_digest_enabled=False,topic_update_enabled=True))
    assert inbox(client,'action')[0]['kind']=='model_missing'


def test_successful_no_change_after_failure_is_a_recovery(client,settings,conv):
    with closing(connect(settings.db_path)) as conn,tx(conn):
        ident=topic(conn,conv);run(conn,conv,'run-no-change',1,'published',kind='update')
        daily_materials._event(conn,persona_id=conv['persona_id'],event_type='daily.topic.update.failed',payload={'topic_id':ident,'run_id':'run-no-change'})
        daily_materials._event(conn,persona_id=conv['persona_id'],event_type='daily.topic.update.no_change',payload={'topic_id':ident,'run_id':'run-no-change'})
    recovered=inbox(client,'recovered');assert len(recovered)==1;assert '无需修改' in recovered[0]['body']


def test_old_round_block_is_withdrawn_when_new_round_is_blocked(client,settings,conv):
    with closing(connect(settings.db_path)) as conn,tx(conn):
        ident=topic(conn,conv);conn.execute("UPDATE daily_topics SET synthesis_blocked_at=?,synthesis_blocked_reason='失败3次'",(utcnow_iso(),))
    n.reconcile(settings);old_id=inbox(client,'action')[0]['id']
    with closing(connect(settings.db_path)) as conn,tx(conn):conn.execute('UPDATE daily_topics SET current_round_no=2')
    n.reconcile(settings);notices=inbox(client,'action');assert len(notices)==1;assert notices[0]['id']!=old_id


def test_notification_backfill_failure_does_not_block_api(settings,monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import create_app
    def broken(_):raise RuntimeError('synthetic notification scan failure')
    monkeypatch.setattr(n,'reconcile',broken)
    with TestClient(create_app(),headers={'Authorization':'Bearer '+settings.api_token}) as client:
        assert client.get('/api/health').status_code==200
        assert client.get('/api/starcore/counts').status_code==200
