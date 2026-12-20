"""内置执行器：九工具的访问边界与人格持久工作区。

八个执行类工具全部经受限 Unix socket 交给固定 aevora-runner：独立进程与挂载
视图、资源限额、宿主回环防火墙及上游 DNS。API 进程不再以自己身份直接读写宿主
文件，`NoNewPrivileges` 保持不变。第九个 `inspect_host_status` 是只读主机查询：
由 root broker 直接回答负载／磁盘／进程名／白名单服务状态与脱敏日志，既不进沙箱
也不参与挂载，模型始终看不到原始 `/proc` 全表、D-Bus 与 journal 组。

沙箱内的挂载视图由 wrapper 建立：`/opt` 先被 tmpfs 遮蔽，再按 root 拥有的
只读白名单回挂指定源码与文档目录（`/etc/aevora/exec-ro-mounts.conf`）；
`/home`、`/root`、`/run` 遮蔽，`/srv/aevora-env` 只回挂当前人格工作区；
本会话已发出的附件按资源 ID 挂到 `/mnt/aevora-attachments/<asset_id>/<文件名>`
只读。写入只发生在工作区，源码与附件永远只读。

八工具都在人格级工作区 `<执行根>/<persona_id>/workspace` 里工作：同一人格换
会话仍是同一份文件与 `.venv`，删聊天窗口不删工作区；旧版本按会话建的目录原样
保留、不自动合并。stdio 另走 `<persona>/tool-<pkg>`（`ensure_mcp_environment`），
与工作区互不可见，也看不到任何只读源码。

根／人格目录由 API 所有、2750；工作区 2770、旧会话目录 2770。目录权限只决定
本机读写边界，不同会话之间不再有目录隔离——同人格共用工作区是有意的。
"""

from __future__ import annotations

from ..clock import iso_utc

import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..config import Settings
from ..db import connect, tx
from ..errors import InvalidRequest
from ..safe_files import Directory, open_directory
from ..execution_client import request as _broker_request

log = logging.getLogger("aevora.daily_executor")

#: 内置包标识。改这个值等于让已登记的工具全部失联，不要改。
BUILTIN_PACKAGE_ID = "pkg_builtin_exec"
BUILTIN_PACKAGE_NAME = "内置执行器"

#: 执行身份与宿主路径。测试通过环境变量替换，不在代码里写死绝对路径。
RUNNER_USER = os.environ.get("AEVORA_EXEC_USER", "aevora-runner")
ENV_ROOT = Path(os.environ.get("AEVORA_EXEC_ROOT", "/srv/aevora-env"))

#: 人格级持久工作区目录名。改它等于让所有人格的既有文件失联，不要改。
WORKSPACE_NAME = "workspace"

#: 单次结果注入上限与文档一致（20000 字符），截断仍由 daily 侧的结构化函数处理。
MAX_OUTPUT_CHARS = 20_000
MAX_READ_CHARS = 40_000
MAX_WRITE_BYTES = 2_000_000
MAX_ARGUMENT_BYTES = 64 * 1024
MAX_GLOB_RESULTS = 500
MAX_GREP_RESULTS = 200
MAX_GREP_FILE_BYTES = 2_000_000
DEFAULT_TIMEOUT = 300
MAX_TIMEOUT = 1800
#: 文件操作单次上限。它们只做一次定位与一次读写，不需要 shell 那么长。
FS_TIMEOUT = 120
#: 只读主机查询：broker 直接读宿主固定切片，通常几十毫秒内返回。
HOST_TIMEOUT = 30
MAX_COMMAND_CHARS = 20_000

#: 执行器工具名。`run_shell` 之外的 7 个在环境目录内免审（docs/36 §3.3）；
#: `inspect_host_status` 是只读主机查询，同样免审，但归入按需工具组。run_shell 是否需确认由 daily_tool_loop.shell_requires_approval 判定。
EXEC_TOOL_NAMES = (
    "run_shell", "read_file", "write_file", "edit_file",
    "list_dir", "glob", "grep", "view_image", "inspect_host_status",
)
SHELL_TOOL = "run_shell"
INSPECT_TOOL = "inspect_host_status"
INSPECT_QUERIES = ("overview", "storage", "processes", "services", "logs")

