"""Activity summaries use committed source records and stable, explicit reads."""
from contextlib import closing
import json

import pytest

from app.db import connect, tx
from test_notifications import batch
from test_daily_nightly_execution import _atomic, _domain, _plan_item, _run


@pytest.fixture
def conversation(client):
    p = client.post('/api/daily/personas', json={'label': '统计人格'}).json()
    return client.post('/api/daily/conversations', json={'persona_id': p['id']}).json()


def activities(client, **params):
    response = client.get('/api/starcore/activities', params=params)
    assert response.status_code == 200, response.text
    return response.json()


def test_partial_atomic_retry_deduplicates_scope_and_preserves_receipt(client, settings, conversation):
    with closing(connect(settings.db_path)) as c, tx(c):
        batch(c, conversation, 'first', 'succeeded', 'a'*64)
        batch(c, conversation, 'second-failed', 'failed', 'b'*64)
        c.execute("UPDATE daily_distillations SET operation_id='op',remainder_messages=2,atomic_count=3 WHERE id='first'")
        c.execute("UPDATE daily_distillations SET operation_id='op',remainder_messages=0,last_turn_seq=2 WHERE id='second-failed'")
    card = activities(client)['items'][0]
    assert card['stats']['batches'] == {'total': 2, 'succeeded': 1, 'failed': 1, 'running': 0, 'staged': 0}
    assert card['stats']['atomic_count'] == 3 and card['stats']['remaining_messages'] == 1
    assert client.post('/api/starcore/activities/read', json={'ids': [card['id']]}).status_code == 200
    stamp = activities(client)['items'][0]['read_at']
    with closing(connect(settings.db_path)) as c, tx(c):
        batch(c, conversation, 'second-retry', 'succeeded', 'b'*64)
        c.execute("UPDATE daily_distillations SET operation_id='op',remainder_messages=0,last_turn_seq=2,atomic_count=0,is_empty_ok=1 WHERE id='second-retry'")
    result = activities(client)['items'][0]
    assert result['id'] == card['id'] and result['read_at'] == stamp
    assert result['stats']['batches']['total'] == 2 and result['stats']['batches']['failed'] == 0
    assert result['stats']['atomic_count'] == 3 and result['stats']['empty_batches'] == 1
    assert result['stats']['state'] == 'completed' and result['stats']['message_count'] == 2


def test_staged_and_legacy_batches_do_not_claim_published_outputs(client, settings, conversation):
    with closing(connect(settings.db_path)) as c, tx(c):
        batch(c, conversation, 'staged', 'staged')
        c.execute("UPDATE daily_distillations SET atomic_count=9,attempt_count=3 WHERE id='staged'")
        batch(c, conversation, 'legacy', 'succeeded', 'b'*64)
    cards = {i['source_id']: i['stats'] for i in activities(client)['items']}
    assert cards['staged']['atomic_count'] == 0 and cards['staged']['batches']['total'] == 1
    assert cards['legacy']['unknown_output_batches'] == 1 and cards['legacy']['remaining_messages'] is None
    assert cards['legacy']['state'] == 'recorded'


def test_nightly_material_outcomes_are_disjoint_and_no_change_is_not_output(client, settings, conversation):
    pid = conversation['persona_id']
    with closing(connect(settings.db_path)) as c, tx(c):
        _domain(c, pid=pid, skey=None)
        _run(c, pid=pid)
        c.execute("UPDATE daily_nightly_runs SET inspected_snapshot_json=? WHERE id='run1'",
                  (json.dumps({'m1': 'r1', 'm2': 'r2', 'm3': 'r3', 'm4': 'r4'}),))
        for ordinal, status in enumerate(['succeeded','no_change','merged','failed','invalidated','artifact_ready']):
            _plan_item(c, pid=pid, iid=f'i{ordinal}', tid=f't{ordinal}', status=status)
        c.execute("INSERT INTO daily_topics(id,persona_id,domain_id,name,normalized_name,created_at,updated_at) VALUES ('t0',?,'d1','主题','主题','now','now')", (pid,))
        c.execute("INSERT INTO daily_topic_digests(id,persona_id,topic_id,created_at,updated_at) VALUES ('dig',?,'t0','now','now')", (pid,))
        c.execute("INSERT INTO daily_topic_digest_revisions(id,digest_id,persona_id,topic_id,revision_no,title,relative_path,sha256,body_chars,created_at) VALUES ('rev','dig',?,'t0',1,'摘要','synthetic.md',?,1,'now')", (pid, 'a'*64))
        c.execute("UPDATE daily_nightly_plan_items SET result_topic_id='t0',result_digest_revision_id='rev',created_topic=1 WHERE id='i0'")
        for ordinal, (mid, rev, outcome) in enumerate([('m1','r1','considered'),('m1','r1','covered'),('m1','r1','absorbed'),('m2','r2','covered'),('m3','r3','considered')]):
            c.execute('INSERT INTO daily_atomic_topic_dispositions(id,persona_id,atomic_memory_id,atomic_revision_id,topic_id,run_id,plan_item_id,outcome,created_at) VALUES (?,?,?,?,?,?,?,?,?)',
                      (f'disp{ordinal}',pid,mid,rev,'t0','run1','i0',outcome,'now'))
    stats = activities(client)['items'][0]['stats']
    assert stats['plans'] == dict(total=6,effective=5,planned=0,running=0,artifact_ready=1,succeeded=1,no_change=1,failed=1,merged=1,invalidated=1)
    assert stats['digest_count'] == stats['topic_count'] == stats['new_topics'] == 1
    assert stats['updated_topics'] == stats['unknown_topic_items'] == 0
    assert stats['materials'] == dict(total=3,absorbed=1,covered=1,considered=1,inspected=4,without_disposition=1)


def test_activity_pagination_reads_and_persona_archival_are_scoped(client, settings, conversation):
    with closing(connect(settings.db_path)) as c, tx(c):
        for i in range(24):
            batch(c, conversation, f'b{i}', 'succeeded', str(i).zfill(64))
    with closing(connect(settings.db_path)) as c:
        before = list(c.iterdump())
    first = activities(client, limit=20)
    second = activities(client, limit=20, before=first['next_before'])
    assert len(first['items']) == 20 and len(second['items']) == 4
    assert not {i['id'] for i in first['items']} & {i['id'] for i in second['items']}
    with closing(connect(settings.db_path)) as c:
        assert list(c.iterdump()) == before
    with closing(connect(settings.db_path)) as c, tx(c):
        c.execute("UPDATE daily_personas SET status='archived' WHERE id=?", (conversation['persona_id'],))
    assert activities(client)['items'] == []
    assert client.post('/api/starcore/activities/read', json={'ids': [first['items'][0]['id']]}).status_code == 404


def test_activity_api_rejects_malformed_and_unknown_receipts(client, settings, conversation):
    assert client.get('/api/starcore/activities', headers={'Authorization': ''}).status_code == 401
    for params in ({'limit': 101}, {'before': 'garbage'}):
        assert client.get('/api/starcore/activities', params=params).status_code == 422
    for payload in ({'ids': []}, {'ids': ['bad']}, {'ids': ['x'], 'run': True}):
        assert client.post('/api/starcore/activities/read', json=payload).status_code == 422
    with closing(connect(settings.db_path)) as c, tx(c):
        batch(c, conversation, 'rollback-read', 'succeeded')
    card = activities(client)['items'][0]
    assert client.post('/api/starcore/activities/read', json={'ids': [card['id'], 'bad']}).status_code == 422
    assert activities(client)['items'][0]['read_at'] is None
