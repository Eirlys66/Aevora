"""Fixed TEST commits with a private index and safe, actionable failure messages."""
from __future__ import annotations

import errno
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile


MESSAGES = {
    'invalid_arguments': '提交参数无效：须提供1至100个明确文件及1至1000字符的说明。',
    'invalid_path': '提交路径无效、越界、属于运行数据，或提供了整个目录。',
    'workspace': '固定 TEST 工作目录校验失败，请核对分支与目录。',
    'existing_staging': '已有暂存内容，请先人工核对；没有改动原暂存区。',
    'index_locked': 'Git 索引正被其他操作锁定，请待操作结束后重试；不要直接删除锁。',
    'git_permissions': 'Git 元数据不可写，请由管理员核对属主和写权限；不需要扩大模型权限。',
    'no_changes': '所列文件没有可提交的改动，请核对文件列表或已有提交。',
    'branch_changed': 'TEST 分支在提交期间变化，已停止本次提交，请核对最新提交。',
    'timeout': 'Git 操作超时，请核对状态后再决定是否重试。',
    'disk_full': 'Git 写入空间不足，请由管理员检查磁盘。',
    'outcome_unknown': '提交结果需要人工核对；可能已更新 TEST，索引恢复锁已保留，不要重复提交或直接删除锁。',
    'git_failed': 'Git 未能完成提交，请由管理员检查；没有改动原暂存区。',
}


class CommitFailure(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(MESSAGES[code])


def commit_diagnostic(exc):
    """Raw Git errors may contain paths or secrets; return only fixed text."""
    if isinstance(exc, CommitFailure):
        return exc.code, str(exc)
    if isinstance(exc, subprocess.TimeoutExpired):
        code = 'timeout'
    elif isinstance(exc, PermissionError):
        code = 'git_permissions'
    elif isinstance(exc, OSError):
        code = {errno.EACCES: 'git_permissions', errno.EPERM: 'git_permissions',
                errno.EROFS: 'git_permissions', errno.ENOSPC: 'disk_full',
                errno.EDQUOT: 'disk_full'}.get(exc.errno, 'git_failed')
    else:
        raw = getattr(exc, 'stderr', b'') or b''
        text = (raw.decode('utf-8', errors='replace') if isinstance(raw, bytes) else str(raw))[:32000].lower()
        if any(s in text for s in ('insufficient permission', 'permission denied', 'read-only file system')):
            code = 'git_permissions'
        elif 'index.lock' in text and 'file exists' in text:
            code = 'index_locked'
        elif 'no space left' in text or 'disk quota exceeded' in text:
            code = 'disk_full'
        elif 'pathspec' in text and 'did not match' in text:
            code = 'invalid_path'
        else:
            code = 'git_failed'
    return code, MESSAGES[code]


def _validate(config, paths, message):
    if (not isinstance(message, str) or not message.strip() or len(message) > 1000
            or not isinstance(paths, list) or not 1 <= len(paths) <= 100
            or any(not isinstance(p, str) for p in paths)):
        raise CommitFailure('invalid_arguments')
    for name in paths:
        rel = Path(name)
        if (rel.is_absolute() or not rel.parts or name in ('', '.', './')
                or any(part in ('..', '.git') for part in rel.parts)
                or rel.parts[0] in ('data', 'backups', 'artifacts', 'projects', '.codex')
                or (config.work / rel).is_dir()
                or not (config.work / rel).resolve().is_relative_to(config.work)):
            raise CommitFailure('invalid_path')


def commit_changes(config, paths, message):
    """Hold the real index lock, stage privately, then CAS-update only refs/heads/test.

    Failed staging/tree/commit writes never touch the original index. The valid new
    index lock is retained if the ref changed but publishing the index is uncertain.
    No reset, automatic retries, hooks, or writes to master are used.
    """
    _validate(config, paths, message)
    try:
        config.check()
    except ValueError as exc:
        raise CommitFailure('workspace') from exc
    index = Path(config.git('rev-parse', '--path-format=absolute', '--git-path', 'index'))
    lock = index.with_name(index.name + '.lock')
    try:
        fd = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError as exc:
        raise CommitFailure('index_locked') from exc
    ref_written = False
    published = False
    try:
        config.check()
        if config.git('diff', '--cached', '--name-only'):
            raise CommitFailure('existing_staging')
        before = config.git('rev-parse', 'HEAD')
        with tempfile.TemporaryDirectory(prefix='aevora-commit-', dir=index.parent) as folder:
            private = Path(folder) / 'index'
            if index.exists():
                # Preserve index mtime and invalidate stat cache strictly for target paths below
                # so same-second same-length rewrites across a second boundary never hit racy-git no_changes.
                shutil.copy2(index, private)
                mode = stat.S_IMODE(index.stat().st_mode)
            else:
                config.git('read-tree', before, index_file=private)
                mode = 0o600
            existing_paths = [
                p for p in paths
                if (config.work / p).exists() or (config.work / p).is_symlink()
            ]
            if existing_paths:
                config.git('rm', '--cached', '--ignore-unmatch', '-q', '--', *existing_paths, index_file=private)
            config.git('add', '--', *paths, index_file=private)
            if not config.git('diff', '--cached', '--name-only', index_file=private):
                raise CommitFailure('no_changes')
            tree = config.git('write-tree', index_file=private)
            commit = config.git('commit-tree', tree, '-p', before, '-F', '-', input=(message + '\n').encode())
            config.check()
            if config.git('rev-parse', 'HEAD') != before:
                raise CommitFailure('branch_changed')
            # Prepare the durable replacement before moving the branch, as Git does.
            with os.fdopen(os.dup(fd), 'wb') as target, private.open('rb') as source:
                shutil.copyfileobj(source, target)
                target.flush()
                os.fchmod(target.fileno(), mode)
                os.fsync(target.fileno())
            try:
                config.git('update-ref', '-m', 'commit: Aevora controlled TEST changes',
                           'refs/heads/test', commit, before)
                ref_written = True
            except Exception:
                # A timeout can lose the acknowledgement after update-ref succeeded.
                try:
                    ref_written = config.git('rev-parse', 'refs/heads/test') == commit
                except Exception:
                    ref_written = True  # Preserve recovery data when the outcome is unknown.
                if not ref_written and config.git('rev-parse', 'refs/heads/test') != before:
                    raise CommitFailure('branch_changed')
                raise
            os.replace(lock, index)
            published = True
            return commit
    except Exception as exc:
        if ref_written and not published:
            raise CommitFailure('outcome_unknown') from exc
        raise
    finally:
        os.close(fd)
        if not ref_written:
            lock.unlink()