_TEXT_SUFFIXES = frozenset({
    ".txt", ".md", ".markdown", ".py", ".js", ".ts", ".tsx", ".jsx", ".json",
    ".jsonl", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".csv", ".tsv",
    ".html", ".htm", ".css", ".scss", ".sh", ".bash", ".zsh", ".sql", ".go",
    ".rs", ".java", ".kt", ".c", ".h", ".cpp", ".hpp", ".rb", ".php", ".lua",
    ".xml", ".svg", ".log", ".env", ".gitignore", ".dockerfile",
})


def enabled(settings: Settings | None = None) -> bool:
    """执行器总开关。默认关闭——代码上线不等于能力上线。"""
    raw = os.environ.get("AEVORA_EXEC_ENABLED", "")
    if not raw:
        extra = getattr(settings, "exec_enabled", None) if settings is not None else None
        return bool(extra)
    return raw.strip().lower() in {"1", "true", "yes", "on"}


# ---------------------------------------------------------------------------
# 工具声明：模型见到的 Schema 与本地校验用的是同一份
# ---------------------------------------------------------------------------

_SCHEMAS: dict[str, dict[str, Any]] = {
    "run_shell": {
        "type": "object",
        "properties": {
            "command": {"type": "string", "minLength": 1, "maxLength": MAX_COMMAND_CHARS,
                        "description": "要执行的 shell 命令。工作目录默认是执行环境根目录。"},
            "cwd": {"type": "string", "description": "相对执行环境的工作目录，越界会被拒绝。"},
            "timeout": {"type": "integer", "minimum": 1, "maximum": MAX_TIMEOUT,
                        "description": "超时秒数，默认 300，最长 1800。超时会回收整个进程树。"},
        },
        "required": ["command"],
        "additionalProperties": False,
    },
    "read_file": {
        "type": "object",
        "properties": {
            "path": {"type": "string", "minLength": 1},
            "offset": {"type": "integer", "minimum": 0, "description": "起始行号，从 0 开始。"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 2000,
                      "description": "最多读取的行数，默认 400。"},
        },
        "required": ["path"],
        "additionalProperties": False,
    },
    "write_file": {
        "type": "object",
        "properties": {
            "path": {"type": "string", "minLength": 1},
            "content": {"type": "string", "maxLength": MAX_WRITE_BYTES},
        },
        "required": ["path", "content"],
        "additionalProperties": False,
    },
    "edit_file": {
        "type": "object",
        "properties": {
            "path": {"type": "string", "minLength": 1},
            "old": {"type": "string", "minLength": 1, "description": "必须在文件中唯一出现。"},
            "new": {"type": "string"},
        },
        "required": ["path", "old", "new"],
        "additionalProperties": False,
    },
    "list_dir": {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "默认环境根目录。"},
        },
        "additionalProperties": False,
    },
    "glob": {
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "minLength": 1, "description": "如 **/*.py"},
            "path": {"type": "string", "description": "搜索起点，默认环境根目录。"},
        },
        "required": ["pattern"],
        "additionalProperties": False,
    },
    "grep": {
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "minLength": 1, "description": "正则表达式。"},
            "path": {"type": "string", "description": "文件或目录，默认环境根目录。"},
            "ignore_case": {"type": "boolean"},
            "max_results": {"type": "integer", "minimum": 1, "maximum": MAX_GREP_RESULTS},
        },
        "required": ["pattern"],
        "additionalProperties": False,
    },
    "view_image": {
        "type": "object",
        "properties": {
            "path": {"type": "string", "minLength": 1},
        },
        "required": ["path"],
        "additionalProperties": False,
    },
    "inspect_host_status": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "enum": list(INSPECT_QUERIES),
                      "description": "overview=负载与内存；storage=磁盘；"
                                     "processes=进程名与占用；services=白名单服务状态；"
                                     "logs=白名单服务日志（脱敏）。"},
            "unit": {"type": "string", "maxLength": 128,
                     "description": "services/logs 指定服务名，必须在只读白名单内。"},
            "lines": {"type": "integer", "minimum": 1, "maximum": 50,
                      "description": "logs 返回行数，默认 20。"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 30,
                      "description": "processes 返回条数，默认 15。"},
        },
        "required": ["query"],
        "additionalProperties": False,
    },
}

