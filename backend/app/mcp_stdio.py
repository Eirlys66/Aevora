"""一次性 stdio MCP：原生参数与 JSON-RPC 经私密执行通道传递。

每次动作独立进程，不复用请求文件。数据库只保存 env_ref/env_keys；
配置值经 Unix socket、memfd、LoadCredential 进入该次低权限单元。
仅工具自身在隔离后取得所需环境变量；不进入启动命令或单元环境。
stdin 仍专用于 MCP 请求，工具列表仍只读取第一页，不新增模型确认。
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from .config import Settings
from .errors import InvalidRequest, UpstreamFailure
from .services import daily_executor

log = logging.getLogger("aevora.mcp_stdio")

PROTOCOL_VERSION = "2025-11-25"
CLIENT_NAME = "aevora"

DEFAULT_TIMEOUT = 60
MAX_TIMEOUT = 900
MAX_TOOLS = 100
MAX_REQUEST_BYTES = 200_000
MAX_RESPONSE_BYTES = 1_000_000
MAX_STDERR_CHARS = 4_000
MAX_ARGS = 64
MAX_ARG_CHARS = 2_000
MAX_ARGS_BYTES = 32_000
MAX_ENV_ITEMS = 32
MAX_ENV_VALUE_CHARS = 4_000

#: 命令必须是绝对路径。不给 `bash -c "…"` 留口子：参数逐项 quote 后再拼，
#: 且拼出来的字符串只由本模块产出，模型无法改写。
_COMMAND_RE = re.compile(r"^/[A-Za-z0-9_./+@-]{1,300}$")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_SCOPE_RE = re.compile(r"[^A-Za-z0-9_-]+")


# ---------------------------------------------------------------- manifest


def build_manifest(
    *, command: Any, args: Any = None, env: Any = None, timeout: Any = None,
) -> dict[str, Any]:
    """校验并规整 stdio 启动方式。存进 `runtime_manifest`，出网前再读出来。"""
    if not isinstance(command, str) or not _COMMAND_RE.fullmatch(command.strip()):
        raise InvalidRequest(
            "stdio 命令必须是绝对路径，且只含字母、数字与 _./+@-（不要写 bash -c）"
        )
    command = command.strip()

    if args is None:
        args = []
    if not isinstance(args, list) or len(args) > MAX_ARGS:
        raise InvalidRequest(f"命令参数必须是字符串数组，且不超过 {MAX_ARGS} 项")
    clean_args: list[str] = []
    total = 0
    for item in args:
        if not isinstance(item, str) or len(item) > MAX_ARG_CHARS:
            raise InvalidRequest(f"每个命令参数必须是不超过 {MAX_ARG_CHARS} 字符的字符串")
        total += len(item.encode("utf-8"))
        clean_args.append(item)
    if total > MAX_ARGS_BYTES:
        raise InvalidRequest(f"命令参数合计不得超过 {MAX_ARGS_BYTES} 字节")

    if env is None:
        env = {}
    if not isinstance(env, dict) or len(env) > MAX_ENV_ITEMS:
        raise InvalidRequest(f"环境变量必须是对象，且不超过 {MAX_ENV_ITEMS} 项")
    clean_env: dict[str, str] = {}
    for key, value in env.items():
        if not isinstance(key, str) or not _ENV_KEY_RE.fullmatch(key):
            raise InvalidRequest("环境变量名不合法")
        if key in {"HOME", "PATH", "PWD"}:
            raise InvalidRequest(f"{key} 由执行器接管，不能在工具包里覆盖")
        if not isinstance(value, str) or len(value) > MAX_ENV_VALUE_CHARS:
            raise InvalidRequest(f"环境变量 {key} 的值必须是不超过 {MAX_ENV_VALUE_CHARS} 字符的字符串")
        clean_env[key] = value

    if timeout is None:
        timeout = DEFAULT_TIMEOUT
    if type(timeout) is not int or not 1 <= timeout <= MAX_TIMEOUT:
        raise InvalidRequest(f"stdio 超时必须是 1 到 {MAX_TIMEOUT} 秒的整数")

    return {"command": command, "args": clean_args, "env": clean_env, "timeout": timeout}


def manifest_of(row: Any, *, settings: Settings | None = None) -> dict[str, Any]:
    """从库里的 `runtime_manifest` 还原启动方式；坏数据直接拒绝，不做兜底猜测。"""
    raw = row["runtime_manifest"] if not isinstance(row, dict) else row.get("runtime_manifest")
    if not isinstance(raw, str) or not raw.strip():
        raise InvalidRequest("这个 stdio 工具包缺少启动配置，请重新编辑保存一次")
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        raise InvalidRequest("stdio 启动配置已损坏，请重新编辑保存一次") from None
    if not isinstance(value, dict):
        raise InvalidRequest("stdio 启动配置格式不正确")
    env = value.get("env") or {}
    if value.get("env_ref"):
        if settings is None:
            raise InvalidRequest("stdio 凭据读取需要实例配置")
        from .services.tool_packages import _load_secret
        try:
            env = json.loads(_load_secret(settings, value["env_ref"]))
        except (ValueError, OSError):
            raise InvalidRequest("stdio 凭据不可读取；请检查备份或重新保存配置") from None
    return build_manifest(
        command=value.get("command"),
        args=value.get("args"),
        env=env,
        timeout=value.get("timeout"),
    )


def describe_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    """给前端看的最小信息：命令与参数可见，环境变量只给键名（值可能含凭据）。"""
    return {
        "command": manifest.get("command", ""),
        "args": list(manifest.get("args") or []),
        "env_keys": sorted(manifest.get("env_keys") or (manifest.get("env") or {}).keys()),
        "timeout": manifest.get("timeout", DEFAULT_TIMEOUT),
    }


# ---------------------------------------------------------------- 会话


def _initialize() -> list[dict[str, Any]]:
    return [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": CLIENT_NAME, "version": "1"},
            },
        },
        # notification 没有 id，服务器不该回；写进请求文件只是按协议顺序排队。
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
    ]


def list_tools(
    settings: Settings, persona_id: str, package_id: str, manifest: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """列一次目录。返回 (工具, 受限说明)。只取第一页，分页冲突见模块注释。"""
    responses = _run(
        settings, persona_id, package_id, manifest,
        _initialize() + [{"jsonrpc": "2.0", "id": 2, "method": "tools/list"}],
    )
    payload = _result_of(responses, 2)
    items = payload.get("tools")
    if not isinstance(items, list):
        raise UpstreamFailure("stdio MCP 返回的工具列表格式无效")

    tools: list[dict[str, Any]] = []
    restricted: list[dict[str, str]] = []
    for item in items:
        name = item.get("name") if isinstance(item, dict) else None
        label = name[:128] if isinstance(name, str) else ""
        if len(tools) >= MAX_TOOLS:
            restricted.append({"name": label, "reason": f"超出单包 {MAX_TOOLS} 个工具的上限"})
            continue
        if not isinstance(item, dict):
            restricted.append({"name": label, "reason": "工具描述不是对象"})
            continue
        tools.append(item)
    if payload.get("nextCursor"):
        restricted.append({
            "name": "",
            "reason": "stdio 一次性会话只读取第一页工具目录；其余工具需拆成独立包",
        })
    return tools, restricted


def call_tool(
    settings: Settings, persona_id: str, package_id: str,
    manifest: dict[str, Any], tool_name: str, arguments: dict[str, Any],
) -> dict[str, Any]:
    """调一次工具。一次进程一套握手，结果原样返回给治理层落账。"""
    if not isinstance(tool_name, str) or not tool_name:
        raise InvalidRequest("工具名不能为空")
    if not isinstance(arguments, dict):
        raise InvalidRequest("工具参数必须是 JSON 对象")
    responses = _run(
        settings, persona_id, package_id, manifest,
        _initialize() + [{
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        }],
    )
    payload = _result_of(responses, 2)
    content = payload.get("content")
    return {
        "content": content if isinstance(content, list) else [],
        "isError": bool(payload.get("isError")),
        "structuredContent": payload.get("structuredContent"),
    }


def _result_of(responses: list[dict[str, Any]], request_id: int) -> dict[str, Any]:
    for item in responses:
        if item.get("id") != request_id:
            continue
        error = item.get("error")
        if isinstance(error, dict):
            message = str(error.get("message") or "stdio MCP 返回错误")[:500]
            raise UpstreamFailure(f"stdio MCP 错误：{message}")
        result = item.get("result")
        return result if isinstance(result, dict) else {}
    raise UpstreamFailure("stdio MCP 没有返回对应请求的结果；进程可能提前退出")


def _run(
    settings: Settings, persona_id: str, package_id: str,
    manifest: dict[str, Any], requests: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """起一次进程、喂完请求、读回响应。所有失败都要有明确原因。"""
    body = "\n".join(json.dumps(item, ensure_ascii=False, separators=(",", ":")) for item in requests)
    if len(body.encode("utf-8")) > MAX_REQUEST_BYTES:
        raise InvalidRequest(f"stdio MCP 请求超过 {MAX_REQUEST_BYTES} 字节上限")

    scope = "tool-" + _SCOPE_RE.sub("-", package_id)[:48]
    env = daily_executor.ensure_environment(persona_id, scope)
    timeout = int(manifest.get("timeout") or DEFAULT_TIMEOUT)
    result = daily_executor.run_stdio(settings, env, manifest, body + "\n")
    if result.get("timed_out"):
        raise UpstreamFailure(f"stdio MCP 超过 {timeout} 秒未返回，进程已回收")

    stdout = str(result.get("stdout") or "")
    stderr = str(result.get("stderr") or "")
    responses = _parse(stdout)
    if not responses:
        detail = stderr.strip().replace("\n", " ")[:MAX_STDERR_CHARS]
        raise UpstreamFailure(
            "stdio MCP 没有产生有效响应"
            + (f"；stderr：{detail}" if detail else "；进程可能没有启动成功")
        )
    return responses



def _parse(stdout: str) -> list[dict[str, Any]]:
    """按行解析 NDJSON；截断产生的半行直接忽略，不让整批失败。"""
    responses: list[dict[str, Any]] = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            responses.append(value)
    return responses
