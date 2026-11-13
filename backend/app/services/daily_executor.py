"""内置执行器：保留八工具与既有确认策略，限制实际访问边界。

七个文件工具经锚定目录描述符访问；Linux openat2 允许环境内部链接，
拒绝越界／魔术链接，旧内核逐级 O_NOFOLLOW 回退。递归搜索跳过链接。
API 继续启用 NoNewPrivileges，普通文件操作不启动 transient unit。

run_shell 经受限 Unix socket 交给固定 aevora-runner：独立进程与挂载视图、
资源限额、宿主回环防火墙及上游 DNS。挂载失败或网络保护不生效就不启动；
准备后先丢弃管理能力，载荷不能撤销隔离。stdio 复用执行入口和私密凭据通道。

根／人格目录由 API 所有、2750；会话目录2770。不同会话依靠每次运行的
可见目录隔离，不能把相同执行用户下的0700误当成互相隔离。
"""

from __future__ import annotations

from ..clock import iso_utc

import json
import stat
import fnmatch
import io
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
MAX_COMMAND_CHARS = 20_000

#: 8 个工具的名字。`run_shell` 之外的 7 个在环境目录内免审（docs/36 §3.3）。
EXEC_TOOL_NAMES = (
    "run_shell", "read_file", "write_file", "edit_file",
    "list_dir", "glob", "grep", "view_image",
)
SHELL_TOOL = "run_shell"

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
}

_DESCRIPTIONS = {
    "run_shell": "在执行环境里跑 shell 命令。每次调用需要用户确认。输出会截断到 20000 字符。",
    "read_file": "读取执行环境内的文本文件，返回带行号的内容。",
    "write_file": "覆盖写入执行环境内的文件。相对路径以环境根目录为基准。",
    "edit_file": "把文件里唯一出现的一段文本替换掉，返回替换前后的差异摘要。",
    "list_dir": "列出执行环境内某个目录的条目。",
    "glob": "按通配模式在执行环境内查找文件（支持 ** 递归）。",
    "grep": "在执行环境内按正则搜索文本文件内容。",
    "view_image": "查看执行环境内的图片文件，返回尺寸与格式。",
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

def environment_path(persona_id: str, conversation_id: str) -> Path:
    """确定性地推导环境目录，不查库：同一人格同一会话永远是同一个路径。

    不落表是刻意的——路径本身是纯函数，落表只会多一处可能与磁盘不一致的状态。
    """
    for value, label in ((persona_id, "persona_id"), (conversation_id, "conversation_id")):
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
            raise InvalidRequest(f"执行环境标识不合法：{label}")
    return ENV_ROOT / persona_id / conversation_id


def ensure_environment(persona_id: str, conversation_id: str) -> Path:
    """创建环境目录（2770 + setgid），返回真实路径。"""
    path = environment_path(persona_id, conversation_id)
    try:
        import grp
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
            os.fchmod(fd, 0o2770)
        finally:
            os.close(fd)
    except OSError as exc:
        raise InvalidRequest("执行环境目录不可用或包含不安全的链接") from exc
    return path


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
) -> dict[str, Any]:
    """通过认证 Unix socket 提交受限执行；API 不提权、不继承凭据环境。"""
    if not isinstance(command, str) or not command.strip():
        raise InvalidRequest("命令不能为空")
    if len(command) > MAX_COMMAND_CHARS:
        raise InvalidRequest(f"命令超过 {MAX_COMMAND_CHARS} 字符上限")
    timeout = max(1, min(int(timeout or DEFAULT_TIMEOUT), MAX_TIMEOUT))
    resolved = _resolve(env, cwd) if cwd else env
    result = _broker_request({"action": "shell", "env": str(env), "cwd": str(resolved),
                              "command": command, "timeout": timeout}, timeout=timeout)
    if result.get("timed_out"):
        result["error"] = f"命令超过 {timeout} 秒，已终止整个进程树"
    return result


def run_stdio(settings: Settings, env: Path, manifest: dict, requests: str) -> dict[str, Any]:
    timeout = int(manifest.get("timeout") or 60)
    return _broker_request({"action": "stdio", "env": str(env), "manifest": manifest,
                            "requests": requests, "timeout": timeout}, timeout=timeout)