_DESCRIPTIONS = {
    "run_shell": "在执行环境里跑 shell 命令。在隔离工作区内执行，默认免确认；若开启 run_shell 审批配置，则每次需要用户单次确认。输出会截断到 20000 字符。",
    "read_file": "读取执行环境内的文本文件，返回带行号的内容。",
    "write_file": "覆盖写入执行环境内的文件。相对路径以环境根目录为基准。",
    "edit_file": "把文件里唯一出现的一段文本替换掉，返回替换前后的差异摘要。",
    "list_dir": "列出执行环境内某个目录的条目。",
    "glob": "按通配模式在执行环境内查找文件（支持 ** 递归）。",
    "grep": "在执行环境内按正则搜索文本文件内容。",
    "view_image": "查看执行环境内的图片文件：视觉模型受控接收图片内容，非视觉模型返回尺寸与格式并明示未做视觉检查。",
    "inspect_host_status": (
        "只读查询这台机器：负载与内存、磁盘占用、进程名与占用、白名单服务的状态"
        "与脱敏日志。看不到命令行参数与环境变量，也不能启停任何服务。"),
}


def tool_definitions() -> list[dict[str, Any]]:
    """给模型的原生 tools 数组条目。顺序固定，便于测试与预算估算。"""
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": _DESCRIPTIONS[name],
                "parameters": _SCHEMAS[name],
            },
        }
        for name in EXEC_TOOL_NAMES
    ]


def schema_of(name: str) -> dict[str, Any]:
    return _SCHEMAS[name]


# ---------------------------------------------------------------------------
# 环境目录
# ---------------------------------------------------------------------------

