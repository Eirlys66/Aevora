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
        message = conn.execute("SELECT id FROM daily_visible_replies WHERE id=? AND conversation_id=? AND role='assistant'",(ident,conversation_id)).fetchone()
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


def reconcile(settings):
    """Backfill current conversation incidents without network or body-file reads."""
    with closing(connect(settings.db_path)) as conn, tx(conn):
        conn.execute("UPDATE starcore_notifications SET closed_at=? WHERE category='action' AND closed_at IS NULL AND persona_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM daily_personas p WHERE p.id=starcore_notifications.persona_id AND p.status='active')",(utcnow_iso(),))
        for c in conn.execute("SELECT c.* FROM daily_conversations c JOIN daily_personas p ON p.id=c.persona_id WHERE p.status='active' AND c.archived_at IS NULL AND c.distill_auto_paused=1"):
            batch = conn.execute("SELECT id FROM daily_distillations WHERE conversation_id=? AND status='failed' ORDER BY created_at DESC,id DESC LIMIT 1",(c['id'],)).fetchone()
            _insert(conn,key=f"paused:{c['id']}:{batch['id'] if batch else c['distill_auto_error']}",issue_key='t1:'+c['id'],
                    category='action',kind='t1_paused',title='自动整理已暂停',body='自动整理遇到问题后已暂停。原对话仍保留，请查看整理设置。',
                    source_kind='batch' if batch else 'conversation',source_id=batch['id'] if batch else c['id'],persona_id=c['persona_id'],conversation_id=c['id'])
        # Manual unpause/archival is not evidence of successful processing. Withdraw quietly.
        now_r = utcnow_iso()
        conn.execute("UPDATE starcore_notifications SET closed_at=? WHERE category='action' AND closed_at IS NULL AND issue_key LIKE 't1:%' AND NOT EXISTS (SELECT 1 FROM daily_conversations c WHERE c.id=starcore_notifications.conversation_id AND c.distill_auto_paused=1 AND c.archived_at IS NULL)",(now_r,))
        # Close expired studio delegation locks & manually reopened studio auto-disabled actions.
        conn.execute(
            "UPDATE starcore_notifications SET closed_at=?, resolved_at=COALESCE(resolved_at, ?) "
            "WHERE category='action' AND closed_at IS NULL AND issue_key LIKE 'studio-lock:%' "
            "AND NOT EXISTS (SELECT 1 FROM studio_persona_controls spc "
            "WHERE 'studio-lock:' || spc.persona_id = starcore_notifications.issue_key "
            "AND spc.enabled=1 AND spc.locked_until IS NOT NULL AND spc.locked_until > ?)",
            (now_r, now_r, now_r),
        )
        conn.execute(
            "UPDATE starcore_notifications SET closed_at=?, resolved_at=COALESCE(resolved_at, ?) "
            "WHERE category='action' AND closed_at IS NULL AND issue_key LIKE 'studio-disabled:%' "
            "AND NOT EXISTS (SELECT 1 FROM studio_persona_controls spc "
            "WHERE 'studio-disabled:' || spc.persona_id = starcore_notifications.issue_key "
            "AND spc.enabled=0 AND spc.disabled_reason='auto_failure_guard')",
            (now_r, now_r),
        )


def _readonly(settings):
    conn=sqlite3.connect(settings.db_path.resolve().as_uri()+'?mode=ro',uri=True)
    conn.row_factory=sqlite3.Row
    conn.execute('PRAGMA query_only=ON')
    return conn


_VISIBLE = "(n.persona_id IS NULL OR p.status='active') AND (n.category<>'action' OR n.closed_at IS NULL) AND (n.category<>'reply' OR (c.id IS NOT NULL AND c.archived_at IS NULL AND EXISTS (SELECT 1 FROM daily_visible_replies m WHERE m.id=n.message_id AND m.conversation_id=n.conversation_id)))"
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
    elif row['source_kind'] == 'studio':
        sp = {'tab': 'studio', 'persona': persona}
        if row['source_id'] and row['source_id'] != persona:
            sp['creation'] = row['source_id']
        return '/workspace?' + urlencode(sp)
    elif row['source_kind'] in {'batch','topic'}:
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


def mark_read(settings, ids, *, conversation_id=None, category=None):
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
                conn.execute("UPDATE starcore_notifications SET read_at=COALESCE(read_at,?) WHERE id=? AND category<>'reply' "
                             "AND (? IS NULL OR category=?)",(utcnow_iso(),ident,category,category))
    return {'ok':True}


