"""Batch browser follows the 1:N atomic contract; synthetic data, no providers."""
import hashlib
import json

import pytest

from app.clock import utcnow_iso
from app.db import connect, tx
from app.services import daily_atomic_memories as atoms, daily_domains
from test_daily_atomic_distillation import _setup_conv_with_turns


@pytest.fixture
def batch(client, settings):
    pid, cid = _setup_conv_with_turns(client, settings, [('测试出行计划', '先确认出行时间')])
    domain = next(d['id'] for d in daily_domains.list_domains(settings, pid) if d['system_key'] == 'life')
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_distillations (id,conversation_id,persona_id,status,retain_count,"
                "first_turn_seq,last_turn_seq,message_count,char_count,digest,scope_json,output_kind,"
                "atomic_count,is_empty_ok,created_at,updated_at) "
                "VALUES ('batch_browser_atomic',?,?,'succeeded',0,1,1,2,20,'browser-atomic',?,'atomic',2,0,?,?)",
                (cid, pid, json.dumps({'messages': [{'kind': 'user', 'message_id': 'umsg_1',
                 'content_sha256': hashlib.sha256('测试出行计划'.encode()).hexdigest()}]}), now, now),
            )
            created = atoms.insert_batch_atomic_memories_tx(
                conn, settings, batch_id='batch_browser_atomic', persona_id=pid, conversation_id=cid,
                items=[{'content': content, 'domain_id': domain, 'sources': []}
                       for content in ('我记下了出行计划。', '我会先确认出行时间。')], enqueue_index=False,
            )
    finally:
        conn.close()
    return {'pid': pid, 'cid': cid, 'domain': domain, 'items': created,
            'url': f'/api/daily/personas/{pid}/memory-center/items/batch/batch_browser_atomic'}


def read(client, batch, **params):
    response = client.get(batch['url'], params=params)
    assert response.status_code == 200, response.text
    return response.json()


def change(settings, sql, args=()):
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(sql, args)
    finally:
        conn.close()


def test_all_atomic_outputs_order_links_and_frozen_sources_are_read_only(client, settings, batch):
    conn = connect(settings.db_path)
    before = list(conn.iterdump())
    conn.close()
    result = read(client, batch)
    assert '原子记忆 1' in result['body'] and '原子记忆 2' in result['body']
    assert result['body'].index('出行计划') < result['body'].index('确认出行时间')
    links = [link for link in result['links'] if link['kind'] == 'atomic']
    assert [link['id'] for link in links] == [item['id'] for item in batch['items']]
    for link in links:
        response = client.get(f"/api/daily/personas/{batch['pid']}/memory-center/items/atomic/{link['id']}",
                              params={'revision': link['revision_id']})
        assert response.status_code == 200, response.text
        assert response.json()['revision_no'] == 1
    source = next(link for link in result['links'] if link['kind'] == 'user')
    assert source['expected_sha256'] == hashlib.sha256('测试出行计划'.encode()).hexdigest()
    endpoint = f"/api/daily/personas/{batch['pid']}/memory-center/items/user/{source['id']}"
    assert client.get(endpoint, params={'expected_sha256': source['expected_sha256']}).status_code == 200
    conn = connect(settings.db_path)
    assert list(conn.iterdump()) == before
    conn.close()


def test_original_versions_survive_revision_and_deleted_outputs_stay_hidden(client, settings, batch):
    first, second = batch['items']
    original = atoms.read_atomic_memory(settings, first['id'], persona_id=batch['pid'])
    atoms.revise_atomic_memory(settings, batch['pid'], first['id'], content='这是后来人工修改的记忆。',
        expected_revision_id=first['revision_id'], expected_sha256=original['content_sha256'], enqueue_index=False)
    atoms.delete_atomic_memory(settings, batch['pid'], second['id'])
    result = read(client, batch)
    assert '我记下了出行计划。' in result['body'] and '后来人工修改' not in result['body']
    assert '我会先确认出行时间。' not in result['body'] and '该条目已删除' in result['body']
    links = [link for link in result['links'] if link['kind'] == 'atomic']
    assert len(links) == 1 and links[0]['revision_id'] == first['revision_id']
    assert '后续已有修订' in links[0]['relation']
    old = client.get(f"/api/daily/personas/{batch['pid']}/memory-center/items/atomic/{first['id']}",
                     params={'revision': links[0]['revision_id']}).json()
    assert old['revision_no'] == 1 and old['revision_state'] == 'superseded'
    assert old['body'] == original['content']


