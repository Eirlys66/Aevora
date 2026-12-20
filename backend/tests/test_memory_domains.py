"""Owner domain browsing matches atom/topic lists and never initializes on GET."""
from contextlib import closing
from app.db import connect, tx
from test_memory_browser import seed, base


def test_domain_counts_filter_and_empty_domain_are_read_only(client, settings, seed):
    p = seed['p']
    with closing(connect(settings.db_path)) as c:
        domain = c.execute('SELECT domain_id FROM daily_topics WHERE id=?', (seed['topic']['id'],)).fetchone()[0]
        before = list(c.iterdump())
    response = client.get(base(p) + '/domains')
    assert response.status_code == 200, response.text
    domains = response.json()['domains']
    own = next(d for d in domains if d['id'] == domain)
    assert own['atomic_count'] == own['topic_count'] == 1
    result = client.get(base(p) + '/items/topic', params={'domain_id': domain}).json()
    assert [i['id'] for i in result['items']] == [seed['topic']['id']]
    empty = next(d for d in domains if d['atomic_count'] == d['topic_count'] == 0)
    assert client.get(base(p) + '/items/topic', params={'domain_id': empty['id']}).json()['items'] == []
    with closing(connect(settings.db_path)) as c:
        assert list(c.iterdump()) == before


def test_domains_and_topic_filter_reject_foreign_persona(client, seed):
    other = client.post('/api/daily/personas', json={'label': '别的人格'}).json()['id']
    domain = client.get(base(other) + '/domains').json()['domains'][0]['id']
    assert client.get(base(seed['p']) + '/items/topic', params={'domain_id': domain}).status_code == 404
    assert client.get(base(seed['p']) + '/items/batch', params={'domain_id': domain}).status_code == 422
    assert client.get(base('missing') + '/domains').status_code == 404
    assert client.get(base(seed['p']) + '/domains', headers={'Authorization': ''}).status_code == 401