def _persona_label(conn, persona_id: str) -> str:
    row = conn.execute("SELECT label FROM daily_personas WHERE id=?", (persona_id,)).fetchone()
    return str(row["label"]) if row and row["label"] else persona_id


def record_studio_guard_event(conn, persona_id: str, guard: dict, status_snap: dict, *, creation_id: str | None = None) -> None:
    event = guard.get("guard_event")
    label = _persona_label(conn, persona_id)
    src_id = creation_id or persona_id
    today = utcnow_iso()[:10]
    if event == "first_round_locked":
        locked_until = str(guard.get("locked_until") or status_snap.get("locked_until") or "")
        qsum = str(status_snap.get("quota_summary") or "")
        rounds = int(guard.get("failure_rounds_today") or 1)
        _insert(
            conn,
            key=f"studio-lock:{persona_id}:{today}:{rounds}",
            issue_key=f"studio-lock:{persona_id}",
            category="action",
            kind="studio_delegation_locked",
            title=f"{label} 的 Codex 委托已临时锁定 2 小时",
            body=f"因连续失败 3 次触发保护，{label} 的 Codex 委托已锁定至 {locked_until}（到期后自动解锁，期间仍可自行创作）。{qsum}。",
            source_kind="studio",
            source_id=src_id,
            persona_id=persona_id,
        )
    elif event == "auto_disabled":
        stamp = str(guard.get("disabled_at") or utcnow_iso())
        # Close any superseded 2-hour lock action for this persona.
        conn.execute(
            "UPDATE starcore_notifications SET closed_at=?, resolved_at=COALESCE(resolved_at, ?) "
            "WHERE category='action' AND closed_at IS NULL AND issue_key=?",
            (stamp, stamp, f"studio-lock:{persona_id}"),
        )
        _insert(
            conn,
            key=f"studio-disabled:{persona_id}:{stamp}",
            issue_key=f"studio-disabled:{persona_id}",
            category="action",
            kind="studio_auto_disabled",
            title=f"{label} 的自主创作已自动关闭",
            body=f"当日连续失败两次达到保护门槛，已自动关闭 {label} 的自主创作。作品与历史均已保留，需你在工作室重新打开，次日不会自动恢复。",
            source_kind="studio",
            source_id=src_id,
            persona_id=persona_id,
        )


def resolve_studio_auto_disabled(conn, persona_id: str) -> None:
    stamp = utcnow_iso()
    conn.execute(
        "UPDATE starcore_notifications SET closed_at=?, resolved_at=?, updated_at=? "
        "WHERE category='action' AND closed_at IS NULL AND issue_key=?",
        (stamp, stamp, stamp, f"studio-disabled:{persona_id}"),
    )


def record_studio_quota_exhausted(conn, persona_id: str, status_snap: dict, *, creation_id: str | None = None) -> None:
    label = _persona_label(conn, persona_id)
    today = utcnow_iso()[:10]
    limit = int(status_snap.get("daily_limit") or 0)
    reset_at = str(status_snap.get("reset_at") or "")
    _insert(
        conn,
        key=f"studio-quota:{persona_id}:{today}",
        category="recovered",
        kind="studio_quota_exhausted",
        title=f"{label} 今日 Codex 委托额度已用尽",
        body=f"{label} 今日已用完 {limit} 次 Codex 委托额度（下次重置：{reset_at}），期间仍可自行编辑、预览与展示作品。",
        source_kind="studio",
        source_id=creation_id or persona_id,
        persona_id=persona_id,
    )


def record_studio_rework_warning(
    conn,
    persona_id: str,
    creation_id: str,
    creation_title: str,
    version_id: str,
    streak: int,
) -> None:
    label = _persona_label(conn, persona_id)
    _insert(
        conn,
        key=f"studio-rework:{creation_id}:{version_id}",
        category="recovered",
        kind="studio_rework_warning",
        title=f"{label} 的作品「{creation_title}」已连续返工 {streak} 次",
        body=f"作品「{creation_title}」已连续返工 {streak} 次，可以先保留当前版本，重新考虑方案，或稍后继续。",
        source_kind="studio",
        source_id=creation_id,
        persona_id=persona_id,
    )

def resolve_studio_quota_exhausted(conn, persona_id: str) -> None:
    today = utcnow_iso()[:10]
    conn.execute(
        "DELETE FROM starcore_notifications WHERE dedupe_key=?",
        (f"studio-quota:{persona_id}:{today}",),
    )
