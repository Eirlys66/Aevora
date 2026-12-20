"""Read-only host inspection: fixed queries, two whitelists, redaction."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.errors import InvalidRequest
from app.services import daily_builtin_tools, daily_executor as executor

ROOT = Path(__file__).resolve().parents[2]


def _broker():
    spec = importlib.util.spec_from_file_location(
        'inspect_broker', ROOT / 'scripts' / 'aevora-exec-broker.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _root_owned(monkeypatch, conf):
    """Pretend the whitelist file is root-owned; the real one cannot be in tests."""
    real_stat = os.stat

    def fake_stat(path, *args, **kwargs):
        if str(path) == str(conf):
            return SimpleNamespace(st_uid=0, st_mode=0o644)
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, 'stat', fake_stat)


def test_redaction_strips_credentials_and_secrets():
    broker = _broker()
    assert broker.redact('token=abc123') == 'token=***'
    assert broker.redact('API_KEY: sk-live-999') == 'API_KEY=***'
    assert broker.redact('Authorization=Bearer abc.def') == 'Authorization=***'
    assert 'password' in broker.redact('password=hunter2')
    assert 'hunter2' not in broker.redact('password=hunter2')
    long_hex = 'a' * 40
    assert long_hex not in broker.redact('digest ' + long_hex)
    assert 'secret' not in broker.redact('postgres://user:secret@db/x')
    assert broker.redact('x' * 900) == 'x' * broker.MAX_LOG_LINE


def test_service_and_log_whitelists_are_independent(tmp_path, monkeypatch):
    broker = _broker()
    conf = tmp_path / 'inspect.conf'
    conf.write_text('service a.service\nlog b.service\n# service c.service\n',
                    encoding='utf-8')
    monkeypatch.setattr(broker, 'INSPECT_CONF', str(conf))
    _root_owned(monkeypatch, conf)
    services, logs = broker.inspect_lists()
    assert services == {'a.service'} and logs == {'b.service'}
    # 状态白名单里的服务不自动获得日志读取权，反之亦然。
    with pytest.raises(ValueError):
        broker.host_query('logs', {'unit': 'a.service'})
    with pytest.raises(ValueError):
        broker.host_query('services', {'unit': 'b.service'})


def test_non_root_config_is_ignored(tmp_path, monkeypatch):
    broker = _broker()
    conf = tmp_path / 'inspect.conf'
    conf.write_text('service a.service\n', encoding='utf-8')
    monkeypatch.setattr(broker, 'INSPECT_CONF', str(conf))
    services, logs = broker.inspect_lists()
    assert services == set() and logs == set()


def test_invalid_unit_names_are_dropped(tmp_path, monkeypatch):
    broker = _broker()
    conf = tmp_path / 'inspect.conf'
    conf.write_text('service a.service\nservice ../../etc/passwd\nlog a b\n',
                    encoding='utf-8')
    monkeypatch.setattr(broker, 'INSPECT_CONF', str(conf))
    _root_owned(monkeypatch, conf)
    services, logs = broker.inspect_lists()
    assert services == {'a.service'} and logs == set()


def test_limits_are_clamped_before_reaching_the_host(monkeypatch):
    broker = _broker()
    seen = {'logs': [], 'processes': []}

    def fake_logs(unit, lines):
        seen['logs'].append((unit, lines))
        return {'ok': True}

    def fake_processes(limit):
        seen['processes'].append(limit)
        return {'ok': True}

    monkeypatch.setattr(broker, 'inspect_lists', lambda: ({'a.service'}, {'a.service'}))
    monkeypatch.setattr(broker, '_logs', fake_logs)
    monkeypatch.setattr(broker, '_processes', fake_processes)
    broker.host_query('logs', {'unit': 'a.service', 'lines': 500})
    broker.host_query('logs', {'unit': 'a.service'})
    broker.host_query('processes', {'limit': 500})
    assert seen['logs'][0][1] == broker.MAX_LOG_LINES
    assert seen['logs'][1][1] == 20
    assert seen['processes'] == [broker.MAX_PROCESSES]


def test_logs_uses_a_fixed_tool_and_never_a_shell(monkeypatch):
    broker = _broker()
    captured = {}

    def fake_run(argv, **kwargs):
        captured['argv'] = argv
        captured['kwargs'] = kwargs
        return SimpleNamespace(stdout='2026 line token=abc\n'.encode(), returncode=0)

    monkeypatch.setattr(broker.subprocess, 'run', fake_run)
    result = broker._logs('aevora-api.service', 7)
    assert captured['argv'][0] == broker.JOURNALCTL
    assert '-n' in captured['argv'] and '7' in captured['argv']
    assert 'shell' not in captured['kwargs']
    assert captured['kwargs']['env'] is broker.FIXED_ENV
    assert result['lines'] == ['2026 line token=***']


def test_unknown_query_is_rejected():
    broker = _broker()
    with pytest.raises(ValueError):
        broker.host_query('systemctl', {})


def test_executor_declares_the_inspection_tool():
    assert executor.INSPECT_TOOL in executor.EXEC_TOOL_NAMES
    assert executor.SHELL_TOOL not in executor.INSPECT_TOOL
    schema = executor.schema_of(executor.INSPECT_TOOL)
    assert schema['required'] == ['query']
    assert tuple(schema['properties']['query']['enum']) == executor.INSPECT_QUERIES
    assert schema['additionalProperties'] is False


def test_inspection_call_bypasses_workspace_and_attachments(settings, tmp_path, monkeypatch):
    monkeypatch.setenv('AEVORA_EXEC_ENABLED', '1')
    monkeypatch.setattr(executor, 'ENV_ROOT', tmp_path / 'envs')
    captured = {}

    def fake_request(payload, timeout=None):
        captured['payload'] = payload
        return {'ok': True, 'query': 'overview'}

    monkeypatch.setattr(executor, '_broker_request', fake_request)
    monkeypatch.setattr(executor, 'attachment_manifest',
                        lambda *a, **k: pytest.fail('只读查询不该读附件清单'))
    result = executor.call(settings, 'persona', 'session', executor.INSPECT_TOOL,
                           {'query': 'overview'})
    assert result == {'ok': True, 'query': 'overview'}
    assert captured['payload']['action'] == 'host'
    assert captured['payload']['op'] == 'overview'
    assert 'attachments' not in captured['payload']


def test_inspection_call_rejects_unknown_query(settings, tmp_path, monkeypatch):
    monkeypatch.setenv('AEVORA_EXEC_ENABLED', '1')
    monkeypatch.setattr(executor, 'ENV_ROOT', tmp_path / 'envs')
    monkeypatch.setattr(executor, '_broker_request',
                        lambda *a, **k: {'ok': True})
    with pytest.raises(InvalidRequest):
        executor.call(settings, 'persona', 'session', executor.INSPECT_TOOL,
                      {'query': 'shutdown'})


def test_broker_rejection_surfaces_as_readable_error(settings, tmp_path, monkeypatch):
    monkeypatch.setenv('AEVORA_EXEC_ENABLED', '1')
    monkeypatch.setattr(executor, 'ENV_ROOT', tmp_path / 'envs')
    monkeypatch.setattr(executor, '_broker_request',
                        lambda *a, **k: {'ok': False, 'error': '该服务不在日志读取白名单内'})
    with pytest.raises(InvalidRequest, match='白名单'):
        executor.call(settings, 'persona', 'session', executor.INSPECT_TOOL,
                      {'query': 'logs', 'unit': 'ssh.service'})


def test_inspection_tool_lives_in_its_own_on_demand_group():
    label, names = daily_builtin_tools.GROUPS['host']
    assert names == {executor.INSPECT_TOOL}
    assert executor.INSPECT_TOOL in daily_builtin_tools.RESERVED_NAMES
    assert executor.INSPECT_TOOL not in daily_builtin_tools.RESIDENT_NAMES
    assert label


def test_host_action_is_part_of_the_broker_protocol():
    broker = _broker()
    assert 'host' in broker.ACTIONS
    assert {'overview', 'storage', 'processes', 'services', 'logs'} == broker.INSPECT_OPS
    data = {'action': 'host', 'env': None, 'op': 'overview', 'timeout': 10}
    with pytest.raises(ValueError):
        broker.validate(dict(data, op='shell'))
