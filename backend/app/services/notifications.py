"""Owner notification projection; no inference, retries, or changes to source state.

Writes occur with the originating event transaction. Reconciliation backfills only
current actionable conditions, never old replies. All GETs are strictly read-only.
"""
from __future__ import annotations

import sqlite3
from uuid import uuid4
from contextlib import closing
from urllib.parse import urlencode, quote

from ..clock import utcnow_iso
from ..db import connect, tx
from ..errors import NotFound


def _insert(conn, *, key, category, kind, title, body, source_kind, source_id,
            persona_id=None, conversation_id=None, message_id=None, issue_key=None):
    stamp = utcnow_iso()
    if issue_key and conn.execute("SELECT 1 FROM starcore_notifications WHERE issue_key=? AND category='action' AND closed_at IS NULL", (issue_key,)).fetchone():
        return
    if issue_key and conn.execute('SELECT 1 FROM starcore_notifications WHERE dedupe_key=?',(key,)).fetchone():
        key += ':' + uuid4().hex
    conn.execute(
        "INSERT OR IGNORE INTO starcore_notifications "
        "(dedupe_key,issue_key,category,kind,persona_id,conversation_id,message_id,source_kind,source_id,title,body,created_at,updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (key,issue_key,category,kind,persona_id,conversation_id,message_id,source_kind,source_id,title,body,stamp,stamp),
    )


def _recover(conn, *, key, issue_key, kind, title, body, source_kind, source_id,
             persona_id, conversation_id=None):
    if conn.execute('SELECT 1 FROM starcore_notifications WHERE dedupe_key=?',(key,)).fetchone():
        return
    stamp = utcnow_iso()
    # Keep the same card when an actionable incident actually succeeds.
    updated = conn.execute(
        "UPDATE starcore_notifications SET dedupe_key=?,category='recovered',kind=?,title=?,body=?,source_kind=?,source_id=?,updated_at=?,resolved_at=?,closed_at=?,read_at=NULL "
        "WHERE issue_key=? AND category='action' AND closed_at IS NULL",
        (key,kind,title,body,source_kind,source_id,stamp,stamp,stamp,issue_key),
    ).rowcount
    if not updated:
        _insert(conn,key=key,category='recovered',kind=kind,title=title,body=body,
                source_kind=source_kind,source_id=source_id,persona_id=persona_id,conversation_id=conversation_id)


def conversation_event(conn, conversation_id, kind, payload):
    if kind not in {'daily.turn.completed','daily.distillation.failed','daily.distillation.succeeded'}:
        return
    conversation = conn.execute('SELECT persona_id,distill_auto_paused FROM daily_conversations WHERE id=?',(conversation_id,)).fetchone()
    if not conversation:
        return
    persona_id = conversation['persona_id']
    if kind == 'daily.turn.completed':
        ident = payload.get('assistant_message_id')
        message = conn.execute("SELECT id FROM daily_messages WHERE id=? AND conversation_id=? AND role='assistant'",(ident,conversation_id)).fetchone()
        if message:
            _insert(conn,key='reply:'+ident,category='reply',kind='reply',title='有一条未读回复',
                    body='这条回复已经保存，等待你查看。',source_kind='message',source_id=ident,
                    persona_id=persona_id,conversation_id=conversation_id,message_id=ident)
        return
    batch_id = payload.get('batch_id')
    batch = conn.execute('SELECT * FROM daily_distillations WHERE id=? AND conversation_id=?',(batch_id,conversation_id)).fetchone()
    if not batch:
        return
    issue = 't1:'+conversation_id
    if kind.endswith('.failed') and conversation['distill_auto_paused']:
        _insert(conn,key=f't1-failed:{batch_id}',issue_key=issue,category='action',kind='t1_paused',
                title='自动整理已暂停',body='本次整理失败，后台不会自动重试。原对话仍保留，请查看整理设置。',
                source_kind='batch',source_id=batch_id,persona_id=persona_id,conversation_id=conversation_id)
    elif kind.endswith('.succeeded') and batch['status']=='succeeded':
        failure = conn.execute(
            "SELECT 1 FROM daily_events e JOIN daily_distillations d ON d.id=json_extract(e.payload,'$.batch_id') "
            "WHERE e.conversation_id=? AND e.type IN ('daily.distillation.failed','daily.distillation.staged') AND d.digest=? LIMIT 1",
            (conversation_id,batch['digest']),
        ).fetchone()
        incident = conn.execute("SELECT 1 FROM starcore_notifications WHERE issue_key=? AND category='action' AND closed_at IS NULL",(issue,)).fetchone()
        # A success in an unrelated range does not prove that the failed batch recovered.
        if failure:
            manual = payload.get('trigger_source') == 'manual'
            _recover(conn,key='t1-success:'+batch_id,issue_key=issue if incident else '',kind='t1_recovered',
                     title='记忆整理已恢复',body='你手动重试后，这批对话已整理完成。' if manual else '此前失败的同批对话现已整理完成。',
                     source_kind='batch',source_id=batch_id,persona_id=persona_id,conversation_id=conversation_id)