def _identifier(value: Any, label: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
        raise InvalidRequest(f"执行环境标识不合法：{label}")
    return value


def workspace_path(persona_id: str) -> Path:
    """人格工作区路径。纯函数、不查库：换会话仍是同一目录。

    不落表是刻意的——路径本身是纯函数，落表只会多一处可能与磁盘不一致的状态。
    """
    return ENV_ROOT / _identifier(persona_id, "persona_id") / WORKSPACE_NAME


def mcp_environment_path(persona_id: str, package_id: str) -> Path:
    """第三方 stdio 包的独立目录，与工作区互不可见。

    包标识沿用既有做法按白名单字符清洗而不是拒绝：库里的 `tp_…`／`pkg_…`
    已经合规，清洗只为让外部导入的历史标识也能落到单段目录名上。
    """
    if not isinstance(package_id, str) or not package_id:
        raise InvalidRequest("执行环境标识不合法：package_id")
    scope = "tool-" + re.sub(r"[^A-Za-z0-9_-]+", "-", package_id)[:48]
    return ENV_ROOT / _identifier(persona_id, "persona_id") / scope


def _ensure_directory(path: Path, mode: int) -> Path:
    """按固定权限创建目录：根与人格目录 2750 属 runner 组，末级目录用给定权限。"""
    import grp
    try:
        for directory in (ENV_ROOT, path.parent):
            fd = open_directory(directory, create=True)
            try:
                if os.fstat(fd).st_uid == os.getuid():
                    try:
                        gid = grp.getgrnam(RUNNER_USER).gr_gid
                        if gid in os.getgroups():
                            os.fchown(fd, -1, gid)
                    except KeyError:
                        pass
                    os.fchmod(fd, 0o2750)
            finally:
                os.close(fd)
        fd = open_directory(path, create=True)
        try:
            os.fchmod(fd, mode)
        finally:
            os.close(fd)
    except OSError as exc:
        raise InvalidRequest("执行环境目录不可用或包含不安全的链接") from exc
    return path


def ensure_persona_workspace(persona_id: str) -> Path:
    """创建并返回人格工作区（2770 + setgid）。删聊天窗口不会删它。"""
    return _ensure_directory(workspace_path(persona_id), 0o2770)


def ensure_mcp_environment(persona_id: str, package_id: str) -> Path:
    """创建并返回 stdio 包目录；权限语义与工作区一致，但路径互不包含。"""
    return _ensure_directory(mcp_environment_path(persona_id, package_id), 0o2770)


def _resolve(env: Path, raw: Any, *, must_exist: bool = False) -> Path:
    """把模型给的路径解析成真实路径，越出环境目录直接拒绝。

    先 `realpath` 再比边界：符号链接指到外面时解析后就不在范围内，不能靠
    「开头是不是 /srv/aevora-env」这种字符串判断糊过去。
    """
    if not isinstance(raw, str) or not raw.strip():
        raise InvalidRequest("路径不能为空")
    candidate = Path(os.path.abspath(env / raw))
    root = Path(os.path.abspath(env))
    if not candidate.is_relative_to(root):
        raise InvalidRequest("路径超出执行环境范围，已拒绝")
    try:
        with Directory(env) as store:
            fd = store.open(candidate, getattr(os, "O_PATH", os.O_RDONLY))
            os.close(fd)
    except FileNotFoundError:
        if must_exist:
            raise InvalidRequest("文件不存在") from None
    except OSError:
        raise InvalidRequest("路径超出执行环境范围或包含不安全的链接，已拒绝") from None
    return candidate


def _relative(env: Path, path: Path) -> str:
    try:
        return str(path.relative_to(env.resolve()))
    except ValueError:
        return str(path)


def _now() -> str:
    return iso_utc(datetime.now(timezone.utc))


def _sha256(text: str) -> str:
    import hashlib
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def ensure_builtin_registration(settings: Settings) -> None:
    """幂等地把内置包与 8 个工具登记进库。

    只写 `daily_tool_packages` / `daily_package_tools` 两张表，不建表、不改结构。
    工具 Schema 变了就升 `catalog_revision`，旧版本置 `retired_at`——与外部包
    升版同一套语义，确认范围随之失效。
    """
    try:
        conn = connect(settings.db_path)
    except Exception:  # noqa: BLE001
        log.exception("执行器登记无法连接数据库")
        return
    try:
        now = _now()
        with tx(conn):
            row = conn.execute(
                "SELECT id, catalog_revision, status FROM daily_tool_packages WHERE id=?",
                (BUILTIN_PACKAGE_ID,),
            ).fetchone()
            revision = int(row["catalog_revision"]) if row else 1
            if row is None:
                conn.execute(
                    "INSERT INTO daily_tool_packages"
                    " (id, name, purpose, transport, status, config_revision,"
                    "  catalog_revision, guide_revision, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (BUILTIN_PACKAGE_ID, BUILTIN_PACKAGE_NAME,
                     "本机执行环境：命令、文件读写与检索", "builtin", "ready",
                     1, revision, 0, now, now),
                )
            for key in EXEC_TOOL_NAMES:
                schema = _SCHEMAS[key]
                encoded = json.dumps(schema, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":"))
                digest = _sha256(encoded)
                existing = conn.execute(
                    "SELECT id, schema_sha256, retired_at FROM daily_package_tools"
                    " WHERE package_id=? AND tool_key=? AND catalog_revision=?",
                    (BUILTIN_PACKAGE_ID, key, revision),
                ).fetchone()
                if existing is None:
                    conn.execute(
                        "INSERT INTO daily_package_tools"
                        " (id, package_id, tool_key, remote_name, model_alias,"
                        "  catalog_revision, description, input_schema,"
                        "  schema_sha256, created_at)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (f"tool_builtin_{key}", BUILTIN_PACKAGE_ID, key, key, key,
                         revision, _DESCRIPTIONS[key], encoded, digest, now),
                    )
                elif str(existing["schema_sha256"]) != digest and existing["retired_at"] is None:
                    # Schema 变了：旧版本退休，确认范围自动失效（与外部包一致）。
                    conn.execute(
                        "UPDATE daily_package_tools SET retired_at=?"
                        " WHERE id=? AND retired_at IS NULL", (now, existing["id"]))
                    conn.execute(
                        "INSERT INTO daily_package_tools"
                        " (id, package_id, tool_key, remote_name, model_alias,"
                        "  catalog_revision, description, input_schema,"
                        "  schema_sha256, created_at)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (f"tool_builtin_{key}_r{revision + 1}", BUILTIN_PACKAGE_ID,
                         key, key, key, revision + 1, _DESCRIPTIONS[key],
                         encoded, digest, now),
                    )
    except Exception:  # noqa: BLE001 —— 登记失败不该拦住启动，运行时会明确报错
        log.exception("执行器内置包登记失败")
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def tool_row(settings: Settings, name: str) -> dict[str, Any] | None:
    """取内置工具在当前目录版本里的登记行。"""
    try:
        conn = connect(settings.db_path)
    except Exception:  # noqa: BLE001
        return None
    try:
        row = conn.execute(
            "SELECT * FROM daily_package_tools WHERE package_id=? AND tool_key=?"
            " AND retired_at IS NULL ORDER BY catalog_revision DESC LIMIT 1",
            (BUILTIN_PACKAGE_ID, name),
        ).fetchone()
        return dict(row) if row is not None else None
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------------------
# 执行
# ---------------------------------------------------------------------------

