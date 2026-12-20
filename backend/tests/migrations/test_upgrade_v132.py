"""Focused v131 -> v132 tests on published historical DDL; no runtime DBs."""
from contextlib import closing
import importlib.util
from pathlib import Path
import sqlite3

import pytest

from historical_schema_fixtures import create_v130

ROOT = Path(__file__).resolve().parents[3]


def _upgrade(version):
    spec = importlib.util.spec_from_file_location(f'test_upgrade_{version}', ROOT / f'scripts/upgrade_v{version}.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.upgrade


def _insert(conn, table, **values):
    columns = ','.join(values)
    conn.execute(f'INSERT INTO {table} ({columns}) VALUES ({",".join("?" for _ in values)})', tuple(values.values()))


@pytest.fixture
def old(tmp_path):
    path = create_v130(tmp_path / 'v131.db')
    _upgrade(131)(path)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('PRAGMA defer_foreign_keys=ON')
        now = '2026-11-27T00:00:00Z'
        common = {'created_at': now, 'updated_at': now}
        _insert(conn, 'meta', key='test_preserve', value='original metadata', updated_at=now)
        _insert(conn, 'projects', id='project', name='migration', work_root=str(tmp_path), **common)
        _insert(conn, 'tasks', id='task', project_id='project', title='迁移保留任务', **common)
        _insert(conn, 'proposals', id='proposal', task_id='task', version=1, goal='keep', project_root=str(tmp_path), digest='digest', created_at=now)
        _insert(conn, 'authorizations', id='auth', task_id='task', proposal_id='proposal', proposal_version=1, proposal_digest='digest', kind='proposal_confirm', project_root=str(tmp_path), source='test', confirmed_by='owner', confirmed_at=now)
        _insert(conn, 'jobs', id='job', task_id='task', authorization_id='auth', proposal_id='proposal', idempotency_key='job-key', **common)
        _insert(conn, 'daily_conversations', id='conversation', persona_id='history-persona', title='历史对话', **common)
        _insert(conn, 'daily_turns', id='turn', conversation_id='conversation', idempotency_key='turn-key', request_digest='request', status='completed', seq=1, user_message_id='source', **common)
        _insert(conn, 'daily_source_messages', id='source', conversation_id='conversation', turn_id='turn', content='不可丢失的历史原话', created_at=now)
        _insert(conn, 'daily_turn_attempts', id='attempt', turn_id='turn', attempt_no=1, status='completed', created_at=now)
        _insert(conn, 'daily_distillations', id='batch', conversation_id='conversation', persona_id='history-persona', status='succeeded', retain_count=0, first_turn_seq=1, last_turn_seq=1, message_count=1, char_count=10, digest='batch-digest', scope_json='{}', **common)
        _insert(conn, 'daily_memories', id='memory', persona_id='history-persona', title='旧记忆保全', **common)
        _insert(conn, 'daily_memory_revisions', id='revision', memory_id='memory', persona_id='history-persona', revision_no=1, title='旧版本', relative_path='synthetic/memory.md', sha256='a'*64, body_chars=10, source_digest='source', request_digest='request', idempotency_key='revision-key', created_at=now)
        _insert(conn, 'daily_material_pool', id='material', persona_id='history-persona', memory_id='memory', revision_id='revision', body_sha256='a'*64, state='judged', registered_at=now, updated_at=now)
        _insert(conn, 'daily_topics', id='topic', persona_id='history-persona', name='历史主题', normalized_name='历史主题', round_started_at=now, round_expires_at=now, **common)
        _insert(conn, 'daily_topic_synthesis_runs', id='synthesis', persona_id='history-persona', topic_id='topic', round_no=1, attempt_no=1, input_digest='b'*64, input_snapshot='{}', token='synthesis-token', lease_until=now, started_at=now, status='published')
        _insert(conn, 'daily_reflection_reviews', id='reflection', persona_id='history-persona', card_count=1, status='done', started_at=now)
        _insert(conn, 'daily_cognition_review_runs', id='cognition', persona_id='history-persona', month='2026-11', batch_no=1, token='cognition-token', lease_expires_at=now, batch_chars=10, status='done', started_at=now, created_at=now)
        _insert(conn, 'daily_recall_index_jobs', id='index-job', persona_id='history-persona', source_kind='batch', entity_id='memory', target_revision_id='revision', body_sha256='a'*64, parser_version='frozen-test', generation=1, status='succeeded', **common)
        conn.commit()
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
        assert 'fail_count' not in {r[1] for r in conn.execute('PRAGMA table_info(daily_nightly_runs)')}
    return path


def _data(conn):
    """All retained columns/rows, except the explicitly changed version metadata."""
    data = {}
    for (table,) in conn.execute("SELECT name FROM sqlite_schema WHERE type='table' ORDER BY name"):
        columns = [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")') if not (table == 'daily_nightly_runs' and r[1] == 'fail_count')]
        projection = ','.join('"'+name+'"' for name in columns)
        rows = conn.execute(f'SELECT {projection} FROM "{table}"').fetchall()
        if table == 'meta':
            rows = [row for row in rows if row[columns.index('key')] != 'schema_version']
        data[table] = (columns, sorted(rows, key=repr))
    return data


def test_defaults_constraints_preservation_and_repeat(old):
    with closing(sqlite3.connect(old)) as conn:
        before = _data(conn)
        schema_before = conn.execute("SELECT type,name,sql FROM sqlite_schema WHERE name!='daily_nightly_runs' ORDER BY type,name").fetchall()
    upgrade = _upgrade(132)
    upgrade(old)
    with closing(sqlite3.connect(old)) as conn:
        assert _data(conn) == before
        assert conn.execute("SELECT type,name,sql FROM sqlite_schema WHERE name!='daily_nightly_runs' ORDER BY type,name").fetchall() == schema_before
        column = next(r for r in conn.execute('PRAGMA table_info(daily_nightly_runs)') if r[1] == 'fail_count')
        assert column[2:5] == ('INTEGER', 1, '0')
        assert conn.execute("SELECT fail_count FROM daily_nightly_runs WHERE id='history-nightly'").fetchone() == (0,)
        assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone() == ('132',)
        conn.execute("INSERT INTO daily_nightly_runs(id,persona_id,run_date,status,created_at,updated_at) VALUES('new-run','history-persona','2026-11-28','completed','now','now')")
        assert conn.execute("SELECT fail_count FROM daily_nightly_runs WHERE id='new-run'").fetchone() == (0,)
        for bad in (-1, None):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("UPDATE daily_nightly_runs SET fail_count=? WHERE id='new-run'", (bad,))
        conn.execute("UPDATE daily_nightly_runs SET fail_count=3 WHERE id='new-run'")
        conn.commit()
        repeated_data = _data(conn)
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        assert conn.execute('PRAGMA integrity_check').fetchone() == ('ok',)
    upgrade(old)
    with closing(sqlite3.connect(old)) as conn:
        assert _data(conn) == repeated_data
        assert conn.execute("SELECT fail_count FROM daily_nightly_runs WHERE id='new-run'").fetchone() == (3,)


# Every guard is exercised using a state actually allowed by the published v131 DDL.
@pytest.mark.parametrize('table,column,ident,status', [
    ('jobs', 'status', 'job', 'leased'),
    ('jobs', 'status', 'job', 'running'),
    ('daily_turns', 'status', 'turn', 'pending'),
    ('daily_turn_attempts', 'status', 'attempt', 'running'),
    ('daily_distillations', 'status', 'batch', 'running'),
    ('daily_material_pool', 'state', 'material', 'judging'),
    ('daily_topic_synthesis_runs', 'status', 'synthesis', 'running'),
    ('daily_topic_synthesis_runs', 'status', 'synthesis', 'synthesizing'),
    ('daily_reflection_reviews', 'status', 'reflection', 'running'),
    ('daily_cognition_review_runs', 'status', 'cognition', 'running'),
    ('daily_nightly_runs', 'status', 'history-nightly', 'planning'),
    ('daily_nightly_runs', 'status', 'history-nightly', 'executing'),
    ('daily_recall_index_jobs', 'status', 'index-job', 'running'),
])
def test_active_processing_refused_without_changes(old, table, column, ident, status):
    with closing(sqlite3.connect(old)) as conn:
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute(f'UPDATE {table} SET {column}=? WHERE id=?', (status, ident))
        conn.commit()
        before = list(conn.iterdump())
        with pytest.raises(RuntimeError, match='活动处理.*'+table):
            _upgrade(132)(old)
        assert list(conn.iterdump()) == before


def test_failure_after_ddl_rolls_back_and_can_retry(old):
    with closing(sqlite3.connect(old)) as conn:
        conn.execute("CREATE TRIGGER fail_migration BEFORE UPDATE OF value ON meta WHEN NEW.key='schema_version' AND NEW.value='132' BEGIN SELECT RAISE(ABORT,'synthetic final write failure'); END")
        conn.commit()
        before = list(conn.iterdump())
        with pytest.raises(sqlite3.IntegrityError, match='synthetic final write failure'):
            _upgrade(132)(old)
        assert list(conn.iterdump()) == before
        assert 'fail_count' not in {r[1] for r in conn.execute('PRAGMA table_info(daily_nightly_runs)')}
        conn.execute('DROP TRIGGER fail_migration')
        conn.commit()
    _upgrade(132)(old)
    with closing(sqlite3.connect(old)) as conn:
        assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone() == ('132',)