def topic_event(conn, persona_id, kind, payload):
    if kind not in {'daily.topic.blocked','daily.topic.digest.created','daily.topic.digest.updated','daily.topic.update.no_change','daily.topic.synthesis.failed','daily.topic.coverage.aborted','daily.topic.update.aborted'}:
        return
    topic_id = payload.get('topic_id')
    topic = conn.execute('SELECT * FROM daily_topics WHERE id=? AND persona_id=?',(topic_id,persona_id)).fetchone()
    if not topic:
        return
    if kind in {'daily.topic.synthesis.failed','daily.topic.coverage.aborted','daily.topic.update.aborted'}:
        reason=str(payload.get('reason',''))
        if 'unreadable' in reason or '材料不可读' in reason:
            current=conn.execute('SELECT * FROM daily_topic_synthesis_runs WHERE id=? AND topic_id=? AND round_no=?',(payload.get('run_id'),topic_id,topic['current_round_no'])).fetchone()
            if current and current['status']=='aborted':
                synthetic=dict(topic)
                synthetic.update(synthesis_blocked_reason=reason,synthesis_blocked_at=current['finished_at'] or current['started_at'])
                _topic_issue(conn,synthetic)
        return
    if kind=='daily.topic.blocked':
        _topic_issue(conn,topic)
        return
    revision = payload.get('revision_id')
    if kind=='daily.topic.update.no_change':
        run=conn.execute("SELECT * FROM daily_topic_synthesis_runs WHERE id=? AND topic_id=? AND status='published'",(payload.get('run_id'),topic_id)).fetchone()
    else:
        run = conn.execute("SELECT * FROM daily_topic_synthesis_runs WHERE topic_id=? AND result_digest_revision_id=? AND status='published' ORDER BY attempt_no DESC LIMIT 1",(topic_id,revision)).fetchone()
    if not run:
        return
    failed = conn.execute(
        "SELECT 1 FROM daily_topic_synthesis_runs WHERE topic_id=? AND round_no=? AND input_digest=? AND kind=? "
        "AND COALESCE(base_revision_id,'')=COALESCE(?,'') AND status='failed' AND attempt_no<? LIMIT 1",
        (topic_id,run['round_no'],run['input_digest'],run['kind'],run['base_revision_id'],run['attempt_no']),
    ).fetchone()
    if not failed:
        # Update synthesis retries in-place; the run's terminal status loses earlier failures.
        failed=conn.execute("SELECT 1 FROM daily_memory_events WHERE persona_id=? AND type='daily.topic.update.failed' AND json_extract(payload,'$.run_id')=? LIMIT 1",(persona_id,run['id'])).fetchone()
    issue=f"topic:{topic_id}:{run['round_no']}"
    if failed:
        manual = run['trigger']=='manual' or bool(topic['synthesis_resumed_at'] and topic['synthesis_resumed_at'] >= topic['round_started_at'])
        _recover(conn,key='topic-success:'+run['id'],issue_key=issue,kind='topic_recovered',title='主题摘要已恢复',
                 body=('摘要处理已恢复，本轮无需修改已有摘要。' if kind=='daily.topic.update.no_change' else '你解除受阻或手动重试后，摘要现已完成。' if manual else '此前失败的同轮摘要，后台重试后已完成。'),
                 source_kind='topic',source_id=topic_id,persona_id=persona_id)
    else:
        # Only an actual publication settles a material/storage block. No fake retry history.
        active = conn.execute("SELECT 1 FROM starcore_notifications WHERE issue_key=? AND category='action' AND closed_at IS NULL",(issue,)).fetchone()
        if active:
            _recover(conn,key='topic-success:'+run['id'],issue_key=issue,kind='topic_recovered',title='主题摘要已完成',body='此前受阻的主题现已成功发布摘要。',source_kind='topic',source_id=topic_id,persona_id=persona_id)


