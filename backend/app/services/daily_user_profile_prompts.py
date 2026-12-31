"""Freeze both editable prompts from one SQLite snapshot; format-only adaptation."""
import json
from datetime import datetime
from zoneinfo import ZoneInfo

from . import memory_prompts
from .daily_user_profile_updates import _profile_refs
from .daily_user_profile_policy import lifecycle, live_state, maintain
from .daily_user_profile_store import seconds


def freeze(conn, document, row, settings, *, digest=False):
    keys = ('user_profile_rules', 'user_profile_digest' if digest else 'user_profile_message')
    snapshots = []
    for key in keys:
        saved = conn.execute('SELECT current_body,current_revision FROM daily_memory_prompts WHERE key=?', (key,)).fetchone()
        snapshots.append(memory_prompts.Snapshot(key, saved['current_body'], saved['current_revision'])
                         if saved else memory_prompts.builtin(key))
    user_name = str(settings.owner_display_name or '').strip()
    if not user_name or user_name == '所有者':
        user_name = '你'
    now_dt = datetime.now(ZoneInfo(settings.owner_timezone))
    now = now_dt.isoformat(timespec='minutes')
    now_ts = now_dt.timestamp()
    maintain(document, now=now_ts)
    rules, task = [item.render(user_name=user_name[:20], now=now) for item in snapshots]
    return {'revision': row['revision'], 'epoch': row['epoch'], 'document': document,
            'live_state': live_state(document, now=now_ts),
            'refs': _profile_refs(document), 'user_name': user_name[:20],
            'prompt_versions': {item.key: item.revision for item in snapshots},
            'prompt': rules + task + '\n现有清单：' + json.dumps(material(document, now=now_ts), ensure_ascii=False)}


def material(document, now=None):
    # Keep exact P labels aligned with _profile_refs(document), but hide deleted tombstones
    # and ended/expired entries so models do not reuse finished refs or let expired facts
    # pollute maintenance (backend _check_deleted_evidence still enforces barriers).
    def _visible(entry):
        if entry.get('deleted'):
            return False
        status = entry.get('status', 'active') if now is None else lifecycle(entry, now)
        return status not in ('done', 'cancelled', 'retired')
    return [{'ref': f'P{n}', **{k: e.get(k) for k in (
        'subcategory','topic','content','next_step','kind','status',
        'available_at','due_at','expires_at')}, 'last_confirmed':
        datetime.fromtimestamp(seconds(e['source_ts']), ZoneInfo('UTC')).isoformat(timespec='minutes')
        if e.get('source_ts') else None}
        for n, e in enumerate(document['entries'].values(), 1)
        if _visible(e)]


def message_material(conn, current):
    """按触发时刻截断，双方合计 12 条。秒级时间相同用回合顺序和角色定序。"""
    from .daily_user_profile_store import source

    rows = conn.execute("""
        WITH eligible AS (
            SELECT m.id, m.turn_id, m.content, m.created_at, t.rowid AS seq
            FROM daily_visible_inputs m
            JOIN daily_turns t ON t.id=m.turn_id AND t.conversation_id=m.conversation_id
            WHERE m.conversation_id=:cid AND t.turn_kind='user' AND m.origin='chat_input'
              AND trim(m.content)<>'' AND m.created_at<=:cutoff
              AND t.rowid<=:source_order
        )
        SELECT id, content, created_at, seq, 0 AS assistant FROM eligible
        UNION ALL
        SELECT d.id, d.content, d.created_at, e.seq, 1 AS assistant
        FROM daily_visible_replies d JOIN eligible e ON e.turn_id=d.turn_id
        WHERE d.conversation_id=:cid AND e.id<>:current_id AND d.created_at<=:cutoff
        ORDER BY created_at DESC, seq DESC, assistant DESC LIMIT 12
    """, {"cid": current["conversation_id"], "current_id": current["id"],
          "source_order": current["source_order"],
          "cutoff": current["created_at"]}).fetchall()
    evidence, transcript = {}, []
    for r in reversed(rows):
        label = ""
        if not r["assistant"]:
            actual = source(conn, r["id"])
            if actual is None:
                continue
            label = f"U{len(evidence)+1}"
            evidence[label] = actual
        transcript.append({"speaker": "assistant" if r["assistant"] else "user",
                           "source": label, "time": r["created_at"], "text": r["content"]})
    return evidence, transcript
