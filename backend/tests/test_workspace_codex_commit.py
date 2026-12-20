"""Real temporary Git repositories exercise commit atomicity and recovery states."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from codex_bridge.commits import CommitFailure, commit_diagnostic
from codex_bridge.isolation import Config
from codex_bridge.protocol import Rpc
from codex_bridge.server import Bridge
from test_workspace_codex import config, git, FAKE, start, wait


def index_path(config):
    return Path(config.git('rev-parse', '--path-format=absolute', '--git-path', 'index'))


def assert_clean_metadata(config, original, head):
    path = index_path(config)
    assert path.read_bytes() == original
    assert git(config.work, 'rev-parse', 'HEAD') == head
    assert not path.with_name('index.lock').exists()
    assert not list(path.parent.glob('aevora-commit-*'))


def test_commit_selected_new_modified_deleted_and_literal_paths(config):
    before = git(config.work, 'rev-parse', 'HEAD')
    (config.work/'example.txt').unlink()
    for name in ('new [x].txt', '中文.md', 'unselected.txt'):
        (config.work/name).write_text(name)
    oid = config.commit(['example.txt', 'new [x].txt', '中文.md'], 'selected files only')
    assert git(config.work, 'rev-parse', 'master') == before
    assert git(config.work, 'rev-parse', 'HEAD^') == before
    assert git(config.work, 'rev-parse', 'HEAD') == oid
    assert git(config.work, 'diff', '--cached', '--name-only') == ''
    assert git(config.work, 'show', 'HEAD:new [x].txt') == 'new [x].txt'
    assert git(config.work, 'show', 'HEAD:中文.md') == '中文.md'
    assert git(config.work, 'ls-tree', '--name-only', 'HEAD', 'example.txt', 'unselected.txt') == ''
    assert (config.work/'unselected.txt').read_text() == 'unselected.txt'
    assert git(config.work, 'log', '-1', '--format=%an') == 'Aevora Codex'


def test_failure_retries_leave_original_index_and_worktree_untouched(config, monkeypatch):
    path = index_path(config)
    original = path.read_bytes()
    head = git(config.work, 'rev-parse', 'HEAD')
    (config.work/'example.txt').write_text('new code')
    original_git = Config.git
    def fail_tree(self, *args, **kwargs):
        if args[0] == 'write-tree':
            raise subprocess.CalledProcessError(128, ['git'], stderr=b'insufficient permission SECRET_TOKEN private data')
        return original_git(self, *args, **kwargs)
    with monkeypatch.context() as m:
        m.setattr(Config, 'git', fail_tree)
        for _ in range(2):
            with pytest.raises(subprocess.CalledProcessError) as caught:
                config.commit(['example.txt'], 'retryable failure')
            assert commit_diagnostic(caught.value)[0] == 'git_permissions'
            assert 'SECRET_TOKEN' not in commit_diagnostic(caught.value)[1]
            assert_clean_metadata(config, original, head)
            assert (config.work/'example.txt').read_text() == 'new code'
    assert config.commit(['example.txt'], 'retry succeeds') != head
    assert git(config.work, 'diff', '--cached', '--name-only') == ''


def test_existing_staging_and_existing_lock_are_preserved(config):
    path = index_path(config)
    (config.work/'example.txt').write_text('someone else staged this')
    git(config.work, 'add', 'example.txt')
    original = path.read_bytes()
    with pytest.raises(CommitFailure) as caught:
        config.commit(['example.txt'], 'must refuse')
    assert caught.value.code == 'existing_staging'
    assert path.read_bytes() == original
    lock = path.with_name('index.lock')
    lock.write_text('foreign lock')
    with pytest.raises(CommitFailure) as caught:
        config.commit(['example.txt'], 'must not remove foreign lock')
    assert caught.value.code == 'index_locked'
    assert lock.read_text() == 'foreign lock'
    assert path.read_bytes() == original


@pytest.mark.parametrize('paths, code', [(['example.txt'], 'no_changes'), (['missing.txt'], 'invalid_path')])
def test_no_changes_and_missing_paths_do_not_dirty_index(config, paths, code):
    original = index_path(config).read_bytes()
    head = git(config.work, 'rev-parse', 'HEAD')
    with pytest.raises(Exception) as caught:
        config.commit(paths, 'nothing to commit')
    assert commit_diagnostic(caught.value)[0] == code
    assert_clean_metadata(config, original, head)


def test_real_index_is_locked_while_private_staging_runs(config, monkeypatch):
    (config.work/'example.txt').write_text('selected')
    (config.work/'foreign.txt').write_text('not selected')
    original_git = Config.git
    observed = []
    def concurrent_add(self, *args, **kwargs):
        if args[0] == 'add':
            with pytest.raises(subprocess.CalledProcessError) as caught:
                original_git(self, 'add', 'foreign.txt')
            observed.append(caught.value.stderr)
        return original_git(self, *args, **kwargs)
    monkeypatch.setattr(Config, 'git', concurrent_add)
    config.commit(['example.txt'], 'hold original index lock')
    assert observed and b'index.lock' in observed[0]
    assert git(config.work, 'ls-tree', '--name-only', 'HEAD', 'foreign.txt') == ''


def test_branch_compare_and_swap_does_not_overwrite_another_commit(config, monkeypatch):
    original = index_path(config).read_bytes()
    before = git(config.work, 'rev-parse', 'HEAD')
    tree = git(config.work, 'rev-parse', 'HEAD^{tree}')
    external = config.git('commit-tree', tree, '-p', before, input=b'concurrent ref writer\n')
    (config.work/'example.txt').write_text('selected')
    original_git = Config.git
    def move_ref(self, *args, **kwargs):
        if args[0] == 'update-ref':
            original_git(self, 'update-ref', 'refs/heads/test', external, before)
        return original_git(self, *args, **kwargs)
    monkeypatch.setattr(Config, 'git', move_ref)
    with pytest.raises(CommitFailure) as caught:
        config.commit(['example.txt'], 'should not overwrite')
    assert caught.value.code == 'branch_changed'
    assert_clean_metadata(config, original, external)
    assert git(config.work, 'rev-parse', 'master') == before


@pytest.mark.parametrize('failure', ['publish', 'lost_ack'])
def test_uncertain_result_retains_valid_recovery_index(config, monkeypatch, failure):
    path = index_path(config)
    original = path.read_bytes()
    before = git(config.work, 'rev-parse', 'HEAD')
    (config.work/'example.txt').write_text('new version')
    if failure == 'publish':
        original_replace = os.replace
        def fail_publish(source, target):
            if target == path:
                raise PermissionError('SECRET_TOKEN')
            return original_replace(source, target)
        monkeypatch.setattr(os, 'replace', fail_publish)
    else:
        original_git = Config.git
        def lose_ack(self, *args, **kwargs):
            result = original_git(self, *args, **kwargs)
            if args[0] == 'update-ref':
                raise subprocess.TimeoutExpired(['git'], 30)
            return result
        monkeypatch.setattr(Config, 'git', lose_ack)
    with pytest.raises(CommitFailure) as caught:
        config.commit(['example.txt'], 'possible successful commit')
    assert caught.value.code == 'outcome_unknown'
    assert path.read_bytes() == original
    assert git(config.work, 'rev-parse', 'HEAD') != before
    assert git(config.work, 'rev-parse', 'master') == before
    lock = path.with_name('index.lock')
    assert lock.exists()
    assert config.git('diff', '--cached', '--name-only', index_file=lock) == ''


@pytest.mark.parametrize('exc, code', [
    (PermissionError('PRIVATE'), 'git_permissions'),
    (subprocess.TimeoutExpired(['SECRET'], 30), 'timeout'),
    (subprocess.CalledProcessError(128, ['git'], stderr=b'No space left on device SECRET'), 'disk_full'),
    (RuntimeError('PRIVATE'), 'git_failed'),
])
def test_diagnostics_never_echo_raw_error(exc, code):
    category, text = commit_diagnostic(exc)
    assert category == code
    assert 'PRIVATE' not in text and 'SECRET' not in text


def test_bridge_persists_safe_commit_failure_in_history(config, tmp_path, caplog):
    fake = tmp_path/'fake-failure.py'
    fake.write_text(FAKE.replace("assert m['result']['success']", "assert not m['result']['success']; assert 'no_changes' in str(m['result'])"))
    def factory(argv, env):
        return Rpc([sys.executable, '-u', str(fake)], {'PATH': '/usr/bin:/bin'})
    bridge = Bridge(config, rpc_factory=factory)
    try:
        row = wait(bridge, start(bridge, 'commit')['run_id'])
        failures = [i for i in row['items'] if i.get('status') == 'failed']
        assert len(failures) == 1 and '[no_changes]' in failures[0]['text']
        assert 'category=no_changes' in caplog.text
        assert git(config.work, 'diff', '--cached', '--name-only') == ''
    finally:
        bridge.shutdown()