def _topic_issue(conn, topic):
    reason = topic['synthesis_blocked_reason'] or ''
    unreadable = '材料不可读' in reason or 'material_unreadable' in reason or 'unreadable' in reason
    exhausted = '失败' in reason and ('次' in reason or '上限' in reason) or '用尽' in reason
    if not (unreadable or exhausted):
        return
    _insert(conn,key=f"topic-block:{topic['id']}:{topic['current_round_no']}:{topic['synthesis_blocked_at']}",
            issue_key=f"topic:{topic['id']}:{topic['current_round_no']}",category='action',
            kind='material_unreadable' if unreadable else 'topic_exhausted',
            title='摘要所需材料无法读取' if unreadable else '主题摘要已暂停',
            body='当前材料无法读取，摘要处理已停止。请查看对应主题及材料记录。' if unreadable else '同一输入的摘要处理已达到现有失败上限，需要人工检查后再恢复。',
            source_kind='topic',source_id=topic['id'],persona_id=topic['persona_id'])


def reconcile(settings):
    """No network/body-file reads. Config is read before acquiring the DB write lock."""
    from . import daily_topic_digests as digests
    configured = digests.digest_settings_state(settings)['configured']
    with closing(connect(settings.db_path)) as conn, tx(conn):
        conn.execute("UPDATE starcore_notifications SET closed_at=? WHERE category='action' AND closed_at IS NULL AND persona_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM daily_personas p WHERE p.id=starcore_notifications.persona_id AND p.status='active')",(utcnow_iso(),))
        for c in conn.execute("SELECT c.* FROM daily_conversations c JOIN daily_personas p ON p.id=c.persona_id WHERE p.status='active' AND c.archived_at IS NULL AND c.distill_auto_paused=1"):
            batch = conn.execute("SELECT id FROM daily_distillations WHERE conversation_id=? AND status='failed' ORDER BY created_at DESC,id DESC LIMIT 1",(c['id'],)).fetchone()
            _insert(conn,key=f"paused:{c['id']}:{batch['id'] if batch else c['distill_auto_error']}",issue_key='t1:'+c['id'],
                    category='action',kind='t1_paused',title='自动整理已暂停',body='自动整理遇到问题后已暂停。原对话仍保留，请查看整理设置。',
                    source_kind='batch' if batch else 'conversation',source_id=batch['id'] if batch else c['id'],persona_id=c['persona_id'],conversation_id=c['id'])
        topics=conn.execute("SELECT t.* FROM daily_topics t JOIN daily_personas p ON p.id=t.persona_id WHERE p.status='active' AND t.status<>'archived' AND t.synthesis_blocked_at IS NOT NULL").fetchall()
        for topic in topics:
            _topic_issue(conn,topic)
        # An unreadable input aborts update processing without setting the candidate blocked flag.
        for run in conn.execute("SELECT r.*,t.name,t.current_round_no,t.synthesis_blocked_at,t.synthesis_blocked_reason FROM daily_topic_synthesis_runs r JOIN daily_topics t ON t.id=r.topic_id JOIN daily_personas p ON p.id=t.persona_id WHERE p.status='active' AND t.status<>'archived' AND r.round_no=t.current_round_no AND r.status='aborted' AND (r.reason LIKE '%unreadable%') AND NOT EXISTS (SELECT 1 FROM daily_topic_synthesis_runs newer WHERE newer.topic_id=r.topic_id AND newer.round_no=r.round_no AND newer.attempt_no>r.attempt_no)"):
            topic=dict(run);topic.update(id=run['topic_id'],synthesis_blocked_reason=run['reason'],synthesis_blocked_at=run['finished_at'] or run['started_at'])
            _topic_issue(conn,topic)
        # Missing model is actionable only for an enabled, eligible pending task.
        waiting=None
        if settings.topic_digest_enabled and not configured:
            for topic in digests._candidate_topics(conn,None):
                if not conn.execute("SELECT 1 FROM daily_personas WHERE id=? AND status='active'",(topic['persona_id'],)).fetchone():
                    continue
                if topic['round_expires_at'] <= utcnow_iso():
                    continue
                members=digests._round_members(conn,topic['persona_id'],topic['id'],topic['current_round_no'])
                if digests._threshold_met(members,settings):
                    waiting=topic;break
        if not configured and not waiting and settings.topic_update_enabled:
            from . import daily_topic_synthesis as synthesis
            for run in synthesis._ready_runs(conn,run_id=None,persona_id=None):
                topic=conn.execute("SELECT t.* FROM daily_topics t JOIN daily_personas p ON p.id=t.persona_id WHERE t.id=? AND p.status='active' AND t.status='active' AND t.synthesis_blocked_at IS NULL AND t.current_round_no=?",(run['topic_id'],run['round_no'])).fetchone()
                if topic and run['lease_until'] <= utcnow_iso() and not synthesis._handoff(conn,run)['problems']:
                    waiting=dict(topic)
                    break
        if waiting:
            _insert(conn,key='model-missing:'+utcnow_iso(),issue_key='model:topic_digest',category='action',kind='model_missing',
                    title='摘要模型尚未配置',body='已有主题等待生成摘要，请先配置摘要模型。',
                    source_kind='models',source_id='topic_digest',persona_id=waiting['persona_id'])
        elif configured:
            stamp=utcnow_iso()
            conn.execute("UPDATE starcore_notifications SET category='recovered',kind='model_configured',title='摘要模型配置已补齐',body='已检测到摘要模型配置；连接与任务结果请到对应页面核实。',resolved_at=?,closed_at=?,updated_at=?,read_at=NULL WHERE issue_key='model:topic_digest' AND category='action' AND closed_at IS NULL",(stamp,stamp,stamp))
        else:
            conn.execute("UPDATE starcore_notifications SET closed_at=?,updated_at=? WHERE issue_key='model:topic_digest' AND category='action' AND closed_at IS NULL",(utcnow_iso(),utcnow_iso()))
        # Manual unpause/archival is not evidence of successful processing. Withdraw quietly.
        conn.execute("UPDATE starcore_notifications SET closed_at=? WHERE category='action' AND closed_at IS NULL AND issue_key LIKE 't1:%' AND NOT EXISTS (SELECT 1 FROM daily_conversations c WHERE c.id=starcore_notifications.conversation_id AND c.distill_auto_paused=1 AND c.archived_at IS NULL)",(utcnow_iso(),))
        conn.execute("UPDATE starcore_notifications SET closed_at=? WHERE category='action' AND closed_at IS NULL AND source_kind='topic' AND NOT EXISTS (SELECT 1 FROM daily_topics t WHERE t.id=starcore_notifications.source_id AND t.status<>'archived' AND starcore_notifications.issue_key='topic:'||t.id||':'||t.current_round_no AND (t.synthesis_blocked_at IS NOT NULL OR EXISTS (SELECT 1 FROM daily_topic_synthesis_runs r WHERE r.topic_id=t.id AND r.round_no=t.current_round_no AND r.status='aborted' AND r.reason LIKE '%unreadable%' AND NOT EXISTS (SELECT 1 FROM daily_topic_synthesis_runs newer WHERE newer.topic_id=t.id AND newer.round_no=r.round_no AND newer.attempt_no>r.attempt_no))))",(utcnow_iso(),))


