#!/usr/bin/python3
"""Root-owned socket activation handler; never import code from the API checkout.

Only an authenticated API uid may request shell/stdio execution. All payloads
run through the fixed root-owned wrapper, as aevora-runner, never as root.
"""
from __future__ import annotations

import json
import os
import pwd
import re
import selectors
import shlex
import socket
import struct
import subprocess
import sys
import time
import uuid

WRAPPER = '/usr/local/bin/aevora-exec'
EXEC_ROOT = '/srv/aevora-env'
API_USER = 'aevora'
STDIO_BOOTSTRAP = '/usr/local/lib/aevora/stdio_exec.py'
MAX_REQUEST = 2 * 1024 * 1024
OUTPUT_CAP = 1024 * 1024
STDERR_CAP = 64 * 1024


def validate(data):
    if not isinstance(data, dict) or data.get('action') not in {'shell', 'stdio'}:
        raise ValueError('未知执行动作')
    env = data.get('env')
    if not isinstance(env, str) or not env.startswith(EXEC_ROOT + '/'):
        raise ValueError('执行目录越界')
    relative = env[len(EXEC_ROOT) + 1:].split('/')
    if len(relative) != 2 or any(not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', p) for p in relative):
        raise ValueError('执行目录标识无效')
    # Parents must be API-owned and not runner-writable. Installation and the
    # API create them this way; otherwise a root realpath check could be raced.
    owner = pwd.getpwnam(API_USER).pw_uid
    import stat
    parent = EXEC_ROOT
    for component in ['', relative[0], relative[1]]:
        if component:
            parent += '/' + component
        info = os.lstat(parent)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != owner:
            raise ValueError('执行目录权限未就绪，请运行安装检查')
        if parent != env and info.st_mode & 0o022:
            raise ValueError('执行目录父级不可由载荷改名')
    timeout = data.get('timeout', 300)
    if type(timeout) is not int or not 1 <= timeout <= 1800:
        raise ValueError('超时须为1到1800秒')
    cwd = data.get('cwd') or env
    if not isinstance(cwd, str) or os.path.commonpath([env, os.path.realpath(cwd)]) != env:
        raise ValueError('工作目录越界')
    if data['action'] == 'shell':
        command = data.get('command')
        if not isinstance(command, str) or not command.strip() or len(command) > 20000:
            raise ValueError('命令无效或过长')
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


def execute(data):
    env, cwd, timeout = validate(data)
    argv = [WRAPPER, '--task-id', uuid.uuid4().hex, '--env', env, '--cwd', cwd, '--timeout', str(timeout)]
    canary = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    canary.bind(('127.0.0.1', 0))
    canary.listen(1)
    argv += ['--probe-port', str(canary.getsockname()[1])]
    credential_fd = None
    if data['action'] == 'stdio':
        # PID 1 reads this fd via /proc while we wait. Values are never present
        # in argv, systemd's environment properties, or a shared request file.
        credential_fd = os.memfd_create('aevora-stdio', os.MFD_CLOEXEC)
        os.write(credential_fd, json.dumps({'manifest': data['manifest'], 'requests': data['requests']}, ensure_ascii=False).encode())
        argv += ['--credential', f'/proc/{os.getpid()}/fd/{credential_fd}', '--', '/usr/bin/python3 -I ' + shlex.quote(STDIO_BOOTSTRAP)]
    else:
        argv += ['--', data['command']]
    started = time.monotonic()
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env={'PATH':'/usr/sbin:/usr/bin:/sbin:/bin','LANG':'C.UTF-8'}, close_fds=True)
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
        return {'ok': rc == 0, 'exit_code': rc, 'timed_out': rc == 124,
                'duration_ms': int((time.monotonic() - started) * 1000),
                **{k: bytes(v).decode('utf-8',errors='replace') for k,v in output.items()},
                **{k+'_truncated':v for k,v in truncated.items()}}
    finally:
        canary.close()
        if credential_fd is not None:
            os.close(credential_fd)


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
