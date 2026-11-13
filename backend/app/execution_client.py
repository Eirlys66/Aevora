"""Unprivileged client for the socket-activated, narrowly scoped execution broker."""
from __future__ import annotations

import json
import os
import socket
from typing import Any

from .errors import InvalidRequest

SOCKET_PATH = '/run/aevora-exec.sock'
MAX_REPLY_BYTES = 8 * 1024 * 1024


def request(payload: dict[str, Any], *, timeout: int) -> dict[str, Any]:
    path = os.environ.get('AEVORA_EXEC_SOCKET', SOCKET_PATH)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(timeout + 35)
        try:
            client.connect(path)
            client.sendall(json.dumps(payload, ensure_ascii=False).encode() + b'\n')
            client.shutdown(socket.SHUT_WR)
            data = bytearray()
            while True:
                chunk = client.recv(min(65536, MAX_REPLY_BYTES + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > MAX_REPLY_BYTES:
                    raise InvalidRequest('执行服务响应超过上限')
        except (OSError, TimeoutError) as exc:
            raise InvalidRequest('执行服务不可用；请检查 aevora-exec.socket 的安装与状态') from exc
    try:
        result = json.loads(data)
        if not isinstance(result, dict) or 'ok' not in result:
            raise ValueError('invalid response')
    except (ValueError, UnicodeError):
        raise InvalidRequest('执行服务未返回有效结果') from None
    return result
