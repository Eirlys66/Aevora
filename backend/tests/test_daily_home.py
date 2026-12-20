"""Daily home bindings survive refresh, retries and competing requests."""
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.db import connect, tx
from app.schemas import DailyPersonaCreate
from app.services import daily_personas, daily_home


def test_create_card_is_retry_safe_and_survives_rename(client, settings):
    assert client.get('/api/daily/home-cards').json()['bindings'] == {'soren': None, 'astar': None}
    first = client.post('/api/daily/personas', json={'label': '测试甲', 'home_card': 'soren', 'ai_persona': '样本身份'}).json()
    again = client.post('/api/daily/personas', json={'label': '重试', 'home_card': 'soren'}).json()
    assert first['id'] == again['id']
    assert again['label'] == '测试甲'
    assert len(client.get('/api/daily/personas').json()['personas']) == 1
    renamed = client.patch('/api/daily/personas/' + first['id'], json={
        'label': '新名字', 'expected_revision': first['core_revision'],
    })
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()['label'] == '新名字'
    assert renamed.json()['core_revision'] == first['core_revision'] + 1
    assert daily_home.list_bindings(settings)['soren'] == first['id']
    assert 'daily_home_card' not in str(first)
    assert first['ai_persona'] == '样本身份'


def test_existing_bindings_are_unique_and_cannot_be_overwritten(client):
    a = client.post('/api/daily/personas', json={'label': '甲'}).json()['id']
    b = client.post('/api/daily/personas', json={'label': '乙'}).json()['id']
    for _ in range(2):
        assert client.put('/api/daily/home-cards/soren', json={'persona_id': a}).status_code == 200
    assert client.put('/api/daily/home-cards/astar', json={'persona_id': a}).status_code == 409
    assert client.put('/api/daily/home-cards/soren', json={'persona_id': b}).status_code == 409
    assert client.put('/api/daily/home-cards/astar', json={'persona_id': b}).status_code == 200
    assert client.get('/api/daily/home-cards').json()['bindings'] == {'soren': a, 'astar': b}


def test_invalid_bindings_do_not_write_metadata(client):
    assert client.put('/api/daily/home-cards/soren', json={'persona_id': 'missing'}).status_code == 404
    assert client.put('/api/daily/home-cards/unknown', json={'persona_id': 'missing'}).status_code == 422
    assert client.post('/api/daily/personas', json={'label': '甲', 'home_card': 'unknown'}).status_code == 422
    assert client.get('/api/daily/home-cards').json()['bindings'] == {'soren': None, 'astar': None}


def test_inactive_persona_becomes_unbound(client, settings):
    old = client.post('/api/daily/personas', json={'label': '旧', 'home_card': 'astar'}).json()['id']
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute("UPDATE daily_personas SET status='archived' WHERE id=?", (old,))
    finally:
        conn.close()
    assert client.get('/api/daily/home-cards').json()['bindings']['astar'] is None
    assert client.put('/api/daily/home-cards/astar', json={'persona_id': old}).status_code == 404
    new = client.post('/api/daily/personas', json={'label': '新', 'home_card': 'astar'}).json()['id']
    assert old != new
    assert daily_home.list_bindings(settings)['astar'] == new


def test_creation_and_claim_roll_back_together(client, settings, monkeypatch):
    def fail(*args):
        raise RuntimeError('simulated claim failure')
    monkeypatch.setattr(daily_home, 'claim', fail)
    with pytest.raises(RuntimeError):
        daily_personas.create_persona(settings, DailyPersonaCreate(label='甲', home_card='soren').model_dump())
    assert daily_personas.list_personas(settings) == []
    assert daily_home.list_bindings(settings)['soren'] is None


def test_concurrent_create_claims_one_persona(client, settings):
    def create(_):
        return daily_personas.create_persona(settings, DailyPersonaCreate(label='测试甲', home_card='soren').model_dump())['id']
    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = list(pool.map(create, range(4)))
    assert len(set(ids)) == 1
    assert len(daily_personas.list_personas(settings)) == 1
    assert daily_home.list_bindings(settings)['soren'] == ids[0]


def test_home_endpoints_require_authentication(client):
    assert client.get('/api/daily/home-cards', headers={'Authorization': ''}).status_code == 401
    assert client.put('/api/daily/home-cards/soren', headers={'Authorization': ''}, json={'persona_id': 'any'}).status_code == 401
