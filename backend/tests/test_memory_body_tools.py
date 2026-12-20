"""Model reads expose submitted body, while immutable Markdown stays intact."""
import pytest

from app.services import daily_tool_dispatch
from app.services import daily_emotion_cards as memories, daily_memory_store, daily_self_awareness as cognition
from cleanup_fixtures import seed_atomic


@pytest.mark.parametrize('title,body', [
    ('单独标题', '第一段\n\n第二段'),
    ('单独标题', '# 单独标题\n\n这是正文自己写的标题，应保留。'),
])
def test_card_and_t3_body_reads_preserve_authored_headings(client, settings, monkeypatch, title, body):
    case = seed_atomic(client, settings)
    persona, user, memory = {'id':case['p']}, case['user'], case['atomic']
    card = memories.create_emotion_card(
        settings, persona['id'], title, body, [{'kind':'user','id':user}],
        'body-card-000001', atomic_memory_id=memory['id'])
    t3 = cognition.create_chat_self_awareness(
        settings, persona['id'], title, body, user, 'body-t3-000001')
    for name, arguments in [
        ('read_memory_emotion_card', {'memory_id':memory['id'],'card_id':card['id']}),
        ('read_self_awareness', {'self_awareness_id':t3['id']}),
    ]:
        budget = {'used':0}
        first = daily_tool_dispatch._execute_memory_tool(settings, persona['id'], 'read-body', 0,
                                          name, arguments, set(), budget)
        assert first['title'] == title
        assert first['body'] == body
        second = daily_tool_dispatch._execute_memory_tool(settings, persona['id'], 'read-body', 1,
                                           name, {**arguments,'offset_chars':3}, set(), {'used':0})
        assert second['body'] == body[3:]
        assert not second['body_truncated']
    assert memories.read_emotion_card(settings, card['id'])['markdown'] == f'# {title}\n\n{body}\n'
    assert cognition.read_self_awareness(settings, t3['id'])['markdown'] == f'# {title}\n\n{body}\n'
    for kind, item in [('card', card), ('cognition', t3)]:
        response = client.get(f"/api/daily/personas/{persona['id']}/memory-center/items/{kind}/{item['id']}")
        assert response.status_code == 200
        assert response.json()['body'] == response.json()['edit_body'] == body


def test_envelope_helper_does_not_strip_unrecognized_legacy_text():
    text = '# 其他标题\n\n旧内容\n'
    assert daily_memory_store.markdown_body(text, '独立标题') == text


@pytest.fixture(autouse=True)
def no_retired_schema(client, settings):
    from cleanup_fixtures import without_legacy_tables
    without_legacy_tables(settings)
