"""Real SQLite overview: preserve approval semantics and avoid overwritten reads."""
import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from app.services import daily_approval_resume, daily_tool_approvals as approvals, daily_tool_segments as segments
from test_daily_tool_batch3 import turn_ctx, _insert_segment, NOW


@pytest.mark.parametrize('case',['empty','history','pending','rejected','expired','approved','multiple_turns'])
def test_status_preserves_approvals_without_overwritten_query(turn_ctx,monkeypatch,case):
    conn,persona=turn_ctx
    class FixedDate(datetime):
        @classmethod
        def now(cls,tz=None):return NOW.astimezone(tz or timezone.utc)
    monkeypatch.setattr(daily_approval_resume,'datetime',FixedDate)
    sequence=iter(['approval_one','approval_two'])
    monkeypatch.setattr(approvals,'new_id',lambda _:next(sequence))
    if case!='empty':
        _insert_segment(conn,segment_id='segment',segment_no=1,status='completed' if case=='history' else 'paused',
                        created_at='2026-11-08T12:00:00Z',pause_reason='approval' if case!='history' else None)
    if case not in ('empty','history'):
        args={'command':'synthetic command; never executed','cwd':'.'}
        scope={'package_id':'pkg_builtin_exec','tool':'run_shell',
               'args_sha256':hashlib.sha256(json.dumps(args,sort_keys=True,separators=(',',':')).encode()).hexdigest()}
        conn.execute("UPDATE daily_turns SET status='completed' WHERE id='turn_seg'")
        row=approvals.request(conn,persona_id=persona,tool_id=None,scope=scope,conversation_id='conv_seg',turn_id='turn_seg',
                              uses_allowed=1,now=NOW-timedelta(hours=2) if case=='expired' else NOW,
                              display={'tool_name':'run_shell','package_id':'pkg_builtin_exec','arguments':args,
                                       'call_id':'call_seg','attempt_id':'att_seg'})
        if case in ('rejected','approved'):
            approvals.decide(conn,row['id'],approved=case=='approved',now=NOW)
        if case=='multiple_turns':
            conn.execute("UPDATE daily_turns SET status='completed' WHERE id='turn_seg'")
            conn.execute("INSERT INTO daily_turns(id,conversation_id,idempotency_key,request_digest,status,user_message_id,created_at,updated_at) VALUES('other','conv_seg','other','other','pending','other-source',?,?)",('2026-11-08T12:01:00Z',)*2)
            conn.execute("INSERT INTO daily_source_messages(id,conversation_id,turn_id,content,created_at) VALUES('other-source','conv_seg','other','synthetic','2026-11-08T12:01:00Z')")
            approvals.request(conn,persona_id=persona,tool_id=None,scope={'other':True},conversation_id='conv_seg',turn_id='other',now=NOW,
                              display=None)
    conn.commit()
    statements=[]
    conn.set_trace_callback(statements.append)
    result=segments.conversation_status(conn,'conv_seg')
    conn.set_trace_callback(None)
    assert result['has_segment'] is (case!='empty')
    # UI-A01 修复：已被新回合取代的旧请求不再计入待办（旧语义误标为 1）。
    assert result['pending_count']==int(case=='pending')
    if case not in ('empty','history'):
        card=next(a for a in result['approvals'] if a['id']=='approval_one')
        assert card['status']==('pending' if case=='multiple_turns' else case)
        assert card['can_resume'] is (case=='approved')
        assert card['actionable'] is (case=='pending')
        if case=='multiple_turns':
            assert card['eligibility']=='history' and card['can_approve'] is False
            assert '新消息' in card['ineligible_reason']
    if case!='empty':
        assert result['pending_approvals']==[a for a in result['approvals'] if a['status']=='pending' and a['actionable']]
    if case=='multiple_turns':assert len(result['approvals'])==2
    selects=[s for s in statements if s.lstrip().upper().startswith('SELECT')]
    redundant=[s for s in selects if "FROM daily_tool_approvals WHERE turn_id=" in s]
    evidence=os.environ.get('AEVORA_SQL_EVIDENCE')
    if evidence:
        target=Path(evidence)
        assert target.resolve().is_relative_to(Path('/opt/Aevora-test/audit'))
        target.mkdir(parents=True,exist_ok=True)
        (target/(case+'.json')).write_text(json.dumps({'result':result,'selects':len(selects),'redundant':len(redundant)},ensure_ascii=False,indent=2)+'\n')
    assert redundant==[]
