"""Current peripheral consumers run without any retired memory tables."""
import sys
from dataclasses import replace

import pytest

from app.db import connect, tx
from app.services import daily_emotion_cards as cards, notifications, worker_heartbeat
from cleanup_fixtures import without_legacy_tables, seed_atomic, seed_topic


@pytest.fixture
def case(client, settings):
    without_legacy_tables(settings)
    result = seed_atomic(client, settings)
    result['topic'] = seed_topic(settings, result)
    return result


def test_current_reads_recovery_and_impacts_without_old_tables(client, settings, case):
    card = cards.create_emotion_card(settings, case['p'], '心语', '我会提前确认安排。',
            [{'kind': 'user', 'id': case['user']}], 'b3-periphery-card',
            atomic_memory_id=case['atomic']['id'])
    worker_heartbeat.beat(settings, loops={'nightly_consolidation': False})
    notifications.reconcile(settings)
    result = client.get(f"/api/daily/personas/{case['p']}/topics")
    assert result.status_code == 200, result.text
    overview = result.json()
    assert set(overview) == {'persona_id', 'active', 'nightly_enabled_setting', 'worker'}
    assert overview['active'][0]['id'] == case['topic']['id']
    assert overview['active'][0]['digest_title'] == '周末出行'
    assert overview['worker']['running'] and not overview['worker']['loops']['nightly_consolidation']
    result = client.get(f"/api/daily/personas/{case['p']}/topics/{case['topic']['id']}/digest")
    assert result.status_code == 200, result.text
    assert result.json()['sources'][0]['atomic_memory_id'] == case['atomic']['id']
    for path in [f"conversations/{case['c']}/deletion-impact",
                 f"emotion-cards/{card['id']}/deletion-impact", 'memory-store/integrity']:
        result = client.get('/api/daily/' + path)
        assert result.status_code == 200, result.text
    result = client.post('/api/daily/memory-store/recover')
    assert result.status_code == 200, result.text
    assert 'deletion_recovery' not in result.json()
    assert result.json()['recovered_count'] == 0
    # Other personas cannot inspect this topic; unknown persona directories fail.
    other = client.post('/api/daily/personas', json={'label': '其他人格'}).json()['id']
    assert client.get(f"/api/daily/personas/{other}/topics/{case['topic']['id']}/digest").status_code == 404
    assert client.get('/api/daily/personas/nonexistent/topics').status_code == 404


def test_notifications_pause_and_manual_unpause_without_old_tables(client, settings, case):
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute('UPDATE daily_conversations SET distill_auto_paused=1 WHERE id=?', (case['c'],))
        notifications.reconcile(settings)
        notifications.reconcile(settings)
        assert notifications.counts(settings)['action']['total'] == 1
        with tx(conn):
            conn.execute('UPDATE daily_conversations SET distill_auto_paused=0 WHERE id=?', (case['c'],))
        notifications.reconcile(settings)
        assert notifications.counts(settings)['action']['total'] == 0
        assert notifications.counts(settings)['recovered']['total'] == 0
    finally:
        conn.close()


@pytest.mark.parametrize('method,path', [
    ('get', '/personas/{p}/memories'), ('get', '/memories/retired'),
    ('delete', '/memories/retired'), ('get', '/memories/retired/deletion-impact'),
    ('get', '/personas/{p}/material-pool'), ('get', '/personas/{p}/material-pool/queue'),
    ('get', '/personas/{p}/material-pool/judgements'),
])
def test_retired_http_entries_are_absent(client, case, method, path):
    assert getattr(client, method)('/api/daily' + path.format(p=case['p'])).status_code in {404, 405}
    assert not any(route.path == '/api/daily/memories/{memory_id}' for route in client.app.routes)


@pytest.mark.parametrize('nightly', [False, True])
@pytest.mark.parametrize('crash', [False, True])
def test_worker_current_loops_and_cleanup(settings, monkeypatch, nightly, crash):
    from worker import main as worker
    import app.model_profiles
    settings = replace(settings, nightly_consolidation_enabled=nightly,
                       recall_index_enabled=True, cognition_review_enabled=True, distill_idle_enabled=True)
    events, heartbeats = [], []

    def loop_type(name):
        class Loop:
            interval = 1
            def __init__(self, *args, **kwargs):
                events.append((name, 'create'))
            def start(self):
                events.append((name, 'start'))
            def stop(self):
                events.append((name, 'stop'))
        return Loop

    for module, name, cls in [(worker.daily_recall_index, 'index', 'IndexLoop'),
                              (worker.daily_cognition_planner, 'cognition', 'CognitionReviewLoop'),
                              (worker.daily_distill_scheduler, 'idle', 'IdleDistillLoop'),
                              (worker.daily_nightly, 'nightly', 'NightlyConsolidationLoop'),
                              (worker.daily_user_profile_worker, 'profile', 'UserProfileLoop'),
                              (worker.reading_organize_worker, 'reading', 'ReadingOrganizeLoop'),
                              (worker.daily_autonomy_scheduler, 'wake', 'AutonomousWakeLoop')]:
        monkeypatch.setattr(module, cls, loop_type(name))
    class Heartbeat(loop_type('heartbeat')):
        def __init__(self, settings, *, loops):
            heartbeats.append(loops)
            super().__init__()
    class Worker:
        def __init__(self, *args, **kwargs): pass
        def install_signal_handlers(self): pass
        def run(self):
            if crash:
                raise RuntimeError('synthetic worker failure')
    monkeypatch.setattr(worker.worker_heartbeat, 'Heartbeat', Heartbeat)
    monkeypatch.setattr(worker, 'Worker', Worker)
    monkeypatch.setattr(worker, 'get_settings', lambda: settings)
    monkeypatch.setattr(app.model_profiles, 'validate_saved_profiles', lambda _: None)
    monkeypatch.setattr(sys, 'argv', ['worker'])
    if crash:
        with pytest.raises(RuntimeError, match='synthetic worker failure'):
            worker.main()
    else:
        worker.main()
    assert heartbeats == [{'recall_index': True, 'cognition_review': True,
                           'distill_idle': True, 'nightly_consolidation': nightly,
                           'autonomous_wake': False, 'user_profile': False, 'reading_organize': False}]
    assert {name for name, action in events if action == 'create'} == (
        {'index', 'cognition', 'idle', 'heartbeat', 'nightly', 'wake', 'profile', 'reading'})
    assert sorted(name for name, action in events if action == 'start') == sorted(
        name for name, action in events if action == 'stop')


def test_startup_recovery_without_old_tables(settings, monkeypatch):
    """Exercise lifespan after projecting the DB; schema migration belongs to B4."""
    from app import main
    from app.db import init_db
    from fastapi.testclient import TestClient
    init_db(settings.db_path)
    without_legacy_tables(settings)
    monkeypatch.setattr(main, 'init_db', lambda _: None)
    with TestClient(main.create_app(), headers={"Authorization": f"Bearer {settings.api_token}"}) as client:
        assert client.get('/api/starcore/counts').status_code == 200
