"""Retired index jobs terminate before touching authority, files or providers."""
from contextlib import closing

import pytest

from app.db import connect, tx
from app.clock import utcnow_iso
from app.services import daily_recall_index as index, daily_recall_fts as fts
from cleanup_fixtures import without_legacy_tables, seed_atomic


@pytest.fixture
def case(client, settings):
    without_legacy_tables(settings)
    # B3 compatibility guard is exercised against frozen pre-conversion index
    # tables. B4 separately proves v133 rejects batch sources structurally.
    import sqlite3
    from pathlib import Path
    old = sqlite3.connect(':memory:')
    old.executescript((Path(__file__).parents[2]/'scripts/migrations/schema_v132.sql').read_text())
    with closing(connect(settings.db_path)) as conn, tx(conn):
        for name in ('daily_recall_index_jobs','daily_recall_passages','daily_recall_state'):
            assert conn.execute(f'SELECT COUNT(*) FROM {name}').fetchone()[0] == 0
            conn.execute(f'DROP TABLE {name}')
            for (sql,) in old.execute('SELECT sql FROM sqlite_schema WHERE tbl_name=? AND sql IS NOT NULL ORDER BY type DESC',(name,)):
                conn.execute(sql)
    old.close()
    return seed_atomic(client, settings)


def job(settings, persona, status, *, lease=None, token=None, retry=None):
    ident = 'retired_' + status
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        conn.execute("INSERT INTO daily_recall_index_jobs "
            "(id,persona_id,source_kind,entity_id,target_revision_id,body_sha256,parser_version,"
            "embedding_model,generation,status,attempts,next_retry_at,lease_token,lease_until,created_at,updated_at) "
            "VALUES (?,?,'batch','retired_memory','retired_revision',?,'p1','old_model',1,?,2,?,?,?,?,?)",
            (ident, persona, 'a'*64, status, retry, token, lease, now, now))
        return dict(conn.execute('SELECT * FROM daily_recall_index_jobs WHERE id=?', (ident,)).fetchone())


def read(settings, ident):
    with closing(connect(settings.db_path)) as conn:
        return dict(conn.execute('SELECT * FROM daily_recall_index_jobs WHERE id=?', (ident,)).fetchone())


@pytest.mark.parametrize('status,lease', [('pending',None), ('retry',None), ('running',None), ('running','2000-01-01T00:00:00Z')])
@pytest.mark.parametrize('entry', ['claim','requeue'])
def test_old_queued_work_terminates_despite_retry_delay(settings, case, monkeypatch, status, lease, entry):
    old = job(settings, case['p'], status, lease=lease, token='former-owner', retry='2099-01-01T00:00:00Z')
    def forbidden(*args, **kwargs):
        raise AssertionError('retired task reached authoritative data or provider')
    monkeypatch.setattr(index, '_authoritative_snapshot_tx', forbidden)
    monkeypatch.setattr(index, '_request_embeddings', forbidden)
    monkeypatch.setattr(index, '_embedding_model_id', lambda _: '')
    if entry == 'claim':
        assert index.claim_jobs(settings) == []
    else:
        assert index.requeue_stale_models(settings) == {'requeued': 0, 'backfilled_t3': 0}
    current = read(settings, old['id'])
    assert (current['status'], current['last_error']) == ('superseded','retired_source')
    assert current['lease_token'] is current['lease_until'] is current['next_retry_at'] is None
    assert current['finished_at'] and current['attempts'] == 2
    assert index.run_job(settings, {**old, '_token':'former-owner'}) == 'lost'
    assert index.claim_jobs(settings) == []


def test_live_old_owner_can_retire_but_others_cannot_steal(settings, case):
    old = job(settings, case['p'], 'running', lease='2099-01-01T00:00:00Z', token='live-owner')
    assert index.claim_jobs(settings) == []
    assert read(settings, old['id'])['status'] == 'running'
    assert index.run_job(settings, {**old, '_token':'wrong-owner'}) == 'lost'
    assert index.run_job(settings, {**old, '_token':'live-owner'}) == 'superseded'
    assert read(settings, old['id'])['last_error'] == 'retired_source'


@pytest.mark.parametrize('action', ['finish','defer','model_change','run'])
def test_expired_owner_cannot_finish_or_requeue(settings, case, action):
    old = job(settings, case['p'], 'running', lease='2000-01-01T00:00:00Z', token='expired-owner')
    owned = {**old, '_token':'expired-owner'}
    if action == 'finish':
        result = index._finish(settings, old['id'], 'expired-owner', 'superseded', 'late')
    elif action == 'defer':
        result = index._defer(settings, old['id'], 'expired-owner', 1, RuntimeError('late'))
    elif action == 'model_change':
        result = index._requeue_model_changed(settings, owned, 'new_model')
    else:
        result = index.run_job(settings, owned)
    assert result == 'lost'
    assert read(settings, old['id'])['status'] == 'running'
    assert index.claim_jobs(settings) == []
    assert read(settings, old['id'])['last_error'] == 'retired_source'


def test_fts_backfill_skips_old_passages_and_retirement_cleans_derived_rows(settings, case):
    with closing(connect(settings.db_path)) as conn, tx(conn):
        conn.execute("INSERT INTO daily_recall_passages "
            "(id,persona_id,source_kind,memory_id,entity_id,revision_id,paragraph_no,char_start,char_end,"
            "parser_version,generation,body_sha256,passage_sha256,content,state,created_at) "
            "VALUES ('old_passage',?,'batch','retired_memory','retired_memory','retired_revision',1,0,2,'p1',1,?,?,'旧文','active',?)",
            (case['p'],'a'*64,'a'*64,utcnow_iso()))
    assert fts.backfill_fts(settings)['passages'] == 0
    index.requeue_stale_models(settings)
    with closing(connect(settings.db_path)) as conn:
        assert conn.execute("SELECT state FROM daily_recall_passages WHERE id='old_passage'").fetchone()[0] == 'superseded'
        assert fts.count(conn) == 0


def test_late_finish_cannot_clear_a_new_owners_fts(settings, case):
    with closing(connect(settings.db_path)) as conn, tx(conn):
        ident = index.enqueue_for_atomic_memory(conn, settings, case['atomic']['id'])
    claimed = index.claim_jobs(settings)[0]
    revision = claimed['target_revision_id']
    with closing(connect(settings.db_path)) as conn, tx(conn):
        conn.execute("UPDATE daily_recall_index_jobs SET lease_token='replacement' WHERE id=?",(ident,))
        conn.execute("INSERT INTO daily_recall_fts (passage_id,persona_id,source_kind,entity_id,revision_id,paragraph_no,parser_version,generation,tokenizer_version,tokens) VALUES ('new_fts',?,'atomic_memory',?,?,1,'p1',1,?,'有效')", (case['p'],case['atomic']['id'],revision,fts.TOKENIZER_VERSION))
    assert index._finish(settings, ident, claimed['_token'], 'superseded', 'late', drop_revision=revision) == 'lost'
    with closing(connect(settings.db_path)) as conn:
        assert fts.count(conn) == 1
        assert conn.execute('SELECT lease_token FROM daily_recall_index_jobs WHERE id=?',(ident,)).fetchone()[0] == 'replacement'
