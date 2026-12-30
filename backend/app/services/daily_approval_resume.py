"""Display exact approval arguments and resume one frozen shell call, never a new user turn."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

from . import daily_persona_activity as activity_gate
from ..db import connect, tx
from ..errors import Conflict, NotFound
from . import daily_tool_approvals as approvals


def frozen_display(row):
    try:
        display = json.loads(row.get('display_json') or 'null')
        scope = json.loads(row.get('scope_json') or '{}')
        if not isinstance(display, dict) or not isinstance(scope, dict):
            return None
        args = display['arguments']
        digest = hashlib.sha256(json.dumps(args, ensure_ascii=False, sort_keys=True,
                                          separators=(',', ':')).encode()).hexdigest()
        if (not isinstance(args, dict) or digest != scope.get('args_sha256')
                or display['tool_name'] != scope.get('tool')
                or display['package_id'] != scope.get('package_id')):
            return None
        return display
    except (ValueError, TypeError, KeyError):
        return None


def frozen_reasoning(conn, turn_id, display):
    """冻结批次的思考内容（审批重放必须原样回传，2026-12-10 400 根因）。

    DeepSeek thinking 模式契约：重放的 assistant(tool_calls) 消息必须带
    ``reasoning_content``，缺键直接 HTTP 400。原批次存了字符串就原样返回
    （含空串——按契约空串可过）；原批次本来就没有（非思考模型）返回
    None，重放不带键、维持旧行为。定位用 display_json 里的 call_id，
    精确到原始那条 tool_call。"""
    try:
        call_id = display.get('call_id')
        attempt_id = display.get('attempt_id')
        if not call_id or not attempt_id:
            return None
        for row in conn.execute(
                "SELECT payload_json FROM daily_turn_context_items "
                "WHERE turn_id=? AND attempt_id=? AND kind='tool_call_batch' ORDER BY ordinal",
                (turn_id, attempt_id)).fetchall():
            payload = json.loads(row['payload_json'])
            reasoning = payload.get('reasoning_content')
            if not isinstance(reasoning, str):
                continue
            for call in payload.get('tool_calls') or []:
                if isinstance(call, dict) and call.get('id') == call_id:
                    return reasoning
    except (ValueError, TypeError, KeyError):
        return None
    return None


def is_shell(row):
    try:
        scope = json.loads(row.get('scope_json') or '{}')
        return isinstance(scope, dict) and scope.get('package_id') == 'pkg_builtin_exec' and scope.get('tool') == 'run_shell'
    except (ValueError, TypeError):
        return False


def view(row, *, now=None, judged=None):
    """单条展示。judged 传入 eligibility_bulk 的判定结果时，actionable/
    can_resume 以真实资格为准（UI-A01/A02）；未传入（POST 回执等刚裁决
    完的行不可能可操作）沿用旧语义。"""
    row = dict(row)
    now = now or datetime.now(timezone.utc)
    result = approvals.describe(row)
    expiry = approvals._parse(row['expires_at'])
    unconsumed_approved = (
        row['status'] == 'approved'
        and not row.get('resumed_attempt_id')
        and int(row.get('uses_used') or 0) == 0
    )
    if (row['status'] == 'pending' or unconsumed_approved) and expiry is not None and expiry <= now:
        result['status'] = 'expired'
    display = frozen_display(row)
    result.update(conversation_id=row['conversation_id'], turn_id=row['turn_id'],
                  display=display, resumed_attempt_id=row.get('resumed_attempt_id'),
                  resume_status=row.get('resume_status'),
                  actionable=result['status'] == 'pending' and display is not None,
                  can_resume=result['status'] == 'approved' and display is not None
                  and is_shell(row) and not row.get('resumed_attempt_id'))
    if judged is not None:
        category = judged['category']
        result['actionable'] = category == 'approvable'
        result['can_resume'] = category == 'resumable'
        result['can_approve'] = result['actionable']
        result['can_reject'] = result['actionable']
        result['eligibility'] = category
        result['ineligible_reason'] = (judged['reason']
            if result['status'] != 'expired' and (
                row['status'] == 'pending' or (unconsumed_approved and is_shell(row)))
            else None)
    return result


def _judge(row, *, now, conversations, latest_turns, turns, latest_attempts):
    """单行判定，条件与顺序对齐 validate()；不写任何记录。"""
    status = row['status']
    unconsumed_approved = (status == 'approved' and not row.get('resumed_attempt_id')
                           and int(row.get('uses_used') or 0) == 0)
    expiry = approvals._parse(row['expires_at'])
    display = frozen_display(row)
    conversation = conversations.get(row['conversation_id'])
    conv_ok = bool(conversation and not conversation['archived_at']
                   and conversation['persona_id'] == row['persona_id'])
    turn = turns.get(row['turn_id'])
    turn_ok = bool(turn and turn['status'] == 'completed'
                   and turn['conversation_id'] == row['conversation_id'])
    latest_ok = bool(turn_ok and latest_turns.get(row['conversation_id']) == row['turn_id'])
    attempt_ok = bool(latest_ok and row['turn_id'] in latest_attempts
                      and latest_attempts[row['turn_id']] == (display or {}).get('attempt_id'))
    if expiry is not None and expiry <= now:
        reason = '已过期'
    elif display is None:
        reason = '原始参数不可核验，不提供批准入口'
    elif not conv_ok:
        reason = '确认的会话或人格已失效'
    elif not turn_ok:
        reason = '所属回合已结束或不存在'
    elif not latest_ok:
        reason = '会话已有新消息，旧请求已被取代'
    elif not attempt_ok:
        reason = '该回合已重试，旧尝试的请求已失效'
    elif status == 'pending':
        return {'category': 'approvable', 'reason': None}
    elif unconsumed_approved and is_shell(row):
        return {'category': 'resumable', 'reason': None}
    elif unconsumed_approved:
        return {'category': 'history', 'reason': '已批准（登记授权），不会自动执行'}
    elif status == 'rejected':
        reason = '已拒绝，本次不执行'
    else:
        reason = '已处理'
    return {'category': 'history', 'reason': reason}


def eligibility_bulk(conn, rows, *, now=None):
    """只读资格判断：与 validate() 同一套条件，批量预取、逐行判定。

    列表（tool-status）与星核（collect_attention）共用本判定，避免
    "列表说能批、点了却 409"（UI-A01）与"过期仍计待办"（UI-A02）。
    返回 {approval_id: {'category': 'approvable'|'resumable'|'history',
    'reason': str|None}}；approvable=可批准/可拒绝，resumable=已批准
    且仍可安全续跑（仅内置 shell），history=仅历史（reason 说明失效原因）。
    """
    now = now or datetime.now(timezone.utc)
    rows = [dict(r) for r in rows]
    conv_ids = {r['conversation_id'] for r in rows if r['conversation_id']}
    turn_ids = {r['turn_id'] for r in rows if r['turn_id']}
    conversations, latest_turns = {}, {}
    if conv_ids:
        marks = ','.join('?' for _ in conv_ids)
        for c in conn.execute(f'SELECT * FROM daily_conversations WHERE id IN ({marks})',
                              list(conv_ids)):
            conversations[c['id']] = dict(c)
        for t in conn.execute(
                f'SELECT conversation_id, id, MAX(seq) AS seq FROM daily_turns '
                f'WHERE conversation_id IN ({marks}) GROUP BY conversation_id', list(conv_ids)):
            latest_turns[t['conversation_id']] = t['id']
    turns, latest_attempts = {}, {}
    if turn_ids:
        marks = ','.join('?' for _ in turn_ids)
        for t in conn.execute(f'SELECT * FROM daily_turns WHERE id IN ({marks})', list(turn_ids)):
            turns[t['id']] = dict(t)
        for a in conn.execute(
                f'SELECT turn_id, id, MAX(attempt_no) AS attempt_no FROM daily_turn_attempts '
                f'WHERE turn_id IN ({marks}) GROUP BY turn_id', list(turn_ids)):
            latest_attempts[a['turn_id']] = a['id']
    return {row['id']: _judge(row, now=now, conversations=conversations,
                              latest_turns=latest_turns, turns=turns,
                              latest_attempts=latest_attempts) for row in rows}


def judged_approvals(conn, cursor):
    """按查询顺序分批判断，避免无效历史占用可操作名额。"""
    now = datetime.now(timezone.utc)
    while rows := cursor.fetchmany(100):
        judged = eligibility_bulk(conn, rows, now=now)
        for row in rows:
            yield row, judged[row['id']]


def conversation_approvals(conn, conversation_id):
    rows = conn.execute(
        'SELECT p.*,a.status AS resume_status FROM daily_tool_approvals p '
        'LEFT JOIN daily_turn_attempts a ON a.id=p.resumed_attempt_id WHERE p.conversation_id=? '
        "AND (p.status='pending' OR (p.status='approved' AND p.resumed_attempt_id IS NULL AND p.uses_used=0) "
        'OR p.id IN (SELECT id FROM daily_tool_approvals WHERE conversation_id=? '
        'ORDER BY requested_at DESC,id DESC LIMIT 100)) '
        'ORDER BY p.requested_at DESC,p.id DESC', (conversation_id, conversation_id))
    active, history = [], []
    for row, judgment in judged_approvals(conn, rows):
        if judgment['category'] != 'history':
            active.append(view(dict(row), judged=judgment))
        elif len(history) < 100:
            history.append(view(dict(row), judged=judgment))
    items = active + history[:max(0, 100 - len(active))]
    return {'approvals': items, 'pending_count': sum(i['actionable'] for i in items),
            'server_time': datetime.now(timezone.utc).isoformat()}


def validate(conn, turn, approval_id, *, pending=False):
    row = conn.execute('SELECT * FROM daily_tool_approvals WHERE id=?', (approval_id,)).fetchone()
    if row is None:
        raise NotFound('确认请求不存在')
    row = dict(row)
    display = frozen_display(row)
    expected = {'pending', 'approved'} if pending else {'approved'}
    if row['status'] not in expected or view(row)['status'] == 'expired':
        raise Conflict('确认已失效，请重新发起命令')
    if not display or not is_shell(row) or row['turn_id'] != turn['id']:
        raise Conflict('无法核实原始命令与所属回合，请重新发起')
    if row['resumed_attempt_id']:
        raise Conflict('该确认已经启动过执行，不会重复执行')
    conversation = conn.execute('SELECT * FROM daily_conversations WHERE id=?',
                                (turn['conversation_id'],)).fetchone()
    if (not conversation or conversation['archived_at'] or conversation['persona_id'] != row['persona_id']
            or row['conversation_id'] != turn['conversation_id']):
        raise Conflict('确认的会话或人格已失效')
    latest = conn.execute('SELECT id FROM daily_turns WHERE conversation_id=? ORDER BY seq DESC LIMIT 1',
                          (turn['conversation_id'],)).fetchone()
    attempt = conn.execute('SELECT id FROM daily_turn_attempts WHERE turn_id=? ORDER BY attempt_no DESC LIMIT 1',
                           (turn['id'],)).fetchone()
    if (turn['status'] != 'completed' or not latest or latest['id'] != turn['id']
            or not attempt or attempt['id'] != display.get('attempt_id')):
        raise Conflict('该回合已继续或会话已有新消息，不能执行旧命令')
    return display


def decide(settings, approval_id, approved):
    conn = connect(settings.db_path)
    try:
        # Commit expiry separately: raising Conflict in the decision transaction
        # must not roll the expired status back to pending.
        with tx(conn):
            approvals.expire_stale(conn)
        with tx(conn):
            row = conn.execute('SELECT * FROM daily_tool_approvals WHERE id=?', (approval_id,)).fetchone()
            if row is None:
                raise NotFound('确认请求不存在')
            row = dict(row)
            if approved and row['status'] == 'pending' and not is_shell(row):
                judgment = eligibility_bulk(conn, [row])[approval_id]
                if judgment['category'] != 'approvable':
                    raise Conflict(judgment['reason'])
            if approved and is_shell(row) and not row['resumed_attempt_id']:
                turn = conn.execute('SELECT * FROM daily_turns WHERE id=?', (row['turn_id'],)).fetchone()
                if turn is None:
                    raise Conflict('原回合不存在')
                validate(conn, turn, approval_id, pending=True)
            if row['status'] == 'approved' and approved and is_shell(row):
                return row  # Lost POST response / retry is idempotent.
            return approvals.decide(conn, approval_id, approved=approved)
    finally:
        conn.close()


def resume_input(settings, row):
    conn = connect(settings.db_path)
    try:
        if row.get('resumed_attempt_id'):
            return None
        turn = conn.execute('SELECT * FROM daily_turns WHERE id=?', (row['turn_id'],)).fetchone()
        validate(conn, turn, row['id'])
        source = conn.execute('SELECT content FROM daily_visible_inputs WHERE id=?', (turn['user_message_id'],)).fetchone()
        if source is None:
            raise Conflict('无法找到原始用户消息，不能恢复执行')
        assets = [r[0] for r in conn.execute('SELECT asset_id FROM daily_message_assets '
                  'WHERE source_message_id=? ORDER BY ordinal', (turn['user_message_id'],))]
        ref = conn.execute("SELECT target_id AS id,role,fingerprint FROM daily_message_quotes WHERE turn_id=?",
                           (turn["id"],)).fetchone()
        return dict(quote=dict(ref) if ref else None, conversation_id=turn['conversation_id'], content=source['content'],
                    key=turn['idempotency_key'], asset_ids=assets,
                    topic_ids=json.loads(turn['topic_ids'] or '[]'))
    finally:
        conn.close()


@activity_gate.guarded("approval", "approval_id")
async def decide_and_resume(settings, approval_id, approved):
    import asyncio
    from . import daily_chat_stream
    row = await asyncio.to_thread(decide, settings, approval_id, approved)
    result = view(row)
    if approved and is_shell(row):
        data = await asyncio.to_thread(resume_input, settings, row)
        if data is not None:
            owner = daily_chat_stream.manager(settings)
            with owner.lock:
                previous = owner.tasks.get((data['conversation_id'], data['key']))
            if previous and previous.get('resume_approval_id') != approval_id:
                await asyncio.shield(asyncio.wrap_future(previous['result']))
            result['stream'] = await daily_chat_stream.submit(
                settings, streaming=True, wait=False, skip_distillation_check=True,
                resume_approval_id=approval_id, **data)
        else:
            result['stream'] = await asyncio.to_thread(
                daily_chat_stream.lookup, settings, row['conversation_id'], turn_id=row['turn_id'])
    return result


def save_continued_answer(conn, message_id, attempt_id, content, model, model_role="assistant_primary"):
    """One canonical assistant message; freeze the old pause in its historical timeline."""
    old = conn.execute('SELECT content FROM daily_messages WHERE id=?', (message_id,)).fetchone()
    if old is None:
        raise Conflict('原暂停回复不存在，不能覆盖其他消息')
    for item in conn.execute("SELECT id,answer_start,answer_end FROM daily_chat_display_segments "
                             "WHERE message_id=? AND attempt_id<>? AND kind='answer'", (message_id, attempt_id)).fetchall():
        body = old['content'][item['answer_start']:item['answer_end']]
        conn.execute('UPDATE daily_chat_display_segments SET body=?,message_id=NULL,answer_start=0,answer_end=NULL WHERE id=?',
                     (body, item['id']))
    conn.execute('UPDATE daily_messages SET content=?,model_role=?,model_name=? WHERE id=?', (content, model_role, model, message_id))