def run_command(
    settings: Settings, env: Path, command: str, *,
    cwd: str | None = None, timeout: int = DEFAULT_TIMEOUT,
    attachments: list[dict[str, Any]] | None = None,
    ro_subpaths: list[str] | None = None,
) -> dict[str, Any]:
    """通过认证 Unix socket 提交受限执行；API 不提权、不继承凭据环境。"""
    if not isinstance(command, str) or not command.strip():
        raise InvalidRequest("命令不能为空")
    if len(command) > MAX_COMMAND_CHARS:
        raise InvalidRequest(f"命令超过 {MAX_COMMAND_CHARS} 字符上限")
    timeout = max(1, min(int(timeout or DEFAULT_TIMEOUT), MAX_TIMEOUT))
    resolved = _resolve(env, cwd) if cwd else env
    payload: dict[str, Any] = {"action": "shell", "env": str(env), "cwd": str(resolved),
                               "command": command, "timeout": timeout}
    if attachments:
        payload["attachments"] = attachments
    if ro_subpaths:
        payload["ro_subpaths"] = list(ro_subpaths)
    result = _broker_request(payload, timeout=timeout)
    if result.get("timed_out"):
        result["error"] = f"命令超过 {timeout} 秒，已终止整个进程树"
    return result


def run_stdio(settings: Settings, env: Path, manifest: dict, requests: str) -> dict[str, Any]:
    timeout = int(manifest.get("timeout") or 60)
    return _broker_request({"action": "stdio", "env": str(env), "manifest": manifest,
                            "requests": requests, "timeout": timeout}, timeout=timeout)


def attachment_manifest(
    settings: Settings, persona_id: str, conversation_id: str,
) -> list[dict[str, Any]]:
    """本会话已随消息发出、状态 ready 的附件清单。

    只给 broker 相对 media 根的原始路径；归属校验在 API 侧完成，broker 再核
    一次"确实是 media 根下的普通文件"。查不到就不挂，不报错——附件视图是
    附加能力，不该拦住一次普通的文件读取。
    """
    try:
        conn = connect(settings.db_path)
    except Exception:  # noqa: BLE001 —— 附件是附加能力，查不到就不挂
        log.warning("读取附件清单失败：数据库不可用")
        return []
    try:
        rows = conn.execute(
            "SELECT a.id, a.original_filename, a.storage_relpath"
            " FROM daily_assets a"
            " JOIN daily_visible_assets m ON m.asset_id = a.id"
            " WHERE a.persona_id=? AND a.conversation_id=? AND a.status='ready'"
            "   AND a.kind='file'"
            " GROUP BY a.id ORDER BY a.created_at DESC LIMIT 20",
            (persona_id, conversation_id)).fetchall()
    except Exception as exc:  # noqa: BLE001 —— 同上，不阻断普通文件操作
        log.warning("读取附件清单失败：%s", exc)
        return []
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    return [
        {"asset_id": str(row["id"]),
         "name": str(row["original_filename"] or row["storage_relpath"]),
         "relpath": str(row["storage_relpath"])}
        for row in rows
    ]


