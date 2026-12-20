#!/usr/bin/python3
"""Root-owned socket activation handler; never import code from the API checkout.

Only an authenticated API uid may request shell/fs/stdio execution. All payloads
run through the fixed root-owned wrapper, as aevora-runner, never as root.

Path and allow-list policy lives in the wrapper (mount view) plus the sandbox
bootstrap; this process only enforces request shape and attachment provenance.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import pwd
import grp
import re
import selectors
import shlex
import shutil
import socket
import stat
import struct
import subprocess
import sys
import time
import uuid

WRAPPER = os.environ.get('AEVORA_EXEC_WRAPPER', '/usr/local/bin/aevora-exec')
EXEC_ROOT = os.environ.get('AEVORA_EXEC_ROOT', '/srv/aevora-env')
STDIO_BOOTSTRAP = os.environ.get('AEVORA_EXEC_STDIO', '/usr/local/lib/aevora/stdio_exec.py')
FS_BOOTSTRAP = os.environ.get('AEVORA_EXEC_FS', '/usr/local/lib/aevora/fs_exec.py')
RO_CONF = os.environ.get('AEVORA_RO_CONF', '/etc/aevora/exec-ro-mounts.conf')
#: stdio（第三方 MCP）不挂日常源码。profile 由 broker 按 action 决定，请求方
#: 没有任何字段能指定它；`/dev/null` 让 wrapper 读到空清单、只保留 tool-* 目录。
STDIO_RO_CONF = '/dev/null'
RUNNER_USER = os.environ.get('AEVORA_EXEC_USER', 'aevora-runner')
MEDIA_ROOT = os.path.realpath(
    os.environ.get('AEVORA_MEDIA_ROOT', '/opt/Aevora/data/daily/media'))
ATTACH_ROOT = '/mnt/aevora-attachments'
# The media tree is API-owned and may sit under a 0700 parent, so the sandbox
# user cannot necessarily reach the original file. Attachments are therefore
# staged as root-owned world-readable copies under /run (tmpfs, cleared on
# reboot); the original host file is never touched.
STAGE_ROOT = '/run/aevora-attach-stage'
STAGE_TTL = 3600
MAX_ATTACH_BYTES = 32 * 1024 * 1024
MAX_STAGE_BYTES = 128 * 1024 * 1024
API_USER = 'ubuntu'
ACTIONS = {'shell', 'fs', 'stdio', 'host'}
FS_OPS = {'read_file', 'write_file', 'edit_file', 'list_dir', 'glob', 'grep', 'view_image'}
MAX_REQUEST = 2 * 1024 * 1024
MAX_ATTACHMENTS = 20
OUTPUT_CAP = 1024 * 1024
STDERR_CAP = 64 * 1024
NAME_UNSAFE = re.compile(r'[^A-Za-z0-9._\u4e00-\u9fff -]+')

# --- 只读主机查询 ---------------------------------------------------------
# 不开放原始 /proc 进程表、D-Bus 与 journal 组：模型只能通过这五个固定查询
# 看宿主，服务与日志各自有一份白名单，写在 root 拥有的配置里。
INSPECT_CONF = os.environ.get('AEVORA_INSPECT_CONF', '/etc/aevora/inspect.conf')
INSPECT_OPS = {'overview', 'storage', 'processes', 'services', 'logs'}
INSPECT_TIMEOUT = 10
MAX_PROCESSES = 30
MAX_LOG_LINES = 50
MAX_LOG_LINE = 400
STORAGE_POINTS = ('/', '/opt', '/srv', '/var')
SYSTEMCTL = '/usr/bin/systemctl'
JOURNALCTL = '/usr/bin/journalctl'
SERVICE_PROPERTIES = ('Id', 'LoadState', 'ActiveState', 'SubState', 'MainPID',
                      'Result', 'ExecMainStartTimestamp', 'NRestarts',
                      'MemoryCurrent')
UNIT_NAME = re.compile(r'[A-Za-z0-9@._:-]{1,128}')
FIXED_ENV = {'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'LANG': 'C.UTF-8',
             'SYSTEMD_PAGER': '', 'SYSTEMD_COLORS': '0', 'TZ': 'UTC'}
#: 脱敏只降低误泄漏面，不替代白名单；顺序有意义：认证头整行抹掉，
#: 否则 `Authorization=Bearer xxx` 会只剩方案名、令牌原样留下。
#: JSON 日志里键值两端带引号（`{"api_key":"x"}`），普通 `\S+` 规则会停在
#: 引号前、把值原样留下，所以引号形态要单独一条并排在前面。
REDACTIONS = (
    (re.compile(r'(?i)\b(proxy[_-]?authorization|authorization)\b\s*[=:]\s*.*$'),
     r'\1=***'),
    (re.compile(r'(?i)\bbearer\s+[A-Za-z0-9._~+/-]{8,}=*'), 'bearer ***'),
    (re.compile(r'(?i)(["\']?(?:proxy[_-]?authorization|authorization|token|secret'
                r'|password|passwd|passphrase|api[_-]?key|access[_-]?key'
                r'|client[_-]?secret|private[_-]?key)["\']?\s*[=:]\s*)'
                r'("[^"\r\n]*"|\'[^\'\r\n]*\')'),
     r'\1"***"'),
    (re.compile(r'(?i)\b(token|secret|password|passwd|passphrase|api[_-]?key'
                r'|access[_-]?key|client[_-]?secret|private[_-]?key)\b\s*[=:]\s*\S+'),
     r'\1=***'),
    (re.compile(r'(?i)\b(?:https?|postgres(?:ql)?|mysql|redis)://[^\s/@:]+:[^\s/@]+@'),
     '***://***@'),
    (re.compile(r'(?i)\b[a-f0-9]{32,}\b'), '***'),
)


def _check_env(data):
    env = data.get('env')
    if not isinstance(env, str) or not env.startswith(EXEC_ROOT + '/'):
        raise ValueError('执行目录越界')
    relative = env[len(EXEC_ROOT) + 1:].split('/')
    if len(relative) != 2 or any(not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', p) for p in relative):
        raise ValueError('执行目录标识无效')
    # Parents must be API-owned and not runner-writable. Installation and the
    # API create them this way; otherwise a root realpath check could be raced.
    owner = pwd.getpwnam(API_USER).pw_uid
    parent = EXEC_ROOT
    for component in ['', relative[0], relative[1]]:
        if component:
            parent += '/' + component
        info = os.lstat(parent)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != owner:
            raise ValueError('执行目录权限未就绪，请运行安装检查')
        if parent != env and info.st_mode & 0o022:
            raise ValueError('执行目录父级不可由载荷改名')
    return env


def _safe_name(raw, fallback):
    name = os.path.basename(str(raw or '')).strip()
    name = NAME_UNSAFE.sub('_', name)[:96].strip('._') or fallback
    return name


def _stage_prune(now):
    """Drop staging copies older than the TTL; /run is RAM, so keep it small."""
    try:
        names = os.listdir(STAGE_ROOT)
    except OSError:
        return
    for name in names:
        path = os.path.join(STAGE_ROOT, name)
        try:
            if now - os.lstat(path).st_mtime < STAGE_TTL:
                continue
            shutil.rmtree(path, ignore_errors=True)
        except OSError:
            continue


def _stage_size():
    total = 0
    try:
        names = os.listdir(STAGE_ROOT)
    except OSError:
        return 0
    for name in names:
        directory = os.path.join(STAGE_ROOT, name)
        try:
            with os.scandir(directory) as handle:
                for entry in handle:
                    total += entry.stat(follow_symlinks=False).st_size
        except OSError:
            continue
    return total


def _stage_lock(key):
    """Cross-process lock for one staged asset.

    Two concurrent calls for the same attachment used to write the same
    ``<name>.part`` and then both rename it: one lost the race with
    ``FileNotFoundError`` and its attachment silently disappeared.
    """
    os.makedirs(STAGE_ROOT, exist_ok=True)
    fd = os.open(os.path.join(STAGE_ROOT, '.lock-' + key),
                 os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def _stage_published(directory, target, size):
    try:
        info = os.lstat(target)
    except OSError:
        return False
    if stat.S_ISREG(info.st_mode) and info.st_size == size:
        os.utime(directory, None)
        return True
    return False


def _stage_attachment(source, name, info):
    """Copy one validated attachment to a path the sandbox user can read.

    Returns ``None`` when the file is too large to stage; the caller then leaves
    it out of the view rather than failing an unrelated shell call.
    """
    key = hashlib.sha256(
        ('%s\0%s\0%d\0%d' % (source, name, info.st_size,
                             int(info.st_mtime))).encode('utf-8')).hexdigest()[:32]
    directory = os.path.join(STAGE_ROOT, key)
    target = os.path.join(directory, name)
    if _stage_published(directory, target, info.st_size):
        return target
    if info.st_size > MAX_ATTACH_BYTES:
        return None
    os.makedirs(directory, exist_ok=True)
    # 服务以 UMask=0077 运行，目录会建成 0700；沙箱用户需要能穿过去读副本。
    for path, mode in {directory: 0o755, STAGE_ROOT: 0o755}.items():
        try:
            os.chmod(path, mode)
        except OSError:
            pass
    lock = _stage_lock(key)
    try:
        # 另一个进程可能已经发布完成，锁内再确认一次，避免重复复制。
        if _stage_published(directory, target, info.st_size):
            return target
        if _stage_size() + info.st_size > MAX_STAGE_BYTES:
            return None
        tmp = os.path.join(directory, '.%s.%s.part' % (key[:8], uuid.uuid4().hex))
        try:
            with open(source, 'rb') as src, open(tmp, 'wb') as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
            os.chmod(tmp, 0o444)
            os.replace(tmp, target)
        finally:
            if os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
        return target
    finally:
        os.close(lock)


def attachment_map(data):
    """Validate every attachment; return ("source<TAB>sandbox path" lines, warnings).

    The API performs ownership checks; here we only prove the source really is a
    regular file under the media root, so a compromised caller cannot mount an
    arbitrary host path read-only into the sandbox. The sandbox then mounts a
    staged copy, never the media tree itself.

    Anything that cannot be exposed is reported as a structured warning instead
    of being dropped silently, while unrelated calls still go through.
    """
    items = data.get('attachments') or []
    if not isinstance(items, list) or len(items) > MAX_ATTACHMENTS:
        raise ValueError('附件清单无效')
    lines = []
    warnings = []
    _stage_prune(time.time())
    for item in items:
        if not isinstance(item, dict):
            raise ValueError('附件条目无效')
        asset_id = item.get('asset_id')
        relpath = item.get('relpath')
        if not isinstance(asset_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', asset_id):
            raise ValueError('附件标识无效')
        if not isinstance(relpath, str) or not relpath or '\0' in relpath:
            raise ValueError('附件路径无效')
        source = os.path.realpath(os.path.join(MEDIA_ROOT, relpath))
        if not source.startswith(MEDIA_ROOT + os.sep):
            raise ValueError('附件路径越界')
        try:
            info = os.lstat(source)
        except OSError:
            warnings.append({'asset_id': asset_id, 'reason': '源文件不可用'})
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_uid not in {
                0, pwd.getpwnam(API_USER).pw_uid}:
            warnings.append({'asset_id': asset_id, 'reason': '源文件类型或属主不符'})
            continue
        dest = '%s/%s/%s' % (ATTACH_ROOT, asset_id, _safe_name(item.get('name'), 'file'))
        try:
            staged = _stage_attachment(source, dest.rsplit('/', 1)[-1], info)
        except OSError as exc:
            sys.stderr.write('aevora-exec-broker: 附件暂存失败 %s: %s\n' % (source, exc))
            warnings.append({'asset_id': asset_id, 'reason': '暂存失败'})
            continue
        if staged is None:
            sys.stderr.write('aevora-exec-broker: 附件过大或暂存空间不足，已跳过 %s\n' % source)
            warnings.append({'asset_id': asset_id, 'reason': '文件过大或暂存空间不足'})
            continue
        lines.append(staged + '\t' + dest)
    return lines, warnings


def validate(data):
    if not isinstance(data, dict) or data.get('action') not in ACTIONS:
        raise ValueError('未知执行动作')
    env = _check_env(data)
    timeout = data.get('timeout', 300)
    if type(timeout) is not int or not 1 <= timeout <= 1800:
        raise ValueError('超时须为1到1800秒')
    cwd = data.get('cwd') or env
    if not isinstance(cwd, str) or os.path.commonpath([env, os.path.realpath(cwd)]) != env:
        raise ValueError('工作目录越界')
    action = data['action']
    if action == 'shell':
        command = data.get('command')
        if not isinstance(command, str) or not command.strip() or len(command) > 20000:
            raise ValueError('命令无效或过长')
        ro_subs = data.get('ro_subpaths')
        if ro_subs is not None:
            if not isinstance(ro_subs, list) or len(ro_subs) > 8:
                raise ValueError('只读子路径参数无效')
            for sub in ro_subs:
                if not isinstance(sub, str) or not re.fullmatch(r'[A-Za-z0-9._-]{1,64}', sub) or sub in {'.', '..'}:
                    raise ValueError('只读子路径名称非法')
    elif action == 'fs':
        op = data.get('op')
        if op not in FS_OPS:
            raise ValueError('未知文件操作')
        args = data.get('args')
        if not isinstance(args, dict):
            raise ValueError('文件操作参数无效')
        encoded = len(json.dumps(args, ensure_ascii=False).encode())
        if encoded > MAX_REQUEST - 4096:
            raise ValueError('文件操作参数过大')
    elif action == 'host':
        if data.get('op') not in INSPECT_OPS:
            raise ValueError('未知的只读查询')
        args = data.get('args')
        if args is None:
            args = {}
        if not isinstance(args, dict):
            raise ValueError('查询参数无效')
    else:
        manifest = data.get('manifest')
        if not isinstance(manifest, dict):
            raise ValueError('stdio启动配置无效')
        command = manifest.get('command')
        if not isinstance(command, str) or not re.fullmatch(r'/[A-Za-z0-9_./+@-]{1,300}', command):
            raise ValueError('stdio命令无效')
        args = manifest.get('args', [])
        env_vars = manifest.get('env', {})
        if not isinstance(args, list) or len(args) > 64 or any(not isinstance(a, str) or len(a) > 2000 or '\0' in a for a in args):
            raise ValueError('stdio参数无效')
        if not isinstance(env_vars, dict) or len(env_vars) > 32:
            raise ValueError('stdio环境配置无效')
        for key, value in env_vars.items():
            if not isinstance(key, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,63}', key) or key in {'HOME','PATH','PWD'}:
                raise ValueError('stdio环境变量名无效')
            if not isinstance(value, str) or len(value) > 4000 or '\0' in value:
                raise ValueError('stdio环境变量值无效')
        body = data.get('requests')
        if not isinstance(body, str) or len(body.encode()) > 200000:
            raise ValueError('stdio请求过大')
    return env, cwd, timeout


def _attach_file(lines):
    """Write the attachment map to a scratch file readable by the sandbox user.

    The list only carries host paths and sandbox targets, so group-readable to
    aevora-runner is enough; nobody else on the host needs it.
    """
    if not lines:
        return None
    path = '/run/aevora-attach-%s.map' % uuid.uuid4().hex
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640)
    with os.fdopen(fd, 'w', encoding='utf-8') as handle:
        handle.write('\n'.join(lines) + '\n')
    try:
        gid = grp.getgrnam(RUNNER_USER).gr_gid
        os.chown(path, -1, gid)
        os.chmod(path, 0o640)
    except (KeyError, OSError):
        pass
    return path


def _read_text(path, limit=1 << 20):
    with open(path, 'rb') as handle:
        return handle.read(limit).decode('utf-8', 'replace')


def inspect_lists():
    """Two independent whitelists: which units may be described, which may be read.

    The file is root-owned and only root edits it; anything else is ignored so a
    compromised deployment user cannot widen the set.
    """
    services, logs = set(), set()
    try:
        info = os.stat(INSPECT_CONF)
    except OSError:
        return services, logs
    if info.st_uid != 0 or info.st_mode & 0o022:
        return services, logs
    try:
        text = _read_text(INSPECT_CONF)
    except OSError:
        return services, logs
    for line in text.splitlines():
        line = line.split('#', 1)[0].strip()
        if not line:
            continue
        kind, _, unit = line.partition(' ')
        unit = unit.strip()
        if not UNIT_NAME.fullmatch(unit):
            continue
        if kind == 'service':
            services.add(unit)
        elif kind == 'log':
            logs.add(unit)
    return services, logs


def _run_fixed(argv):
    """Run a fixed absolute tool with no shell, bounded time and no caller env."""
    proc = subprocess.run(
        argv, stdin=subprocess.DEVNULL, capture_output=True,
        timeout=INSPECT_TIMEOUT, env=FIXED_ENV, close_fds=True)
    return proc.stdout.decode('utf-8', 'replace')


def redact(line):
    for pattern, replacement in REDACTIONS:
        line = pattern.sub(replacement, line)
    return line[:MAX_LOG_LINE]


def _overview():
    load1, load5, load15 = os.getloadavg()
    memory = {}
    for line in _read_text('/proc/meminfo').splitlines():
        key, _, rest = line.partition(':')
        parts = rest.split()
        if parts and parts[0].isdigit():
            memory[key] = int(parts[0]) * 1024
    uptime = 0.0
    try:
        uptime = float(_read_text('/proc/uptime').split()[0])
    except (OSError, ValueError, IndexError):
        pass
    total = memory.get('MemTotal', 0)
    available = memory.get('MemAvailable', memory.get('MemFree', 0))
    return {'ok': True, 'query': 'overview', 'cpu_count': os.cpu_count(),
            'load': {'1m': round(load1, 2), '5m': round(load5, 2),
                     '15m': round(load15, 2)},
            'memory_bytes': {'total': total, 'available': available,
                             'used': max(0, total - available)},
            'uptime_seconds': int(uptime)}


def _storage():
    mounts = []
    for point in STORAGE_POINTS:
        try:
            st = os.statvfs(point)
        except OSError:
            continue
        total = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        used = total - st.f_bfree * st.f_frsize
        mounts.append({'path': point, 'total_bytes': total, 'used_bytes': used,
                       'free_bytes': free,
                       'percent': int(round(used * 100 / total)) if total else 0})
    return {'ok': True, 'query': 'storage', 'mounts': mounts}


def _processes(limit):
    """Only pid/comm/cpu/memory, sorted by load; argv and environment stay hidden."""
    try:
        total_kb = 0
        for line in _read_text('/proc/meminfo').splitlines():
            if line.startswith('MemTotal:'):
                total_kb = int(line.split()[1])
                break
        uptime = float(_read_text('/proc/uptime').split()[0]) or 1.0
    except (OSError, ValueError, IndexError):
        total_kb, uptime = 0, 1.0
    ticks = os.sysconf('SC_CLK_TCK') or 100
    page = os.sysconf('SC_PAGE_SIZE') or 4096
    rows = []
    for name in os.listdir('/proc'):
        if not name.isdigit():
            continue
        try:
            raw = _read_text('/proc/%s/stat' % name, 8192)
            comm = _read_text('/proc/%s/comm' % name, 256).strip()
        except OSError:
            continue
        fields = raw[raw.rfind(')') + 2:].split()
        if len(fields) < 22:
            continue
        try:
            cpu_ticks = int(fields[11]) + int(fields[12])
            started = int(fields[19]) / ticks
            rss_kb = int(fields[21]) * page // 1024
        except ValueError:
            continue
        # 除以进程自身已运行时间，而不是宿主 uptime：新进程刚启动时 CPU 时间
        # 集中在很短的时间里，用 uptime 当分母会把它算成几乎不占 CPU。
        elapsed = max(uptime - started, 0.01)
        cpu_percent = round(min(cpu_ticks / ticks / elapsed * 100,
                                100.0 * (os.cpu_count() or 1)), 1)
        rows.append({
            'pid': int(name), 'comm': comm[:64],
            'cpu_percent': cpu_percent,
            'memory_percent': round(rss_kb * 100 / total_kb, 1) if total_kb else 0.0,
        })
    rows.sort(key=lambda item: (item['cpu_percent'], item['memory_percent']),
              reverse=True)
    return {'ok': True, 'query': 'processes', 'processes': rows[:limit],
            'total': len(rows)}


def _services(units):
    described = []
    for unit in sorted(units):
        try:
            text = _run_fixed([SYSTEMCTL, 'show', '--no-pager', '-p',
                               ','.join(SERVICE_PROPERTIES), unit])
        except (OSError, subprocess.SubprocessError):
            described.append({'Id': unit, 'error': '查询失败'})
            continue
        props = {}
        for line in text.splitlines():
            key, _, value = line.partition('=')
            if key:
                props[key] = value
        described.append({key: props.get(key, '') for key in SERVICE_PROPERTIES})
    return {'ok': True, 'query': 'services', 'services': described}


def _logs(unit, lines):
    argv = [JOURNALCTL, '-u', unit, '--no-pager', '-n', str(lines),
            '-o', 'short-iso', '--utc']
    try:
        text = _run_fixed(argv)
    except subprocess.TimeoutExpired:
        raise ValueError('日志查询超时') from None
    except OSError:
        raise ValueError('日志查询不可用') from None
    entries = [redact(line) for line in text.splitlines()]
    return {'ok': True, 'query': 'logs', 'unit': unit, 'lines': entries}


def host_query(op, args):
    """Fixed read-only host introspection; never touches the sandbox or a shell."""
    services, logs = inspect_lists()
    if op == 'overview':
        return _overview()
    if op == 'storage':
        return _storage()
    if op == 'processes':
        return _processes(max(1, min(int(args.get('limit') or 15), MAX_PROCESSES)))
    if op == 'services':
        unit = args.get('unit')
        if unit is not None:
            if not isinstance(unit, str) or unit not in services:
                raise ValueError('该服务不在只读查询白名单内')
            return _services({unit})
        if not services:
            raise ValueError('未配置服务状态白名单')
        return _services(services)
    if op == 'logs':
        unit = args.get('unit')
        if not isinstance(unit, str) or unit not in logs:
            raise ValueError('该服务不在日志读取白名单内')
        lines = max(1, min(int(args.get('lines') or 20), MAX_LOG_LINES))
        return _logs(unit, lines)
    raise ValueError('未知的只读查询')


def execute(data):
    env, cwd, timeout = validate(data)
    action = data['action']
    if action == 'host':
        # 只读查询不碰沙箱：broker 自己以 root 读宿主的固定切片，
        # 不启动 shell、不挂载、不接触 API 进程。
        try:
            return host_query(data['op'], data.get('args') or {})
        except ValueError as exc:
            return {'ok': False, 'error': str(exc)}
        except (OSError, subprocess.SubprocessError):
            return {'ok': False, 'error': '主机状态查询未完成'}
    # 权限 profile 由动作决定：stdio 是第三方 MCP，只给 tool-* 目录，不挂日常
    # 源码；shell 与 fs 才拿源码白名单。请求方无法指定 profile。
    ro_conf = STDIO_RO_CONF if action == 'stdio' else RO_CONF
    argv = [WRAPPER, '--task-id', uuid.uuid4().hex, '--env', env, '--cwd', cwd,
            '--timeout', str(timeout), '--ro-conf', ro_conf]
    if action == 'shell':
        for sub in (data.get('ro_subpaths') or []):
            argv += ['--ro-subpath', sub]
    canary = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    canary.bind(('127.0.0.1', 0))
    canary.listen(1)
    argv += ['--probe-port', str(canary.getsockname()[1])]
    credential_fd = None
    attach_path = None
    attach_warnings = []
    try:
        lines, attach_warnings = attachment_map(data)
        attach_path = _attach_file(lines)
        if attach_path:
            argv += ['--attachments', attach_path]
        if action == 'stdio':
            # PID 1 reads this fd via /proc while we wait. Values are never present
            # in argv, systemd's environment properties, or a shared request file.
            credential_fd = os.memfd_create('aevora-stdio', os.MFD_CLOEXEC)
            os.write(credential_fd, json.dumps(
                {'manifest': data['manifest'], 'requests': data['requests']},
                ensure_ascii=False).encode())
            argv += ['--credential', f'/proc/{os.getpid()}/fd/{credential_fd}',
                     '--credential-name', 'stdio',
                     '--', '/usr/bin/python3 -I ' + shlex.quote(STDIO_BOOTSTRAP)]
        elif action == 'fs':
            credential_fd = os.memfd_create('aevora-fs', os.MFD_CLOEXEC)
            os.write(credential_fd, json.dumps(
                {'op': data['op'], 'args': data['args']}, ensure_ascii=False).encode())
            argv += ['--credential', f'/proc/{os.getpid()}/fd/{credential_fd}',
                     '--credential-name', 'fs',
                     '--', '/usr/bin/python3 -I ' + shlex.quote(FS_BOOTSTRAP)]
        else:
            argv += ['--', data['command']]
        started = time.monotonic()
        # The wrapper reads its executor root from the environment; the broker's
        # own environment is the only place that value is authoritative.
        child_env = {'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'LANG': 'C.UTF-8',
                     'AEVORA_EXEC_ROOT': EXEC_ROOT}
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env=child_env, close_fds=True)
        output = {'stdout': bytearray(), 'stderr': bytearray()}
        truncated = {'stdout': False, 'stderr': False}
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ, 'stdout')
            selector.register(proc.stderr, selectors.EVENT_READ, 'stderr')
            while selector.get_map():
                for key, _ in selector.select(timeout=1):
                    chunk = os.read(key.fileobj.fileno(), 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        key.fileobj.close()
                        continue
                    name = key.data
                    cap = OUTPUT_CAP if name == 'stdout' else STDERR_CAP
                    room = cap - len(output[name])
                    output[name].extend(chunk[:max(0, room)])
                    truncated[name] |= len(chunk) > room
        rc = proc.wait()
        result = {'ok': rc == 0, 'exit_code': rc, 'timed_out': rc == 124,
                  'duration_ms': int((time.monotonic() - started) * 1000),
                  **{k: bytes(v).decode('utf-8',errors='replace') for k,v in output.items()},
                  **{k+'_truncated':v for k,v in truncated.items()}}
        parsed = _fs_result(result, rc) if action == 'fs' else result
        if attach_warnings:
            # 附件不可用不该阻断无关调用，但也不能静默：给调用方一份结构化说明。
            parsed['attachment_warnings'] = attach_warnings
        return parsed
    finally:
        canary.close()
        if credential_fd is not None:
            os.close(credential_fd)
        if attach_path:
            try:
                os.unlink(attach_path)
            except OSError:
                pass


def _fs_result(result, rc):
    """File operations answer with their own JSON document, not raw stdio."""
    try:
        parsed = json.loads(result['stdout']) if result['stdout'] else None
    except ValueError:
        parsed = None
    if not isinstance(parsed, dict):
        parsed = {'ok': False,
                  'error': '文件操作未返回有效结果（exit=%s）' % rc}
    parsed.setdefault('ok', False)
    if not parsed['ok'] and not parsed.get('error'):
        parsed['error'] = '文件操作未完成'
    if result.get('timed_out'):
        parsed = {'ok': False, 'error': '文件操作超时'}
    return parsed


def main():
    with socket.socket(fileno=os.dup(0)) as channel:
        _, uid, _ = struct.unpack('3i',channel.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
        if uid not in {0,pwd.getpwnam(API_USER).pw_uid}:
            raise PermissionError('执行服务拒绝当前身份')
        raw = sys.stdin.buffer.read(MAX_REQUEST + 1)
        try:
            if len(raw) > MAX_REQUEST:
                raise ValueError('执行请求过大')
            result = execute(json.loads(raw))
        except Exception:
            # Do not echo submitted data or exception text containing secrets.
            result = {'ok':False,'exit_code':69,'stdout':'','stderr':'执行服务拒绝请求或主机隔离未就绪','timed_out':False}
        sys.stdout.write(json.dumps(result,ensure_ascii=False))


if __name__ == '__main__':
    main()