def test_successful_empty_batch_is_not_failure(client, settings, batch):
    # Detach synthetic outputs rather than physically deleting any production record.
    change(settings, 'UPDATE daily_atomic_memories SET batch_id=NULL,item_ordinal=NULL')
    change(settings, 'UPDATE daily_distillations SET atomic_count=0,is_empty_ok=1')
    result = read(client, batch)
    assert '整理成功，合法产出 0 条' in result['body']
    assert not [link for link in result['links'] if link['kind'] == 'atomic']
    assert any('这不是整理失败' in note for note in result['notes'])


@pytest.mark.parametrize('status', ['running', 'staged', 'failed'])
def test_uncommitted_outputs_are_explicitly_staged(client, settings, batch, status):
    change(settings, "UPDATE daily_distillations SET status=?,staged_items_json=?,error_code='synthetic_error'",
           (status, json.dumps([{'content': '这是尚未提交的产物。'}])))
    result = read(client, batch)
    assert result['status'] == status and '暂存条目 1' in result['body']
    assert '尚未提交的产物' in result['body']
    assert any('尚未正式提交' in note for note in result['notes'])
    assert not [link for link in result['links'] if link['kind'] == 'atomic']
    assert '错误：synthetic_error' in result['notes']


@pytest.mark.parametrize('staged', [None, '[]', '{}'])
def test_failed_or_invalid_stage_is_not_successful_empty(client, settings, batch, staged):
    change(settings, "UPDATE daily_distillations SET status='failed',staged_items_json=?", (staged,))
    result = read(client, batch)
    assert '合法产出 0 条' not in result['body']
    assert any('尚未正式提交' in note or '尚无可读取' in note for note in result['notes'])


def test_all_deleted_is_not_an_empty_extraction(client, settings, batch):
    for item in batch['items']:
        atoms.delete_atomic_memory(settings, batch['pid'], item['id'])
    result = read(client, batch)
    assert any('正式产出：2 条' in note and '已删除 2 条' in note for note in result['notes'])
    assert '合法产出 0 条' not in result['body']
    assert not [link for link in result['links'] if link['kind'] == 'atomic']


def test_missing_association_and_corrupt_original_are_not_fabricated(client, settings, batch):
    change(settings, 'UPDATE daily_atomic_memory_revisions SET content=? WHERE id=?',
           ('未经修订篡改的正文', batch['items'][0]['revision_id']))
    change(settings, 'UPDATE daily_atomic_memories SET batch_id=NULL,item_ordinal=NULL WHERE id=?',
           (batch['items'][1]['id'],))
    result = read(client, batch)
    assert '校验失败' in result['body'] and '未经修订篡改' not in result['body']
    assert any('不一致' in note for note in result['notes'])
    assert not [link for link in result['links'] if link['kind'] == 'atomic']


def test_batch_and_atomic_links_reject_another_persona(client, batch):
    other = client.post('/api/daily/personas', json={'label': '其他人格'}).json()['id']
    assert client.get(batch['url'].replace(batch['pid'], other)).status_code == 404
    first = batch['items'][0]
    assert client.get(f"/api/daily/personas/{other}/memory-center/items/atomic/{first['id']}",
                      params={'revision': first['revision_id']}).status_code == 404


def test_links_paginate_all_outputs_without_dropping_source_messages(client, settings, batch):
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            # Existing ordinals 0/1 are idempotently retained; append 53 more.
            atoms.insert_batch_atomic_memories_tx(conn, settings, batch_id='batch_browser_atomic',
                persona_id=batch['pid'], conversation_id=batch['cid'], enqueue_index=False,
                items=[{'content': f'原子记忆测试条目 {index}', 'domain_id': batch['domain'], 'sources': []}
                       for index in range(55)])
            conn.execute('UPDATE daily_distillations SET atomic_count=55')
    finally:
        conn.close()
    first = read(client, batch)
    second = read(client, batch, link_offset=50)
    assert first['links_has_more'] and not second['links_has_more']
    links = first['links'] + second['links']
    assert first['link_total'] == len(links) == 56
    assert len({link['id'] for link in links if link['kind'] == 'atomic'}) == 55
    assert links[-1]['kind'] == 'user'
