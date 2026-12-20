"""Minimal MCP Streamable HTTP client used by user-approved remote packages.

本模块只做远程 HTTPS，不出网以外的事。本地 stdio 形态由 `mcp_stdio.py`
承接（批 5）：它以 `aevora-runner` 身份经 `aevora-exec` 运行，`/opt`、
`/home`、`/root` 被遮蔽，读不到数据库。两者并存，不是把第三方代码放进
Aevora 自己的账号——原注释里「不启动本地进程」的结论只对本模块成立。
"""

from __future__ import annotations

import json
import ipaddress
import http.client
import ssl
import socket
from typing import Any
from urllib.parse import urlparse

from .errors import InvalidRequest, UpstreamFailure

PROTOCOL_VERSION = "2025-11-25"
SUPPORTED_FALLBACKS = {"2025-06-18", "2025-03-26"}
MAX_RESPONSE_BYTES = 1_000_000
MAX_TOOLS = 100
MAX_PAGES = 10


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """Connect to the validated DNS result while retaining hostname TLS checks."""

    def __init__(self, hostname: str, address: str, timeout: int):
        super().__init__(hostname, port=443, timeout=timeout, context=ssl.create_default_context())
        self._address = address

    def connect(self) -> None:
        sock = socket.create_connection((self._address, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def _decode_response(response, request_id: int | None) -> dict[str, Any] | None:
    content_type = response.headers.get_content_type().lower()
    if content_type == "text/event-stream":
        total = 0
        line = bytearray()
        data_lines: list[str] = []
        after_cr = False
        while True:
            # read1 consumes available bytes without waiting for EOF or a full buffer.
            chunk = response.read1(min(8192, MAX_RESPONSE_BYTES - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_RESPONSE_BYTES:
                raise UpstreamFailure("MCP 服务响应超过 1 MB 上限")
            for byte in chunk:
                if after_cr and byte == 10:
                    after_cr = False
                    continue
                after_cr = byte == 13
                if byte not in (10, 13):
                    line.append(byte)
                    continue
                text = line.decode("utf-8", errors="replace")
                line.clear()
                if text:
                    if text.startswith("data:"):
                        data = text[5:]
                        data_lines.append(data[1:] if data.startswith(" ") else data)
                    continue
                if not data_lines:
                    continue
                data = "\n".join(data_lines)
                data_lines.clear()
                try:
                    value = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if (isinstance(value, dict)
                        and (request_id is None or value.get("id") == request_id)
                        and ("result" in value or "error" in value)):
                    return value
        raise UpstreamFailure("MCP 事件流未返回对应请求的结果")
    body = response.read(MAX_RESPONSE_BYTES + 1)
    if len(body) > MAX_RESPONSE_BYTES:
        raise UpstreamFailure("MCP 服务响应超过 1 MB 上限")
    if content_type == "application/json":
        try:
            value = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise UpstreamFailure("MCP 服务返回了无效 JSON") from None
        return value if isinstance(value, dict) else None
    if not body and response.status in {202, 204}:
        return None
    raise UpstreamFailure("MCP 服务返回了不支持的响应类型")


class McpHttpSession:
    def __init__(self, endpoint: str, token: str = "", timeout_seconds: int = 20):
        self.endpoint = endpoint
        self.token = token
        self.timeout_seconds = timeout_seconds
        self.session_id = ""
        self.protocol_version = PROTOCOL_VERSION
        self._request_id = 0

    def _post(self, message: dict[str, Any], *, request_id: int | None) -> dict[str, Any] | None:
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "MCP-Protocol-Version": self.protocol_version,
            "User-Agent": "Aevora/0.1 MCP client",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if self.session_id:
            headers["MCP-Session-Id"] = self.session_id
        parsed = urlparse(self.endpoint)
        address = _resolve_public_host(parsed.hostname or "", parsed.port or 443)
        target = parsed.path or "/"
        if parsed.query:
            target += "?" + parsed.query
        connection = _PinnedHTTPSConnection(parsed.hostname or "", address, self.timeout_seconds)
        response = None
        try:
            connection.request(
                "POST", target,
                body=json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
                headers=headers,
            )
            response = connection.getresponse()
            if 300 <= response.status < 400:
                raise UpstreamFailure("MCP 服务重定向被拒绝", detail={"provider_status": response.status})
            if response.status >= 400:
                raise UpstreamFailure("MCP 请求失败", detail={"provider_status": response.status})
            response_session = response.headers.get("MCP-Session-Id")
            if response_session:
                self.session_id = response_session
            return _decode_response(response, request_id)
        except UpstreamFailure:
            raise
        except (http.client.HTTPException, TimeoutError, OSError) as exc:
            raise UpstreamFailure("无法连接 MCP 服务或请求超时") from exc
        finally:
            if response is not None:
                response.close()
            connection.close()

    def _rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._request_id += 1
        request_id = self._request_id
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        response = self._post(message, request_id=request_id)
        if not isinstance(response, dict) or response.get("id") != request_id:
            raise UpstreamFailure("MCP 服务未返回匹配的 JSON-RPC 响应")
        if isinstance(response.get("error"), dict):
            error = response["error"]
            raise UpstreamFailure("MCP 服务拒绝了请求", detail={"provider_code": error.get("code")})
        result = response.get("result")
        if not isinstance(result, dict):
            raise UpstreamFailure("MCP 服务返回了无效结果")
        return result

    def initialize(self) -> dict[str, Any]:
        result = self._rpc("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "Aevora", "version": "0.1.0"},
        })
        negotiated = result.get("protocolVersion")
        if negotiated not in {PROTOCOL_VERSION, *SUPPORTED_FALLBACKS}:
            raise UpstreamFailure("MCP 服务协商了不支持的协议版本")
        self.protocol_version = negotiated
        notification = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        self._post(notification, request_id=None)
        return result

    def list_tools(self) -> list[dict[str, Any]]:
        self.initialize()
        result: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(MAX_PAGES):
            params = {"cursor": cursor} if cursor else None
            page = self._rpc("tools/list", params)
            items = page.get("tools", [])
            if not isinstance(items, list):
                raise UpstreamFailure("MCP 工具列表格式无效")
            for item in items:
                if isinstance(item, dict) and _valid_tool(item):
                    result.append(item)
                    if len(result) >= MAX_TOOLS:
                        return result
            cursor = page.get("nextCursor")
            if not isinstance(cursor, str) or not cursor:
                return result
        return result

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.initialize()
        return self._rpc("tools/call", {"name": name, "arguments": arguments})


def _valid_tool(tool: dict[str, Any]) -> bool:
    name = tool.get("name")
    schema = tool.get("inputSchema")
    return (
        isinstance(name, str) and 1 <= len(name) <= 128
        and isinstance(schema, dict) and schema.get("type", "object") == "object"
    )


def list_remote_tools(endpoint: str, token: str = "") -> list[dict[str, Any]]:
    # Endpoint validation is also performed when a package is saved. Keep a
    # defensive scheme/credential check at the network boundary.
    parsed = urlparse(endpoint)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise InvalidRequest("远程 MCP 地址必须是 HTTPS，且不能包含账号或密码")
    return McpHttpSession(endpoint, token).list_tools()


def call_remote_tool(endpoint: str, token: str, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    parsed = urlparse(endpoint)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise InvalidRequest("远程 MCP 地址必须是 HTTPS，且不能包含账号或密码")
    return McpHttpSession(endpoint, token, timeout_seconds=30).call_tool(tool_name, arguments)


def _resolve_public_host(hostname: str, port: int) -> str:
    if port != 443 or hostname.lower() == "localhost" or hostname.lower().endswith(".local"):
        raise InvalidRequest("首版仅允许公网 HTTPS（443）上的 MCP 服务")
    try:
        addresses = {item[4][0] for item in socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)}
    except OSError:
        raise UpstreamFailure("无法解析 MCP 服务地址") from None
    if not addresses:
        raise InvalidRequest("MCP 服务地址没有可用的网络地址")
    parsed_addresses = []
    for address in addresses:
        parsed_address = ipaddress.ip_address(address.split("%", 1)[0])
        if not parsed_address.is_global:
            raise InvalidRequest("MCP 服务不得指向本机、内网或保留地址")
        parsed_addresses.append(str(parsed_address))
    return sorted(parsed_addresses)[0]