def _readonly(settings):
    conn=sqlite3.connect(settings.db_path.resolve().as_uri()+'?mode=ro',uri=True)
    conn.row_factory=sqlite3.Row
    conn.execute('PRAGMA query_only=ON')
    return conn


_VISIBLE = "(n.persona_id IS NULL OR p.status='active') AND (n.category<>'action' OR n.closed_at IS NULL) AND (n.category<>'reply' OR (c.id IS NOT NULL AND c.archived_at IS NULL AND EXISTS (SELECT 1 FROM daily_messages m WHERE m.id=n.message_id AND m.conversation_id=n.conversation_id)))"
_JOIN = ' FROM starcore_notifications n LEFT JOIN daily_personas p ON p.id=n.persona_id LEFT JOIN daily_conversations c ON c.id=n.conversation_id '


def _target(row):
    persona=row['persona_id']
    if not persona:
        return None
    base='/daily/'+quote(persona,safe='')
    params={}
    if row['conversation_id']:params['conversation']=row['conversation_id']
    if row['category']=='reply':params['message']=row['message_id']
    elif row['source_kind']=='models':params['panel']='models'
    elif row['kind']=='t1_paused':params['settings']='memory'
    elif row['source_kind'] in {'batch','topic','material'}:
        params.update(panel='memoryCenter',kind=row['source_kind'],item=row['source_id'])
    return base+('?' + urlencode(params) if params else '')


