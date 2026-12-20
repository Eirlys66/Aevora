"""Global memory prose overrides: current + previous only, atomic compare-and-save.

Reads never initialize, repair or lock out editors. A scope captures a prompt for
one assembly/budget/request sequence; subsequent scopes read SQLite again.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
import hashlib
import json
import secrets
import sqlite3

from ..clock import utcnow_iso
from ..db import connect, tx
from ..errors import Conflict, InvalidRequest, NotFound, ServiceUnavailable
from .memory_prompt_defaults import SPECS

RETIRED_KEYS = frozenset({'material_judge', 'topic_create', 'topic_coverage', 'topic_update', 'distill'})
MAX_BODY_CHARS = 16000
_active: ContextVar[dict] = ContextVar('memory_prompt_snapshot', default={})


def spec(key):
    if key not in SPECS or key in RETIRED_KEYS:
        raise NotFound('没有这个记忆提示词')
    return SPECS[key]


@dataclass(frozen=True)
class Snapshot:
    key: str
    body: str
    revision: str

    def render(self, **variables):
        text = self.body + spec(self.key)['fixed']
        # Only named literal replacement. Braces/JSON in user prose are ordinary text.
        for name, value in variables.items():
            text = text.replace('{{' + name + '}}', str(value))
        return text


def builtin(key):
    body = spec(key)['body']
    return Snapshot(key, body, 'builtin-' + hashlib.sha256((key + body).encode()).hexdigest())


def _reading(settings):
    conn = sqlite3.connect(settings.db_path.resolve().as_uri() + '?mode=ro', uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA query_only=ON')
    return conn


def load(settings, key):
    spec(key)
    conn = _reading(settings)
    try:
        row = conn.execute('SELECT current_body,current_revision FROM daily_memory_prompts WHERE key=?', (key,)).fetchone()
        return builtin(key) if row is None else Snapshot(key, row['current_body'], row['current_revision'])
    finally:
        conn.close()


def current(key, **variables):
    return _active.get().get(key, builtin(key)).render(**variables)


@contextmanager
def scope(settings, key):
    snapshot = load(settings, key)
    token = _active.set({**_active.get(), key: snapshot})
    try:
        yield snapshot
    finally:
        _active.reset(token)


def scoped(key):
    """For a single-stage synchronous service with settings as its first argument."""
    def decorate(function):
        @wraps(function)
        def wrapped(settings, *args, **kwargs):
            with scope(settings, key):
                return function(settings, *args, **kwargs)
        return wrapped
    return decorate


def _budget_warning(key, body):
    """有硬预算的文案（目前只有目录说明）：过长时说明会跳过自动目录。"""
    if key != 'private_letter_context':
        return None
    try:
        from .daily_private_letters import prompt_budget_warning
        return prompt_budget_warning(body)
    except Exception:  # noqa: BLE001 —— 提示失败不该影响保存结果
        return None


def _view(key, row):
    definition = spec(key)
    snapshot = builtin(key) if row is None else Snapshot(key, row['current_body'], row['current_revision'])
    return {
        'key': key, **{name: definition[name] for name in ('label', 'role', 'group', 'description')},
        'body': snapshot.body, 'revision': snapshot.revision,
        'saved_at': None if row is None else row['current_saved_at'],
        'previous': None if row is None or row['previous_body'] is None else {
            'body': row['previous_body'], 'revision': row['previous_revision'], 'saved_at': row['previous_saved_at']},
        'fixed': definition['fixed'], 'max_body_chars': MAX_BODY_CHARS,
        # 保存不会失败，但过长的说明不会真的进目录；这里把限制说清楚。
        'warning': _budget_warning(key, snapshot.body),
        'availability': ('聊天时按条件复核，也可从温室发起。' if key == 'core_residency' else
                         '按现有调用路径和开关使用；保存不会启用关闭的功能。'),
    }


def list_prompts(settings):
    conn = _reading(settings)
    try:
        rows = {row['key']: row for row in conn.execute('SELECT * FROM daily_memory_prompts')}
        return {'items': [_view(key, rows.get(key)) for key in SPECS if key not in RETIRED_KEYS]}
    finally:
        conn.close()


def change(settings, key, *, expected_revision, request_id, body=None, rollback=False):
    spec(key)
    if not rollback and (not isinstance(body, str) or not body.strip() or len(body) > MAX_BODY_CHARS):
        raise InvalidRequest(f'整理要求不能为空，且不能超过{MAX_BODY_CHARS}字')
    digest = hashlib.sha256(json.dumps([key, expected_revision, body, rollback], ensure_ascii=False).encode()).hexdigest()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            row = conn.execute('SELECT * FROM daily_memory_prompts WHERE key=?', (key,)).fetchone()
            if row is not None and row['last_request_id'] == request_id:
                if row['last_request_digest'] != digest:
                    raise Conflict('同一保存请求不能用于不同修改')
                return _view(key, row)
            old = builtin(key) if row is None else Snapshot(key, row['current_body'], row['current_revision'])
            if old.revision != expected_revision:
                raise Conflict('提示词已被其他页面修改，请重新读取后核对；当前草稿仍保留')
            if rollback:
                if row is None or row['previous_body'] is None:
                    raise Conflict('没有可回退的上一版')
                new_body = row['previous_body']
                previous = (None, None, None)
            else:
                if body == old.body:
                    return _view(key, row)
                new_body = body
                previous = (old.body, old.revision, row['current_saved_at'] if row else 'builtin')
            stamp = utcnow_iso()
            conn.execute(
                'INSERT INTO daily_memory_prompts (key,current_body,current_revision,current_saved_at,'
                'previous_body,previous_revision,previous_saved_at,last_request_id,last_request_digest) '
                'VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET '
                'current_body=excluded.current_body,current_revision=excluded.current_revision,'
                'current_saved_at=excluded.current_saved_at,previous_body=excluded.previous_body,'
                'previous_revision=excluded.previous_revision,previous_saved_at=excluded.previous_saved_at,'
                'last_request_id=excluded.last_request_id,last_request_digest=excluded.last_request_digest',
                (key, new_body, secrets.token_hex(16), stamp, *previous, request_id, digest),
            )
            return _view(key, conn.execute('SELECT * FROM daily_memory_prompts WHERE key=?', (key,)).fetchone())
    finally:
        conn.close()


def check_capacity(profile, messages, *, reserve_tokens=1024):
    """Use the actual assembled request. No provider lookup and no change to candidates.

    Legacy internal callers without capacity metadata keep their existing contract.
    Normal model profiles provide max_input_tokens; oversize rerank still follows
    the existing fallback instead of interrupting the conversation.
    """
    limit = int(profile.get('max_input_tokens') or 0)
    if limit <= 0:
        return
    from . import token_count
    actual = token_count.with_margin(token_count.count_payload_tokens(messages))
    if actual + reserve_tokens > limit:
        raise ServiceUnavailable('提示词与本次材料超过模型输入容量；请缩短整理要求或调整模型容量')