def _read_text(store: Directory, path: Path, *, offset: int = 0, limit: int = 400) -> dict[str, Any]:
    data = store.read(path, MAX_READ_CHARS * 40)
    if not _text_data(path, data):
        raise InvalidRequest("不是文本文件；图片请用 view_image")
    lines = data.decode("utf-8", errors="replace").splitlines()
    total = len(lines)
    start = max(0, min(int(offset), total))
    end = min(total, start + max(1, min(int(limit), 2000)))
    return {"ok": True, "path": str(path), "total_lines": total,
            "offset": start, "returned": end - start,
            "content": "\n".join(f"{i + 1}\t{lines[i]}" for i in range(start, end)),
            "truncated": end < total}


def _write_text(store: Directory, path: Path, content: str) -> dict[str, Any]:
    data = content.encode("utf-8")
    if len(data) > MAX_WRITE_BYTES:
        raise InvalidRequest(f"内容超过 {MAX_WRITE_BYTES} 字节上限")
    created = store.write(path, data)
    return {"ok": True, "path": str(path), "bytes": len(data), "created": created}


def _text_data(path: Path, data: bytes) -> bool:
    if path.suffix:
        return path.suffix.lower() in _TEXT_SUFFIXES
    sample = data[:4096]
    if b"\x00" in sample:
        return False
    try:
        sample.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


def _diff_summary(old: str, new: str, limit: int = 4000) -> str:
    import difflib
    lines = list(difflib.unified_diff(
        old.splitlines(), new.splitlines(), fromfile="before", tofile="after", lineterm=""))
    text = "\n".join(lines)
    return text if len(text) <= limit else text[:limit] + "\n... (差异已截断)"


def _list_dir(store: Directory, path: Path) -> dict[str, Any]:
    entries = []
    for name, info in store.entries(path):
        # A link is visible as a link, never stat'ed through to its target.
        entries.append({"name": name, "type": "link" if stat.S_ISLNK(info.st_mode) else
                        ("dir" if stat.S_ISDIR(info.st_mode) else "file"),
                        "size": info.st_size if stat.S_ISREG(info.st_mode) else None})
        if len(entries) >= 500:
            break
    return {"ok": True, "path": store.relative(path), "entries": entries, "truncated": len(entries) >= 500}


def _glob(store: Directory, base: Path, pattern: str) -> dict[str, Any]:
    if not pattern or Path(pattern).is_absolute() or '..' in Path(pattern).parts:
        raise InvalidRequest("通配模式必须是环境内的相对模式")
    fd = store.open(base, os.O_RDONLY | os.O_DIRECTORY)
    os.close(fd)
    matches = []
    base_rel = Path(store.relative(base))
    # The walk skips symlinks; a single unrelated link never aborts a scan.
    for path, _info in store.walk(base, include_dirs=True):
        rel = path.relative_to(base_rel).as_posix()
        if _glob_match(rel.split("/"), pattern.split("/")):
            matches.append(path.as_posix())
            if len(matches) >= MAX_GLOB_RESULTS:
                break
    return {"ok": True, "pattern": pattern, "matches": sorted(matches), "truncated": len(matches) >= MAX_GLOB_RESULTS}


def _glob_match(parts: list[str], pattern: list[str]) -> bool:
    previous = [True] + [False] * len(parts)
    for component in pattern:
        current = [component == "**" and previous[0]] + [False] * len(parts)
        for index, part in enumerate(parts, 1):
            current[index] = (previous[index] or current[index-1]) if component == "**" else (
                previous[index-1] and fnmatch.fnmatchcase(part, component))
        previous = current
    return previous[-1]