def feed(settings, category=None, before=None, limit=25):
    where=_VISIBLE
    params=[]
    if category:
        where+=' AND n.category=?';params.append(category)
        if category=='reply':where+=' AND n.read_at IS NULL'
    if before is not None:
        where+=' AND (n.updated_at,n.id)<(SELECT updated_at,id FROM starcore_notifications WHERE id=?)';params.append(before)
    with closing(_readonly(settings)) as conn:
        rows=conn.execute('SELECT n.*,p.label AS persona_name,c.title AS conversation_name'+_JOIN+'WHERE '+where+' ORDER BY n.updated_at DESC,n.id DESC LIMIT ?',(*params,limit+1)).fetchall()
        items=[]
        for r in rows[:limit]:
            d=dict(r);d['target']=_target(r);d.pop('dedupe_key');d.pop('issue_key');items.append(d)
        return {'items':items,'next_before':rows[limit-1]['id'] if len(rows)>limit else None}


def counts(settings):
    with closing(_readonly(settings)) as conn:
        rows=conn.execute("SELECT n.category,COUNT(*) AS total,SUM(n.read_at IS NULL) AS unread"+_JOIN+'WHERE '+_VISIBLE+' GROUP BY n.category').fetchall()
        data={k:{'total':0,'unread':0} for k in ['action','reply','recovered']}
        for r in rows:data[r['category']]={'total':r['total'],'unread':r['unread'] or 0}
        return data


def mark_read(settings, ids, *, conversation_id=None):
    with closing(connect(settings.db_path)) as conn,tx(conn):
        if conversation_id:
            conversation=conn.execute("SELECT 1 FROM daily_conversations c JOIN daily_personas p ON p.id=c.persona_id WHERE c.id=? AND c.archived_at IS NULL AND p.status='active'",(conversation_id,)).fetchone()
            if not conversation:raise NotFound('会话不存在')
            # IDs are the exact visible saved assistant messages, never "all future replies".
            for ident in ids:
                conn.execute("UPDATE starcore_notifications SET read_at=COALESCE(read_at,?) WHERE category='reply' AND conversation_id=? AND message_id=?",(utcnow_iso(),conversation_id,ident))
        else:
            for ident in ids:
                # Previewing a notification does not read an unseen assistant reply.
                conn.execute("UPDATE starcore_notifications SET read_at=COALESCE(read_at,?) WHERE id=? AND category<>'reply'",(utcnow_iso(),ident))
    return {'ok':True}