def _fs_call(
    env: Path, op: str, arguments: dict[str, Any],
    attachments: list[dict[str, Any]],
) -> dict[str, Any]:
    """把一次文件操作交给 broker，在挂载隔离视图里执行。

    broker 对 fs 动作直接返回操作结果本身（`{"ok": ...}`），不再套一层
    stdout。失败在这里转回 `InvalidRequest`，让调用方的错误处理与
    `run_shell` 保持一致，也保证模型看到的是一条可读的原因。
    """
    payload: dict[str, Any] = {
        "action": "fs", "env": str(env), "cwd": str(env),
        "op": op, "args": dict(arguments), "timeout": FS_TIMEOUT,
    }
    if attachments:
        payload["attachments"] = attachments
    result = _broker_request(payload, timeout=FS_TIMEOUT)
    if not isinstance(result, dict) or "ok" not in result:
        raise InvalidRequest("文件操作未返回有效结果")
    if not result.get("ok"):
        raise InvalidRequest(str(result.get("error") or "文件操作未完成"))
    return result


def _host_call(env: Path, arguments: dict[str, Any]) -> dict[str, Any]:
    """把一次只读主机查询交给 broker（credential 不需要，也不进沙箱）。

    白名单、条数上限与脱敏都在 broker 侧完成：API 只负责转达 query 与少量
    参数，任何越权取值都只会换回一条拒绝原因，不会拿到原件。
    """
    query = arguments.get("query")
    if query not in INSPECT_QUERIES:
        raise InvalidRequest("未知的只读查询")
    forwarded = {key: value for key, value in arguments.items() if key != "query"}
    payload: dict[str, Any] = {
        "action": "host", "env": str(env), "cwd": str(env),
        "op": query, "args": forwarded, "timeout": HOST_TIMEOUT,
    }
    result = _broker_request(payload, timeout=HOST_TIMEOUT)
    if not isinstance(result, dict):
        raise InvalidRequest("主机状态查询未返回有效结果")
    if not result.get("ok"):
        raise InvalidRequest(str(result.get("error") or "主机状态查询未完成"))
    return result


def call(
    settings: Settings, persona_id: str, conversation_id: str,
    name: str, arguments: dict[str, Any],
) -> dict[str, Any]:
    """执行一次内置工具调用。参数已由调用方按 Schema 校验过。

    八工具都在人格工作区里运行；`conversation_id` 只用于挑出本会话可读的
    附件视图，不参与工作区路径推导——同一人格换会话要继续看到同一份文件。

    `run_shell` 与文件工具的审批差异由配置决定：开启 run_shell 审批时前者需用户单次确认，默认配置下两者均在隔离工作区内免确认（判定见 daily_tool_loop.shell_requires_approval）。
    两者走同一个受限执行入口，因此看到同一份挂载视图。只读主机查询既不进
    沙箱也不需要工作区，`env` 只用于沿用同一份鉴权与目录校验。
    """
    if name not in EXEC_TOOL_NAMES:
        raise InvalidRequest(f"未知的执行器工具：{name}")
    if not enabled(settings):
        raise InvalidRequest("执行器未启用")
    env = ensure_persona_workspace(persona_id)
    if name == INSPECT_TOOL:
        return _host_call(env, arguments)
    attachments = attachment_manifest(settings, persona_id, conversation_id)
    from . import studio_creations
    studio_creations.assert_executor_write_allowed(settings, persona_id, name, arguments)
    if name == "run_shell":
        from . import studio_controls
        studio_enabled, _ = studio_controls.is_persona_studio_enabled(settings, persona_id)
        ro_subs = None if studio_enabled else ["creations"]
        with studio_creations.workspace_shell_lock(persona_id):
            return run_command(
                settings, env, str(arguments.get("command") or ""),
                cwd=arguments.get("cwd"),
                timeout=int(arguments.get("timeout") or DEFAULT_TIMEOUT),
                attachments=attachments,
                ro_subpaths=ro_subs)
    return _fs_call(env, name, arguments, attachments)