def _grep(store: Directory, base: Path, pattern: str, *, ignore_case: bool, max_results: int) -> dict[str, Any]:
    try:
        regex = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
    except re.error as exc:
        raise InvalidRequest(f"正则表达式无效：{exc}") from None
    fd = store.open(base, getattr(os, "O_PATH", os.O_RDONLY))
    try:
        info = os.fstat(fd)
    finally:
        os.close(fd)
    targets = [(Path(store.relative(base)), info)] if stat.S_ISREG(info.st_mode) else store.walk(base)
    hits = []
    for index, (path, info) in enumerate(targets):
        if index >= 2000:
            break
        if info.st_size > MAX_GREP_FILE_BYTES:
            continue
        try:
            data = store.read(path, MAX_GREP_FILE_BYTES)
            if not _text_data(path, data):
                continue
            for number, line in enumerate(data.decode("utf-8", errors="replace").splitlines(), 1):
                if regex.search(line):
                    hits.append({"path": path.as_posix(), "line": number, "text": line[:400]})
                    if len(hits) >= max_results:
                        break
        except (OSError, InvalidRequest):
            continue
        if len(hits) >= max_results:
            break
    return {"ok": True, "pattern": pattern, "hits": hits, "truncated": len(hits) >= max_results}


def _view_image(store: Directory, path: Path) -> dict[str, Any]:
    data = store.read(path, 20 * 1024 * 1024)
    width = height = fmt = None
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as image:
            width, height = image.size
            fmt = image.format
    except Exception:
        pass
    return {"ok": True, "path": store.relative(path), "bytes": len(data), "width": width,
            "height": height, "format": fmt, "note": "仅返回文件信息；图片内容注入尚未接入"}


def call(
    settings: Settings, persona_id: str, conversation_id: str,
    name: str, arguments: dict[str, Any],
) -> dict[str, Any]:
    """执行一次内置工具调用。参数已由调用方按 Schema 校验过。"""
    if name not in EXEC_TOOL_NAMES:
        raise InvalidRequest(f"未知的执行器工具：{name}")
    if not enabled(settings):
        raise InvalidRequest("执行器未启用")
    env = ensure_environment(persona_id, conversation_id)
    if name == "run_shell":
        return run_command(
            settings, env, str(arguments.get("command") or ""),
            cwd=arguments.get("cwd"), timeout=int(arguments.get("timeout") or DEFAULT_TIMEOUT))
    try:
        with Directory(env) as store:
            if name == "read_file":
                return _read_text(store, _resolve(env, arguments.get("path"), must_exist=True),
                                  offset=int(arguments.get("offset") or 0),
                                  limit=int(arguments.get("limit") or 400))
            if name == "write_file":
                return _write_text(store, _resolve(env, arguments.get("path")),
                                   str(arguments.get("content") or ""))
            if name == "edit_file":
                path = _resolve(env, arguments.get("path"), must_exist=True)
                if not _text_data(path, store.read(path, MAX_WRITE_BYTES)):
                    raise InvalidRequest("不是文本文件")
                old = str(arguments.get("old") or "")
                new = str(arguments.get("new") or "")
                current = store.read(path, MAX_WRITE_BYTES).decode("utf-8", errors="replace")
                count = current.count(old)
                if count == 0:
                    raise InvalidRequest("文件里找不到要替换的片段")
                if count > 1:
                    raise InvalidRequest(f"片段出现 {count} 次，不唯一；请提供更长的上下文")
                updated = current.replace(old, new, 1)
                _write_text(store, path, updated)
                return {"ok": True, "path": str(path), "diff": _diff_summary(current, updated)}
            if name == "list_dir":
                return _list_dir(store, _resolve(env, arguments.get("path") or "."))
            if name == "glob":
                return _glob(store, _resolve(env, arguments.get("path") or "."),
                             str(arguments.get("pattern") or "*"))
            if name == "grep":
                return _grep(
                    store, _resolve(env, arguments.get("path") or "."),
                    str(arguments.get("pattern") or ""),
                    ignore_case=bool(arguments.get("ignore_case")),
                    max_results=max(1, min(int(arguments.get("max_results") or 50), MAX_GREP_RESULTS)))
            if name == "view_image":
                return _view_image(store, _resolve(env, arguments.get("path"), must_exist=True))
            raise InvalidRequest(f"未知的执行器工具：{name}")
    except OSError as exc:
        raise InvalidRequest("文件操作未完成：路径变化、越界链接或文件不可访问；请核对环境内路径后重试") from exc
