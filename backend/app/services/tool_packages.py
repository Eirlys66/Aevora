"""外部工具包治理层：SQLite 存储、版本化目录、按版本授权的执行账。

与旧实现（`tool_packages.json` 单文件）的四处关键差别：

1. **授权绑版本**：`daily_tool_grants.tool_id` 指向 `daily_package_tools.id`（具体
   目录版本），并记录 `approved_sha256`。目录升版时只有 Schema 未变的工具才续授，
   换了参数结构必须重新确认——旧实现按工具名保留授权，远端改 Schema 后旧授权自动
   生效。
2. **凭据不进业务表**：`secret_ref` 指向 `tool_secrets.json`（0600 独立文件），
   业务库可备份外传而不泄露 token。
3. **目录检查是显式动作**：`test_package` / `refresh_package` 才出网；`list_packages`
   只读库。旧实现每次打开面板都串行刷新全部远端。
4. **受限工具显式返回**：参数结构过大、超量、重名的工具不再被静默丢弃，
   计入 `catalog_restrictions` 并随接口返回。

暂停状态在 `daily_tool_segments`，`daily_turns` / `daily_turn_attempts` 的主状态
仍是三值，本模块不碰。
"""

from __future__ import annotations

import hashlib
import fcntl
from contextlib import contextmanager
import json
import logging
import os
import re
import sqlite3
import tempfile
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ..config import Settings
from ..db import connect, tx
from ..errors import AevoraError, Conflict, InvalidRequest, NotFound
from ..mcp_http import call_remote_tool, list_remote_tools
from . import daily_tool_knowledge as knowledge
from ..mcp_stdio import (
    build_manifest as _stdio_manifest,
    call_tool as _stdio_call,
    describe_manifest as _stdio_describe,
    list_tools as _stdio_list,
    manifest_of as _stdio_manifest_of,
)

_LOCK = threading.RLock()
log = logging.getLogger("aevora.tool_packages")

_MAX_PACKAGES = 30
_MAX_INSTRUCTIONS = 4000
_MAX_TOOLS_PER_PACKAGE = 100
_MAX_TOOL_DESCRIPTION = 16_000
_MAX_TOOL_NAME = 128
_MAX_SCHEMA_BYTES = 3_000
_MAX_ARGUMENT_BYTES = 64_000
_MAX_RESULT_BYTES = 32_000
_RESULT_EXCERPT_CHARS = 2_000
_MAX_RESTRICTION_ROWS = 50
_ALIAS_LIMIT = 64
_ID_PATTERN = re.compile(r"^tp_[a-f0-9]{12}$")
_ALIAS_JUNK = re.compile(r"[^a-z0-9]+")

# Classification is a hint; authorization remains bound to the full schema.
_ACTION_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("destructive", ("delete", "remove", "drop", "reset", "clear", "purge", "destroy")),
    ("write", ("write", "create", "update", "insert", "append", "set", "add", "move",
               "rename", "send", "post", "put", "patch", "upload", "edit", "mark",
               "save", "submit", "start", "join", "buy", "sell", "resume", "withdraw",
               "like", "unlike", "follow", "unfollow")),
    ("read", ("get", "list", "read", "search", "find", "query", "fetch", "view",
              "show", "describe", "count", "check")),
)

_LEGACY_CHECKED = False

#: stdio 工具包不属于任何人格，执行环境统一落在 /srv/aevora-env/_pkg 下。
#: 用固定占位而不是某个真实 persona，避免「哪个包用了谁的家目录」这种隐性归属。
_STDIO_PERSONA = "_pkg"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _new_id(prefix: str, size: int = 16) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:size]}"


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _connect(settings: Settings) -> sqlite3.Connection:
    return connect(settings.db_path)


# --------------------------------------------------------------------------- 凭据


def _secrets_path(settings: Settings) -> Path:
    return settings.db_path.parent / "tool_secrets.json"


def _read_secrets(settings: Settings) -> dict[str, str]:
    path = _secrets_path(settings)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError):
        raise RuntimeError("工具包凭据文件无法读取") from None
    if not isinstance(raw, dict) or raw.get("version") != 1:
        raise RuntimeError("工具包凭据文件版本无法识别")
    secrets = raw.get("secrets")
    if not isinstance(secrets, dict):
        raise RuntimeError("工具包凭据文件结构无法识别")
    return {str(key): str(value) for key, value in secrets.items()}


def _atomic_write_private(path: Path, value: dict[str, Any]) -> None:
    """0600 + fsync + 原子替换。凭据文件必须可读但不可被其他用户读到。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temp_path = Path(temp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        os.chmod(path, 0o600)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        temp_path.unlink(missing_ok=True)
        raise


@contextmanager
def _credential_lock(settings: Settings):
    path = settings.db_path.parent / ".tool-secrets.lock"
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _store_secret(settings: Settings, token: str) -> str:
    token = (token or "").strip()
    if not token:
        return ""
    ref = _new_id("sec")
    with _credential_lock(settings):
        secrets = _read_secrets(settings)
        secrets[ref] = token
        _atomic_write_private(_secrets_path(settings), {"version": 1, "secrets": secrets})
    return ref


def _staged_secret_path(settings: Settings, ref: str) -> Path:
    if not re.fullmatch(r"secfile_[0-9a-f]{32}", ref):
        raise RuntimeError("工具包凭据引用无法识别")
    return settings.db_path.parent / "tool_secrets" / f"{ref}.json"


def _stage_secret(settings: Settings, token: str) -> str:
    """Immutable per-reference file, durable before its DB reference is committed."""
    if not token:
        return ""
    ref = "secfile_" + uuid.uuid4().hex
    path = _staged_secret_path(settings, ref)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _atomic_write_private(path, {"version": 1, "token": token})
    return ref


def _load_secret(settings: Settings, ref: str | None) -> str:
    if not ref:
        return ""
    if str(ref).startswith("secfile_"):
        return str(json.loads(_staged_secret_path(settings, str(ref)).read_text(encoding="utf-8"))["token"])
    return _read_secrets(settings).get(str(ref), "")


def _drop_secret(settings: Settings, ref: str | None) -> None:
    if not ref:
        return
    if str(ref).startswith("secfile_"):
        _staged_secret_path(settings, str(ref)).unlink(missing_ok=True)
        return
    with _credential_lock(settings):
        secrets = _read_secrets(settings)
        if secrets.pop(str(ref), None) is not None:
            _atomic_write_private(_secrets_path(settings), {"version": 1, "secrets": secrets})


# ----------------------------------------------------------------------- 目录归一


def _normalize_tool(raw: Any) -> tuple[dict[str, Any] | None, str]:
    """把远端工具定义归一化；不合法时返回原因而不是静默丢弃。"""
    if not isinstance(raw, dict):
        return None, "工具定义不是 JSON 对象"
    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        return None, "缺少工具名"
    name = name.strip()
    if len(name) > _MAX_TOOL_NAME:
        return None, f"工具名超过 {_MAX_TOOL_NAME} 个字符"
    schema = raw.get("inputSchema")
    if not isinstance(schema, dict) or schema.get("type", "object") != "object":
        return None, "参数结构不是 JSON Schema object"
    try:
        encoded = json.dumps(schema, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        return None, "参数结构无法序列化"
    size = len(encoded.encode("utf-8"))
    if size > _MAX_SCHEMA_BYTES:
        return None, f"参数结构 {size} 字节，超过 {_MAX_SCHEMA_BYTES} 字节上限"
    title = raw.get("title") if isinstance(raw.get("title"), str) else name
    description = raw.get("description") if isinstance(raw.get("description"), str) else ""
    if len(description) > _MAX_TOOL_DESCRIPTION:
        return None, f"工具说明超过 {_MAX_TOOL_DESCRIPTION} 字符，无法完整提供"
    return {
        "tool_key": name,
        "remote_name": name,
        "title": title[:160],
        "description": description,
        "input_schema": schema,
        "schema_text": encoded,
        "schema_sha256": _sha256(encoded),
        "annotations": _annotations(raw.get("annotations")),
    }, ""


def _load_catalog(endpoint: str, token: str) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """拉远端目录。受限工具按名称与原因返回，不静默丢弃。"""
    return _normalize_catalog(list_remote_tools(endpoint, token))


def _normalize_catalog(
    raw_tools: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """把远端或本地的原始工具列表归一成同一种目录结构。"""
    tools: list[dict[str, Any]] = []
    restricted: list[dict[str, str]] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_tools):
        fallback_name = ""
        if isinstance(raw, dict) and isinstance(raw.get("name"), str):
            fallback_name = raw["name"][:128]
        if index >= _MAX_TOOLS_PER_PACKAGE:
            restricted.append({
                "name": fallback_name,
                "reason": f"超出单包 {_MAX_TOOLS_PER_PACKAGE} 个工具的上限",
            })
            continue
        tool, reason = _normalize_tool(raw)
        if tool is None:
            restricted.append({"name": fallback_name, "reason": reason})
            continue
        if tool["tool_key"] in seen:
            restricted.append({"name": tool["tool_key"], "reason": "同名工具重复出现，只保留第一个"})
            continue
        seen.add(tool["tool_key"])
        tools.append(tool)
    if len(restricted) > _MAX_RESTRICTION_ROWS:
        hidden = len(restricted) - _MAX_RESTRICTION_ROWS
        restricted = restricted[:_MAX_RESTRICTION_ROWS]
        restricted.append({"name": "", "reason": f"另有 {hidden} 个工具未纳入目录"})
    return tools, restricted


def _catalog_fingerprint(tools: list[dict[str, Any]]) -> str:
    payload = sorted(
        (tool["tool_key"], tool["schema_sha256"], tool["description"],
         json.dumps(tool.get("annotations", {}), sort_keys=True)) for tool in tools
    )
    return _sha256(json.dumps(payload, ensure_ascii=False))


def _slug(value: str, fallback: str) -> str:
    text = _ALIAS_JUNK.sub("_", (value or "").lower()).strip("_")
    return text[:32] or fallback


def _unique_alias(package_name: str, tool_key: str, taken: set[str]) -> str:
    """模型可见的工具名，在存活工具间唯一（`uq_daily_package_tools_alias_live`）。"""
    for candidate in (_slug(tool_key, ""), f"{_slug(package_name, 'pkg')}_{_slug(tool_key, 'tool')}"):
        alias = candidate[:_ALIAS_LIMIT]
        if alias and alias not in taken:
            taken.add(alias)
            return alias
    base = f"{_slug(package_name, 'pkg')}_{_slug(tool_key, 'tool')}"[:_ALIAS_LIMIT - 4]
    counter = 2
    while f"{base}_{counter}" in taken:
        counter += 1
    alias = f"{base}_{counter}"
    taken.add(alias)
    return alias


def _annotations(value: Any) -> dict[str, bool]:
    # Missing hints are unknown. Do not turn MCP defaults into declarations.
    if not isinstance(value, dict):
        return {}
    return {key: value[key] for key in ("readOnlyHint", "destructiveHint")
            if type(value.get(key)) is bool}


def _verb(value: str) -> str:
    # Match an action word, never 'put' inside 'input' or 'post' as a noun.
    words = re.findall(r"[a-z]+", re.sub(r"([a-z])([A-Z])", r"\1_\2", value).lower())
    first = words[0] if words else ""
    return next((label for label, verbs in _ACTION_RULES if first in verbs), "unknown")


def _action_class(tool_key: str, description: str, schema: dict | None = None,
                  annotations: dict | None = None) -> str:
    hints = _annotations(annotations)
    classes = {_verb(tool_key)}
    # Only explicit action selectors; do not scan unrelated parameter names,
    # prose examples, or every enum in a schema for incidental action words.
    properties = (schema or {}).get("properties", {})
    for key, field in (properties.items() if isinstance(properties, dict) else ()):
        if key in {"action", "operation", "command"} and isinstance(field, dict):
            values = field.get("enum", [])
            if isinstance(values, list):
                classes.update(_verb(value) for value in values if isinstance(value, str))
    # Leading purpose and explicit side effects supplement names such as
    # decorate_avatar / nostos_act. References to other tools are not actions.
    purpose = re.split(r"[.!?。！？\n]", description, maxsplit=1)[0].strip()
    classes.add(_verb(purpose))
    if re.search(r"\b(?:choose\s+and\s+save|returned\s+items\s+are\s+marked|"
                 r"mark(?:s|ed)?\s+(?:them|items|notifications)\s+(?:as\s+)?consumed)\b",
                 description, re.I) or re.match(r"^(?:提交|保存|写入|修改|更新|发送|创建)", purpose):
        classes.add("write")
    if "destructive" in classes or (hints.get("destructiveHint") is True
                                    and hints.get("readOnlyHint") is not True):
        return "destructive"
    if "write" in classes or hints.get("readOnlyHint") is False:
        return "write"
    if hints.get("readOnlyHint") is True or "read" in classes:
        return "read"
    return "unknown"


def _tool_meta(tool: dict[str, Any]) -> str:
    return json.dumps(
        {"title": tool["title"], "annotations": tool.get("annotations", {}),
         "action_class": _action_class(tool["tool_key"], tool["description"],
                                       tool["input_schema"], tool.get("annotations"))},
        ensure_ascii=False,
    )


def _action_class_of(row: sqlite3.Row) -> str:
    try:
        meta = json.loads(row["capability_meta"] or "{}")
    except (TypeError, ValueError):
        meta = {}
    # Recompute legacy hints on read: existing catalogs benefit without a
    # network refresh, database rewrite, or changing their grants/tool IDs.
    return _action_class(str(row["remote_name"]), str(row["description"] or ""),
                         json.loads(row["input_schema"]),
                         meta.get("annotations") if isinstance(meta, dict) else None)


def _tool_title(row: sqlite3.Row) -> str:
    try:
        meta = json.loads(row["capability_meta"] or "{}")
    except (TypeError, ValueError):
        meta = {}
    if isinstance(meta, dict) and isinstance(meta.get("title"), str):
        return meta["title"]
    return str(row["remote_name"])


# --------------------------------------------------------------------- 基础读写


def _require_persona(conn: sqlite3.Connection, persona_id: str) -> None:
    row = conn.execute(
        "SELECT 1 FROM daily_personas WHERE id=? AND status='active'", (persona_id,),
    ).fetchone()
    if row is None:
        raise NotFound("人格不存在或已归档")


def _package_row(conn: sqlite3.Connection, package_id: str) -> sqlite3.Row:
    if not isinstance(package_id, str) or not _ID_PATTERN.match(package_id):
        raise NotFound("工具包不存在")
    row = conn.execute(
        "SELECT * FROM daily_tool_packages WHERE id=? AND removed_at IS NULL", (package_id,),
    ).fetchone()
    if row is None:
        raise NotFound("工具包不存在")
    return row


def _live_tools(conn: sqlite3.Connection, package_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM daily_package_tools WHERE package_id=? AND retired_at IS NULL ORDER BY tool_key",
        (package_id,),
    ).fetchall()


def _guide_body(conn: sqlite3.Connection, package_id: str) -> str:
    row = conn.execute(
        "SELECT body FROM daily_tool_guides WHERE package_id=? AND status='published'"
        " ORDER BY revision DESC LIMIT 1", (package_id,),
    ).fetchone()
    return str(row["body"]) if row else ""


def _write_guide(conn: sqlite3.Connection, package_id: str, body: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(revision), 0) AS revision FROM daily_tool_guides WHERE package_id=?",
        (package_id,),
    ).fetchone()
    revision = int(row["revision"]) + 1
    now = _now()
    conn.execute(
        "UPDATE daily_tool_guides SET status='superseded', reviewed_at=?"
        " WHERE package_id=? AND status='published'", (now, package_id),
    )
    conn.execute(
        "INSERT INTO daily_tool_guides (id, package_id, revision, body, body_sha256, author,"
        " status, reviewed_at, reviewed_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (_new_id("gd"), package_id, revision, body, _sha256(body), "user", "published",
         now, "owner", now),
    )
    return revision


def _record_check(
    settings: Settings, package_id: str, status: str, error: str | None,
    restrictions: list[dict[str, str]] | None = None,
) -> None:
    now = _now()
    conn = _connect(settings)
    try:
        with tx(conn):
            conn.execute(
                "UPDATE daily_tool_packages SET status=?, last_check_status=?, last_check_error=?,"
                " last_checked_at=?, updated_at=? WHERE id=? AND removed_at IS NULL",
                (status, status, error, now, now, package_id),
            )
            if restrictions is not None:
                conn.execute(
                    "UPDATE daily_tool_packages SET catalog_restrictions=? WHERE id=?",
                    (json.dumps(restrictions, ensure_ascii=False), package_id),
                )
    finally:
        conn.close()


def _classify_failure(exc: AevoraError) -> str:
    detail = getattr(exc, "detail", {}) or {}
    provider = detail.get("provider_status")
    if isinstance(provider, int):
        if provider in (401, 403):
            return "auth_failed"
        if 400 <= provider < 500:
            return "catalog_error"
        return "unreachable"
    message = str(getattr(exc, "message", ""))
    if any(key in message for key in ("工具列表格式无效", "响应超过", "不支持的协议版本", "无效 JSON")):
        return "catalog_error"
    if isinstance(exc, InvalidRequest):
        return "catalog_error"
    return "unreachable"


def _restrictions_of(row: sqlite3.Row) -> list[dict[str, str]]:
    try:
        value = json.loads(row["catalog_restrictions"] or "[]")
    except (TypeError, ValueError):
        return []
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


# ------------------------------------------------------------------------ 读接口


def _public_package(
    conn: sqlite3.Connection, row: sqlite3.Row, persona_id: str | None,
) -> dict[str, Any]:
    package_id = str(row["id"])
    preference = None
    grants: dict[str, sqlite3.Row] = {}
    if persona_id:
        preference = conn.execute(
            "SELECT * FROM daily_persona_tool_preferences WHERE persona_id=? AND package_id=?",
            (persona_id, package_id),
        ).fetchone()
        grants = {
            str(grant["tool_id"]): grant
            for grant in conn.execute(
                "SELECT * FROM daily_tool_grants WHERE persona_id=? AND revoked_at IS NULL",
                (persona_id,),
            )
        }
    tools = []
    for tool in _live_tools(conn, package_id):
        grant = grants.get(str(tool["id"]))
        allowed = grant is not None and str(grant["approved_sha256"]) == str(tool["schema_sha256"])
        tools.append({
            "id": tool["id"],
            "name": tool["remote_name"],
            "alias": tool["model_alias"],
            "title": _tool_title(tool),
            "description": tool["description"] or "",
            "input_schema": json.loads(tool["input_schema"]),
            "action_class": _action_class_of(tool),
            "allowed": allowed,
        })
    restrictions = _restrictions_of(row)
    validation_warnings = []
    from .daily_tool_schema import SchemaUnsupported, unrecognized_constraints
    for tool in tools:
        try:
            unknown = unrecognized_constraints(tool['input_schema'])
            if unknown:
                validation_warnings.append({'name':tool['name'],
                    'reason':'跳过本地Schema校验，由远端校验；未识别约束：' + '、'.join(unknown)})
        except SchemaUnsupported as exc:
            restrictions.append({'name':tool['name'], 'reason':str(exc)})
    return {
        "id": package_id,
        "label": row["name"],
        "summary": row["purpose"] or "",
        "instructions": _guide_body(conn, package_id),
        "experience_notes": knowledge.published_experience_notes(conn, package_id),
        "endpoint_host": urlparse(str(row["endpoint"] or "")).hostname or "",
        "enabled": str(row["status"]) != "removed",
        "transport": row["transport"],
        "stdio": (_stdio_describe(json.loads(row["runtime_manifest"] or "{}"))
                  if str(row["transport"]) == "local_stdio" else None),
        "status": row["status"],
        "credential_configured": bool(row["secret_ref"]) or (str(row["transport"]) == "local_stdio" and bool(json.loads(row["runtime_manifest"] or "{}").get("env_ref"))),
        "catalog_revision": int(row["catalog_revision"]),
        "config_revision": int(row["config_revision"]),
        "guide_revision": int(row["guide_revision"]),
        "policy_revision": int(preference["policy_revision"]) if preference else 1,
        "tools": tools,
        "restricted_tools": restrictions,
        "validation_warnings": validation_warnings,
        "last_refreshed_at": row["last_checked_at"],
        "last_check_status": row["last_check_status"],
        "last_error": str(row["last_check_error"] or ""),
        "persona_enabled": bool(preference["enabled"]) if preference else False,
        "fixed_injection": bool(preference) and str(preference["injection_mode"]) == "fixed",
        "on_demand": bool(preference and preference["enabled"] and _read_on_demand_map(conn, persona_id).get(package_id, False)),
        "injection_mode": str(preference["injection_mode"]) if preference else "demand",
    }


def _on_demand_meta_key(persona_id: str) -> str:
    return f"tool_package_on_demand:{persona_id}"


def _read_on_demand_map(conn: sqlite3.Connection, persona_id: str) -> dict[str, bool]:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (_on_demand_meta_key(persona_id),)).fetchone()
    if not row:
        return {}
    try:
        parsed = json.loads(row["value"])
    except (TypeError, ValueError):
        return {}
    return {str(k): bool(v) for k, v in parsed.items()} if isinstance(parsed, dict) else {}


def _write_on_demand(conn: sqlite3.Connection, persona_id: str, package_id: str, on_demand: bool, now: str) -> None:
    current = _read_on_demand_map(conn, persona_id)
    if on_demand:
        current[str(package_id)] = True
    else:
        current.pop(str(package_id), None)
    conn.execute(
        "INSERT INTO meta(key,value,updated_at) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
        (_on_demand_meta_key(persona_id), json.dumps(current, ensure_ascii=False), now),
    )


def list_packages(settings: Settings, persona_id: str) -> list[dict[str, Any]]:
    """只读库。目录更新走 `refresh_package`，不再在打开面板时串行出网。"""
    ensure_legacy_imported(settings)
    conn = _connect(settings)
    try:
        _require_persona(conn, persona_id)
        rows = conn.execute(
            "SELECT * FROM daily_tool_packages WHERE removed_at IS NULL ORDER BY created_at, id",
        ).fetchall()
        return [_public_package(conn, row, persona_id) for row in rows]
    finally:
        conn.close()


def get_runtime_packages(settings: Settings, persona_id: str) -> list[dict[str, Any]]:
    """运行时视图：启用的人格偏好 + 仍然有效的版本授权。"""
    ensure_legacy_imported(settings)
    conn = _connect(settings)
    try:
        _require_persona(conn, persona_id)
        rows = conn.execute(
            "SELECT p.*, pr.injection_mode AS persona_injection_mode"
            " FROM daily_tool_packages p"
            " JOIN daily_persona_tool_preferences pr ON pr.package_id = p.id"
            " WHERE pr.persona_id=? AND pr.enabled=1 AND p.removed_at IS NULL"
            " ORDER BY p.created_at, p.id", (persona_id,),
        ).fetchall()
        grants = {
            str(grant["tool_id"]): grant
            for grant in conn.execute(
                "SELECT tool_id, approved_sha256 FROM daily_tool_grants"
                " WHERE persona_id=? AND revoked_at IS NULL", (persona_id,),
            )
        }
        on_demand_map = _read_on_demand_map(conn, persona_id)
        result: list[dict[str, Any]] = []
        for row in rows:
            package_id = str(row["id"])
            tools = []
            for tool in _live_tools(conn, package_id):
                grant = grants.get(str(tool["id"]))
                if grant is None or str(grant["approved_sha256"]) != str(tool["schema_sha256"]):
                    continue
                tools.append({
                    "name": tool["remote_name"],
                    "alias": tool["model_alias"],
                    "tool_id": str(tool["id"]),
                    "schema_sha256": str(tool["schema_sha256"]),
                    "action_class": _action_class_of(tool),
                    "description": tool["description"] or "",
                    "input_schema": json.loads(tool["input_schema"]),
                })
            authorized_tools = {str(t["tool_id"]): str(t["schema_sha256"]) for t in tools}
            result.append({
                "id": package_id,
                "label": row["name"],
                "summary": row["purpose"] or "",
                "instructions": _guide_body(conn, package_id),
                "experience_notes": knowledge.published_experience_notes(
                    conn, package_id, limit=None,
                    authorized_tools=authorized_tools,
                    persona_id=persona_id,
                ),
                "fixed_injection": str(row["persona_injection_mode"]) == "fixed",
                "on_demand": bool(on_demand_map.get(package_id, False)),
                "restricted_tools": _restrictions_of(row),
                "tools": tools,
            })
        return result
    finally:
        conn.close()


def available_packages(settings: Settings, persona_id: str) -> list[dict[str, str]]:
    packages = get_runtime_packages(settings, persona_id)
    return [{"id": p["id"], "label": p["label"], "summary": p["summary"]} for p in packages]


# ------------------------------------------------------------------------ 写接口


def _require_transport(value: Any) -> str:
    """传输方式只开放两种用户可选值。

    CHECK 约束里还有 `local_code` 与 `builtin`：前者从未实现，后者由执行器
    在启动时自己登记，都不该从这里进来。
    """
    transport = str(value or "remote_mcp").strip()
    if transport not in {"remote_mcp", "local_stdio"}:
        raise InvalidRequest("传输方式只支持 remote_mcp（远程）或 local_stdio（本地进程）")
    return transport


def _catalog_of_row(
    settings: Settings, row: sqlite3.Row,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """按传输方式取目录。stdio 走执行器，不出网、也不占 API 进程身份。"""
    if str(row["transport"]) == "local_stdio":
        raw, restricted = _stdio_list(
            settings, _STDIO_PERSONA, str(row["id"]), _stdio_manifest_of(row, settings=settings),
        )
        tools, normalized = _normalize_catalog(raw)
        return tools, restricted + normalized
    return _load_catalog(str(row["endpoint"] or ""), _load_secret(settings, row["secret_ref"]))


def _require_endpoint(endpoint: str) -> str:
    endpoint = endpoint.strip()
    parsed = urlparse(endpoint)
    if (len(endpoint) > 500 or parsed.scheme != "https" or not parsed.hostname
            or parsed.username or parsed.password or parsed.query or parsed.fragment):
        raise InvalidRequest("MCP 地址必须是 HTTPS URL，不得包含账号、密码、查询参数或片段")
    try:
        port = parsed.port or 443
    except ValueError:
        raise InvalidRequest("MCP 地址端口无效") from None
    if port != 443:
        raise InvalidRequest("首版仅允许公网 HTTPS 443 端口")
    return endpoint.rstrip("/")


def _require_label(label: str) -> str:
    if not 1 <= len(label) <= 120:
        raise InvalidRequest("工具包名称长度必须为 1 到 120 个字符")
    return label


def _require_summary(summary: str) -> str:
    if not 1 <= len(summary) <= 500:
        raise InvalidRequest("请填写 1 到 500 个字符的用途说明")
    return summary


def _require_instructions(instructions: str) -> str:
    if len(instructions) > _MAX_INSTRUCTIONS:
        raise InvalidRequest(f"使用说明不得超过 {_MAX_INSTRUCTIONS} 个字符")
    return instructions


def _require_token(token: str) -> str:
    if len(token) > 4000:
        raise InvalidRequest("MCP 访问凭据过长")
    if any(ord(char) < 32 or ord(char) == 127 for char in token):
        raise InvalidRequest("MCP 访问凭据包含无效控制字符")
    return token


def _insert_tools(
    conn: sqlite3.Connection, package_id: str, package_name: str,
    tools: list[dict[str, Any]], revision: int, taken: set[str],
    preferred: dict[str, str] | None = None,
) -> dict[str, dict[str, str]]:
    preferred = preferred or {}
    now = _now()
    mapping: dict[str, dict[str, str]] = {}
    for tool in tools:
        reuse = preferred.get(tool["tool_key"])
        if reuse and reuse not in taken:
            alias = reuse
            taken.add(alias)
        else:
            alias = _unique_alias(package_name, tool["tool_key"], taken)
        tool_id = _new_id("pt")
        conn.execute(
            "INSERT INTO daily_package_tools (id, package_id, tool_key, remote_name, model_alias,"
            " catalog_revision, description, input_schema, schema_sha256, capability_meta,"
            " retired_at, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,NULL,?)",
            (tool_id, package_id, tool["tool_key"], tool["remote_name"], alias, revision,
             tool["description"], tool["schema_text"], tool["schema_sha256"],
             _tool_meta(tool), now),
        )
        mapping[tool["tool_key"]] = {"id": tool_id, "sha256": tool["schema_sha256"]}
    return mapping


def _apply_catalog(
    conn: sqlite3.Connection, row: sqlite3.Row,
    tools: list[dict[str, Any]], restricted: list[dict[str, str]],
) -> tuple[int, bool, int]:
    """把新目录落库。返回 (目录版本, 是否变化, 续授条数)。"""
    package_id = str(row["id"])
    package_name = str(row["name"])
    now = _now()
    restrictions_json = json.dumps(restricted, ensure_ascii=False)
    current = {
        str(item["tool_key"]): item
        for item in conn.execute(
            "SELECT id, tool_key, model_alias, schema_sha256, capability_meta,"
            " COALESCE(description, '') AS description"
            " FROM daily_package_tools WHERE package_id=? AND retired_at IS NULL", (package_id,),
        )
    }
    incoming = {tool["tool_key"]: tool for tool in tools}
    unchanged = set(current) == set(incoming) and all(
        str(current[key]["schema_sha256"]) == incoming[key]["schema_sha256"]
        and str(current[key]["description"]) == incoming[key]["description"]
        and _annotations(json.loads(current[key]["capability_meta"] or "{}").get("annotations"))
            == incoming[key].get("annotations", {})
        for key in incoming
    )
    revision = int(row["catalog_revision"])
    if unchanged:
        conn.execute(
            "UPDATE daily_tool_packages SET status='ready', last_check_status='ready',"
            " last_check_error=NULL, last_checked_at=?, catalog_restrictions=?, updated_at=?"
            " WHERE id=?", (now, restrictions_json, now, package_id),
        )
        return revision, False, 0

    revision += 1
    # 先退役旧版本，释放 model_alias 的唯一槽位，再插入新版本（同一事务内）。
    conn.execute(
        "UPDATE daily_package_tools SET retired_at=? WHERE package_id=? AND retired_at IS NULL",
        (now, package_id),
    )
    taken = {
        str(item["model_alias"])
        for item in conn.execute(
            "SELECT model_alias FROM daily_package_tools WHERE retired_at IS NULL",
        )
    }
    preferred = {key: str(item["model_alias"]) for key, item in current.items()}
    mapping = _insert_tools(conn, package_id, package_name, tools, revision, taken, preferred)

    carried = 0
    for tool_key, old in current.items():
        fresh = mapping.get(tool_key)
        keep = fresh is not None and fresh["sha256"] == str(old["schema_sha256"])
        for grant in conn.execute(
            "SELECT id, persona_id, approved_sha256, action_class, policy, policy_revision"
            " FROM daily_tool_grants WHERE tool_id=? AND revoked_at IS NULL", (str(old["id"]),),
        ):
            if keep:
                conn.execute(
                    "INSERT INTO daily_tool_grants (id, persona_id, tool_id, approved_sha256,"
                    " action_class, policy, policy_revision, granted_at, revoked_at)"
                    " VALUES (?,?,?,?,?,?,?,?,NULL)",
                    (_new_id("gr"), grant["persona_id"], fresh["id"], grant["approved_sha256"],
                     _action_class(incoming[tool_key]["tool_key"], incoming[tool_key]["description"],
                                   incoming[tool_key]["input_schema"], incoming[tool_key].get("annotations")),
                     grant["policy"], int(grant["policy_revision"]), now),
                )
                carried += 1
            conn.execute("UPDATE daily_tool_grants SET revoked_at=? WHERE id=?", (now, grant["id"]))
    conn.execute(
        "UPDATE daily_tool_packages SET status='ready', catalog_revision=?, catalog_restrictions=?,"
        " last_check_status='ready', last_check_error=NULL, last_checked_at=?, updated_at=?"
        " WHERE id=?", (revision, restrictions_json, now, now, package_id),
    )
    if carried:
        log.info("tool_package.grants_carried package_id=%s carried=%d", package_id, carried)
    return revision, True, carried


def _store_stdio_manifest(settings: Settings, manifest: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    values = manifest.get("env") or {}
    ref = _stage_secret(settings, json.dumps(values, ensure_ascii=False)) if values else None
    stored = {key: value for key, value in manifest.items() if key != "env"}
    stored.update(env_ref=ref, env_keys=sorted(values))
    return stored, ref


def add_package(settings: Settings, payload: dict[str, Any]) -> dict[str, Any]:
    ensure_legacy_imported(settings)
    label = _require_label(str(payload.get("label") or "").strip())
    summary = _require_summary(str(payload.get("summary") or "").strip())
    instructions = _require_instructions(str(payload.get("instructions") or "").strip())
    transport = _require_transport(payload.get("transport"))
    if transport == "local_stdio":
        endpoint = ""
        token = ""
        manifest = _stdio_manifest(
            command=payload.get("command"), args=payload.get("args"),
            env=payload.get("env"), timeout=payload.get("timeout"),
        )
    else:
        endpoint = _require_endpoint(str(payload.get("endpoint") or ""))
        token = _require_token(str(payload.get("token") or "").strip())
        manifest = None

    conn = _connect(settings)
    try:
        if conn.execute(
            "SELECT 1 FROM daily_tool_packages WHERE name=? AND removed_at IS NULL", (label,),
        ).fetchone():
            raise Conflict("已有同名工具包；请换一个名称或先移除旧的")
        live = conn.execute(
            "SELECT COUNT(*) AS total FROM daily_tool_packages WHERE removed_at IS NULL",
        ).fetchone()
        if int(live["total"]) >= _MAX_PACKAGES:
            raise Conflict(f"工具包数量已达到 {_MAX_PACKAGES} 个上限")
    finally:
        conn.close()

    # 先确认能列出工具，再落库保存凭据（旧行为，保持不变）。
    package_id = f"tp_{uuid.uuid4().hex[:12]}"
    if transport == "local_stdio":
        raw, stdio_restricted = _stdio_list(
            settings, _STDIO_PERSONA, package_id, manifest or {},
        )
        tools, normalized = _normalize_catalog(raw)
        restricted = stdio_restricted + normalized
    else:
        tools, restricted = _load_catalog(endpoint, token)
    if not tools:
        raise InvalidRequest(
            "MCP 服务未提供可用工具；没有保存这个工具包"
            + (f"（{restricted[0]['reason']}）" if restricted else "")
        )

    env_ref = None
    if manifest is not None:
        manifest, env_ref = _store_stdio_manifest(settings, manifest)
    secret_ref = _store_secret(settings, token) if token else None
    now = _now()
    conn = _connect(settings)
    try:
        try:
            with tx(conn):
                if conn.execute(
                    "SELECT 1 FROM daily_tool_packages WHERE name=? AND removed_at IS NULL", (label,),
                ).fetchone():
                    raise Conflict("已有同名工具包；请换一个名称或先移除旧的")
                conn.execute(
                    "INSERT INTO daily_tool_packages (id, name, purpose, transport, endpoint,"
                    " runtime_manifest, secret_ref, status, config_revision, catalog_revision,"
                    " catalog_restrictions, guide_revision, last_check_status, last_check_error,"
                    " last_checked_at, removed_at, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?,1,1,?,1,?,NULL,?,NULL,?,?)",
                    (package_id, label, summary, transport, endpoint,
                     json.dumps(manifest, ensure_ascii=False) if manifest else None,
                     secret_ref, "ready",
                     json.dumps(restricted, ensure_ascii=False), "ready", now, now, now),
                )
                if instructions:
                    _write_guide(conn, package_id, instructions)
                taken = {
                    str(item["model_alias"])
                    for item in conn.execute(
                        "SELECT model_alias FROM daily_package_tools WHERE retired_at IS NULL",
                    )
                }
                _insert_tools(conn, package_id, label, tools, 1, taken)
        except BaseException:
            _drop_secret(settings, secret_ref)
            _drop_secret(settings, env_ref)
            raise
        row = _package_row(conn, package_id)
        package = _public_package(conn, row, None)
    finally:
        conn.close()
    log.info("tool_package.added package_id=%s tools=%d restricted=%d",
             package_id, len(tools), len(restricted))
    return package


def update_package(
    settings: Settings, package_id: str, payload: dict[str, Any],
    *, expected_config_revision: int | None = None,
) -> dict[str, Any]:
    """编辑连接信息与说明。改地址或凭据只把状态打回 unchecked，不自动出网。"""
    ensure_legacy_imported(settings)
    token = payload.get("token")
    if token is not None:
        token = _require_token(str(token).strip())
    prepared_manifest = None
    manifest_before = None
    env_ref = None
    old_env_ref = None
    if any(payload.get(key) is not None for key in ("command", "args", "env", "timeout")):
        pre = _connect(settings)
        try:
            before = _package_row(pre, package_id)
            if before["transport"] != "local_stdio":
                raise InvalidRequest("只有本地 stdio 工具包可以修改启动命令")
            manifest_before = before["runtime_manifest"]
            current = _stdio_manifest_of(before, settings=settings)
        finally:
            pre.close()
        merged = _stdio_manifest(**{key: payload[key] if payload.get(key) is not None else current[key]
                                    for key in ("command", "args", "env", "timeout")})
        prepared_manifest, env_ref = _store_stdio_manifest(settings, merged)
        old_env_ref = json.loads(manifest_before or "{}").get("env_ref")
    new_secret: str | None = None
    committed = False
    dropped_secret: str | None = None
    conn = None
    try:
        new_secret = _stage_secret(settings, token) if token else None
        conn = _connect(settings)
        with tx(conn):
            row = _package_row(conn, package_id)
            if expected_config_revision is not None and int(row["config_revision"]) != int(expected_config_revision):
                raise Conflict("这个工具包已在他处修改，请刷新后重试")
            now = _now()
            label = str(row["name"])
            summary = str(row["purpose"] or "")
            endpoint = str(row["endpoint"] or "")
            config_changed = False
            if payload.get("label") is not None:
                label = _require_label(str(payload["label"]).strip())
                duplicate = conn.execute(
                    "SELECT 1 FROM daily_tool_packages WHERE name=? AND removed_at IS NULL AND id<>?",
                    (label, package_id),
                ).fetchone()
                if duplicate:
                    raise Conflict("已有同名工具包；请换一个名称")
            if payload.get("summary") is not None:
                summary = _require_summary(str(payload["summary"]).strip())
            if payload.get("endpoint") is not None:
                fresh_endpoint = _require_endpoint(str(payload["endpoint"]))
                config_changed = config_changed or fresh_endpoint != endpoint
                endpoint = fresh_endpoint
            runtime_manifest = row["runtime_manifest"]
            if prepared_manifest is not None:
                if row["runtime_manifest"] != manifest_before:
                    raise Conflict("这个工具包已在他处修改，请刷新后重试")
                runtime_manifest = json.dumps(prepared_manifest, ensure_ascii=False)
                config_changed = True
            token = payload.get("token")
            secret_ref = row["secret_ref"]
            if token is not None:
                token = _require_token(str(token).strip())
                if token:
                    dropped_secret = str(secret_ref) if secret_ref else None
                    secret_ref = new_secret
                    config_changed = True
                elif secret_ref:
                    dropped_secret = str(secret_ref)
                    secret_ref = None
                    config_changed = True
            conn.execute(
                "UPDATE daily_tool_packages SET name=?, purpose=?, endpoint=?, runtime_manifest=?, secret_ref=?,"
                " status=?, config_revision=?, last_check_status=?, last_check_error=?,"
                " last_checked_at=?, updated_at=? WHERE id=?",
                (label, summary, endpoint, runtime_manifest, secret_ref,
                 "unchecked" if config_changed else str(row["status"]),
                 int(row["config_revision"]) + (1 if config_changed else 0),
                 None if config_changed else row["last_check_status"],
                 None if config_changed else row["last_check_error"],
                 None if config_changed else row["last_checked_at"],
                 now, package_id),
            )
            if payload.get("instructions") is not None:
                body = _require_instructions(str(payload["instructions"]).strip())
                revision = _write_guide(conn, package_id, body)
                conn.execute(
                    "UPDATE daily_tool_packages SET guide_revision=? WHERE id=?",
                    (revision, package_id),
                )
        committed = True
        if old_env_ref and old_env_ref != env_ref:
            _drop_secret(settings, old_env_ref)
        if dropped_secret and dropped_secret != new_secret:
            _drop_secret(settings, dropped_secret)
        row = _package_row(conn, package_id)
        package = _public_package(conn, row, None)
    finally:
        if conn is not None:
            conn.close()
        if not committed:
            _drop_secret(settings, new_secret)
            _drop_secret(settings, env_ref)
    log.info("tool_package.updated package_id=%s config_changed=%s", package_id, config_changed)
    return package


def set_persona_package(
    settings: Settings, persona_id: str, package_id: str,
    *, enabled: bool, fixed_injection: bool, allowed_tools: list[str],
    on_demand: bool = False,
    expected_policy_revision: int | None = None,
) -> dict[str, Any]:
    ensure_legacy_imported(settings)
    if fixed_injection and not enabled:
        raise InvalidRequest("固定注入前必须先允许该人格使用这个工具包")
    if len(allowed_tools) > _MAX_TOOLS_PER_PACKAGE:
        raise InvalidRequest(f"一次最多授权 {_MAX_TOOLS_PER_PACKAGE} 个工具")
    conn = _connect(settings)
    try:
        with tx(conn):
            _require_persona(conn, persona_id)
            row = _package_row(conn, package_id)
            tools = _live_tools(conn, package_id)
            by_name = {str(tool["remote_name"]): tool for tool in tools}
            unknown = sorted({name for name in allowed_tools if name not in by_name})
            if unknown:
                raise InvalidRequest("只能授权当前工具包实际提供的工具：" + "、".join(unknown[:5]))
            now = _now()
            preference = conn.execute(
                "SELECT * FROM daily_persona_tool_preferences WHERE persona_id=? AND package_id=?",
                (persona_id, package_id),
            ).fetchone()
            mode = "fixed" if fixed_injection else "demand"
            if preference is None:
                revision = 1
                conn.execute(
                    "INSERT INTO daily_persona_tool_preferences (id, persona_id, package_id, enabled,"
                    " injection_mode, policy_revision, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?)",
                    (_new_id("pf"), persona_id, package_id, 1 if enabled else 0, mode,
                     revision, now, now),
                )
            else:
                if (expected_policy_revision is not None
                        and int(preference["policy_revision"]) != int(expected_policy_revision)):
                    raise Conflict("这个人格的工具授权已在他处修改，请刷新后重试")
                revision = int(preference["policy_revision"]) + 1
                conn.execute(
                    "UPDATE daily_persona_tool_preferences SET enabled=?, injection_mode=?,"
                    " policy_revision=?, updated_at=? WHERE id=?",
                    (1 if enabled else 0, mode, revision, now, preference["id"]),
                )
            _write_on_demand(conn, persona_id, package_id, bool(enabled and on_demand), now)
            wanted_ids = {str(by_name[name]["id"]) for name in set(allowed_tools)}
            package_tool_ids = {str(tool["id"]) for tool in tools}
            existing = {
                str(grant["tool_id"]): grant
                for grant in conn.execute(
                    "SELECT id, tool_id, approved_sha256 FROM daily_tool_grants"
                    " WHERE persona_id=? AND revoked_at IS NULL", (persona_id,),
                )
                if str(grant["tool_id"]) in package_tool_ids
            }
            by_id = {str(tool["id"]): tool for tool in tools}
            for tool_id, grant in list(existing.items()):
                tool = by_id[tool_id]
                stale = str(grant["approved_sha256"]) != str(tool["schema_sha256"])
                if tool_id not in wanted_ids or stale:
                    conn.execute("UPDATE daily_tool_grants SET revoked_at=? WHERE id=?", (now, grant["id"]))
                    if stale:
                        existing.pop(tool_id, None)
            granted = 0
            for tool_id in wanted_ids:
                if tool_id in existing:
                    continue
                tool = by_id[tool_id]
                conn.execute(
                    "INSERT INTO daily_tool_grants (id, persona_id, tool_id, approved_sha256,"
                    " action_class, policy, policy_revision, granted_at, revoked_at)"
                    " VALUES (?,?,?,?,?,?,?,?,NULL)"
                    " ON CONFLICT(persona_id, tool_id) DO UPDATE SET"
                    " approved_sha256=excluded.approved_sha256,"
                    " action_class=excluded.action_class,"
                    " policy=excluded.policy,"
                    " policy_revision=excluded.policy_revision,"
                    " granted_at=excluded.granted_at,"
                    " revoked_at=NULL",
                    (_new_id("gr"), persona_id, tool_id, tool["schema_sha256"],
                     _action_class_of(tool), "allow", revision, now),
                )
                granted += 1
        row = _package_row(conn, package_id)
        package = _public_package(conn, row, persona_id)
    finally:
        conn.close()
    log.info(
        "tool_package.permission_changed persona_id=%s package_id=%s enabled=%s fixed=%s"
        " granted=%d policy_revision=%d",
        persona_id, package_id, enabled, fixed_injection, granted, revision,
    )
    return package


def remove_package(settings: Settings, package_id: str) -> None:
    """逻辑删除：保留授权与执行账的历史，同名可在移除后复用。"""
    ensure_legacy_imported(settings)
    conn = _connect(settings)
    try:
        with tx(conn):
            row = _package_row(conn, package_id)
            now = _now()
            conn.execute(
                "UPDATE daily_tool_packages SET status='removed', removed_at=?, updated_at=? WHERE id=?",
                (now, now, package_id),
            )
            conn.execute(
                "UPDATE daily_persona_tool_preferences SET enabled=0, injection_mode='demand',"
                " policy_revision=policy_revision+1, updated_at=? WHERE package_id=?",
                (now, package_id),
            )
            conn.execute(
                "UPDATE daily_tool_grants SET revoked_at=? WHERE revoked_at IS NULL AND tool_id IN"
                " (SELECT id FROM daily_package_tools WHERE package_id=?)", (now, package_id),
            )
            conn.execute(
                "UPDATE daily_package_tools SET retired_at=? WHERE package_id=? AND retired_at IS NULL",
                (now, package_id),
            )
        secret_ref = row["secret_ref"]
    finally:
        conn.close()
    _drop_secret(settings, secret_ref)
    if row["transport"] == "local_stdio":
        _drop_secret(settings, json.loads(row["runtime_manifest"] or "{}").get("env_ref"))
    log.info("tool_package.removed package_id=%s", package_id)


# ------------------------------------------------------------------ 目录检查/刷新


def test_package(settings: Settings, package_id: str) -> dict[str, Any]:
    """显式连通性检查。不改动已发布目录，只更新状态与受限清单。"""
    ensure_legacy_imported(settings)
    conn = _connect(settings)
    try:
        row = _package_row(conn, package_id)
    finally:
        conn.close()
    try:
        tools, restricted = _catalog_of_row(settings, row)
    except AevoraError as exc:
        status = _classify_failure(exc)
        message = str(getattr(exc, "message", "目录检查失败"))
        _record_check(settings, package_id, status, message)
        log.warning("tool_package.test_failed package_id=%s status=%s", package_id, status)
        raise
    _record_check(settings, package_id, "ready", None, restricted)
    return {
        "ok": True,
        "status": "ready",
        "package_id": package_id,
        "tool_count": len(tools),
        "restricted_tools": restricted,
        "catalog_sha256": _catalog_fingerprint(tools),
    }


def refresh_package(settings: Settings, package_id: str) -> dict[str, Any]:
    """重新拉目录并落库。Schema 未变的工具续授，变了的必须重新授权。"""
    ensure_legacy_imported(settings)
    conn = _connect(settings)
    try:
        row = _package_row(conn, package_id)
    finally:
        conn.close()
    try:
        tools, restricted = _catalog_of_row(settings, row)
    except AevoraError as exc:
        _record_check(settings, package_id, _classify_failure(exc),
                      str(getattr(exc, "message", "目录刷新失败")))
        raise
    if not tools:
        reason = restricted[0]["reason"] if restricted else "没有可用工具"
        _record_check(settings, package_id, "catalog_error", f"MCP 服务当前没有提供可用工具：{reason}")
        raise InvalidRequest(f"MCP 服务当前没有提供可用工具：{reason}")

    conn = _connect(settings)
    try:
        with tx(conn):
            current = _package_row(conn, package_id)
            revision, changed, carried = _apply_catalog(conn, current, tools, restricted)
        row = _package_row(conn, package_id)
        package = _public_package(conn, row, None)
    finally:
        conn.close()
    package["catalog_changed"] = changed
    package["catalog_revision"] = revision
    package["grants_carried"] = carried
    log.info("tool_package.refreshed package_id=%s revision=%d changed=%s carried=%d",
             package_id, revision, changed, carried)
    return package


# ---------------------------------------------------------------------- 执行账


def _results_dir(settings: Settings) -> Path:
    return settings.db_path.parent / "tool_results"


def _store_result(settings: Settings, execution_id: str, text: str) -> str:
    directory = _results_dir(settings)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{execution_id}.json"
    fd, temp_name = tempfile.mkstemp(prefix=f".{execution_id}.", dir=directory)
    temp_path = Path(temp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        os.chmod(path, 0o600)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        temp_path.unlink(missing_ok=True)
        raise
    return f"tool_results/{execution_id}.json"


def _load_result(settings: Settings, ref: str | None) -> dict[str, Any] | None:
    if not ref:
        return None
    path = settings.db_path.parent / str(ref)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _response_error_info(response: Any) -> tuple[bool, str | None, str | None]:
    """Identify explicit tool-level failures (MCP isError=True or ok=False) without mutating payload."""
    if not isinstance(response, dict):
        return False, None, None
    if response.get("isError") is True:
        code = str(response.get("error_code") or "mcp_tool_error")[:80]
        msg = ""
        content = response.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                    msg = part["text"].strip()
                    if msg:
                        break
        if not msg:
            msg = str(response.get("error") or response.get("message") or "MCP 工具返回错误")
        return True, code, msg[:500]
    if response.get("ok") is False:
        code = str(response.get("error_code") or "tool_error")[:80]
        msg = str(response.get("error") or response.get("message") or "外部工具返回失败")[:500]
        return True, code, msg
    return False, None, None


def _finish_execution(
    settings: Settings, execution_id: str, status: str, *,
    result_ref: str | None = None, excerpt: str | None = None,
    truncated: int = 0, error_code: str | None = None, error_message: str | None = None,
) -> None:
    try:
        conn = _connect(settings)
        try:
            with tx(conn):
                conn.execute(
                    "UPDATE daily_tool_executions SET status=?, result_ref=?, result_excerpt=?,"
                    " truncated=?, error_code=?, error_message=?, finished_at=? WHERE id=?",
                    (status, result_ref, excerpt, truncated, error_code, error_message,
                     _now(), execution_id),
                )
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - 执行账写失败不能反过来掩盖远端结果
        log.exception("工具执行账未能收尾；execution_id=%s status=%s", execution_id, status)


def _fill_execution_ref(
    ref: dict[str, Any] | None, execution_id: str, *, replayed: bool, status: str,
) -> None:
    """把执行账身份写回调用方的字典（不传就什么都不做）。"""
    if ref is None:
        return
    ref.clear()
    ref.update({"execution_id": execution_id, "replayed": bool(replayed), "status": status})


def call_tool(
    settings: Settings, persona_id: str, package_id: str, tool_name: str,
    arguments: dict[str, Any], turn_id: str,
    *, execution_ref: dict[str, Any] | None = None,
    segment_id: str | None = None,
    model_call_id: str | None = None,
    response_seq: int | None = None,
) -> tuple[dict[str, Any], bool]:
    """执行一次远端工具调用。返回 (结果, 是否为同轮重放)。

    ``execution_ref`` 是调用方传进来的字典：本函数把 ``execution_id`` /
    ``replayed`` / ``status`` 写进去，供回合把"这次调用"与上下文记录、审计
    事件关联起来。用出参而不是改返回值，是为了不破坏既有的两元组契约。

    ``segment_id`` / ``model_call_id`` / ``response_seq`` 落进执行账，让
    "哪一段、第几次模型响应里的哪个 call"可追溯。
    """
    ensure_legacy_imported(settings)
    if not isinstance(arguments, dict):
        raise InvalidRequest("工具参数必须是 JSON 对象")
    args_json = json.dumps(arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if len(args_json.encode("utf-8")) > _MAX_ARGUMENT_BYTES:
        raise InvalidRequest("工具参数超过 64 KB 上限")
    args_sha = _sha256(args_json)

    conn = _connect(settings)
    try:
        _require_persona(conn, persona_id)
        package = _package_row(conn, package_id)
        preference = conn.execute(
            "SELECT enabled FROM daily_persona_tool_preferences WHERE persona_id=? AND package_id=?",
            (persona_id, package_id),
        ).fetchone()
        if preference is None or not int(preference["enabled"]):
            raise InvalidRequest("这个人格没有启用该工具包")
        tool = conn.execute(
            "SELECT * FROM daily_package_tools WHERE package_id=? AND remote_name=?"
            " AND retired_at IS NULL", (package_id, tool_name),
        ).fetchone()
        if tool is None:
            raise InvalidRequest("这个工具包当前没有这个工具")
        grant = conn.execute(
            "SELECT * FROM daily_tool_grants WHERE persona_id=? AND tool_id=? AND revoked_at IS NULL",
            (persona_id, tool["id"]),
        ).fetchone()
        if grant is None or str(grant["approved_sha256"]) != str(tool["schema_sha256"]):
            raise InvalidRequest("该工具未获得这个人格的调用授权")
        # Validate against the authoritative catalog too: the model may have
        # been generating while a refreshed catalog/grant replaced its snapshot.
        from .daily_tool_schema import SchemaViolation, validate_external
        try:
            deferred_constraints = validate_external(json.loads(tool['input_schema']), arguments)
        except (SchemaViolation, ValueError) as exc:
            raise InvalidRequest('工具参数不符合当前声明结构，未执行') from exc

        transport = str(package["transport"] or "remote_mcp")
        endpoint = str(package["endpoint"] or "")
        secret_ref = package["secret_ref"]
        stdio_manifest = (
            _stdio_manifest_of(package, settings=settings) if transport == "local_stdio" else None
        )
        tool_id = str(tool["id"])
        remote_name = str(tool["remote_name"])
        grant_id = str(grant["id"])

        # 重放只在**同一个包内**成立：此前只按 turn+persona+远端名+参数匹配，
        # 两个包各有同名工具且参数相同时，A 的结果会被当成 B 的重放直接返回，
        # 模型拿到的是别的包的数据（审计 F3）。这里用包内全部版本（含已退役）
        # 限定 tool_id，同包升版仍能识别重放，跨包不再串结果。
        # tool_id 为空的历史行来源不明，按“不可复用”处理，宁可不复现旧结果。
        previous = conn.execute(
            "SELECT id, status, result_ref FROM daily_tool_executions"
            " WHERE turn_id=? AND persona_id=? AND tool_name=? AND args_sha256=?"
            " AND tool_id IN (SELECT id FROM daily_package_tools"
            "                 WHERE package_id=? AND remote_name=?)"
            " ORDER BY created_at DESC LIMIT 1",
            (turn_id, persona_id, remote_name, args_sha, package_id, remote_name),
        ).fetchone()
        if previous is not None:
            state = str(previous["status"])
            if state == "succeeded":
                cached = _load_result(settings, previous["result_ref"])
                if cached is not None:
                    _fill_execution_ref(
                        execution_ref, str(previous["id"]), replayed=True, status="succeeded")
                    return cached, True
                raise Conflict("这次外部操作已完成，但旧结果已清理；为避免重复操作，系统不会再次执行")
            if state == "failed" and _action_class_of(tool) != "read":
                cached = _load_result(settings, previous["result_ref"])
                if cached is not None:
                    _fill_execution_ref(
                        execution_ref, str(previous["id"]), replayed=True, status="failed")
                    return cached, True
                raise Conflict("此前相同参数的写操作已失败；为避免重复副作用，系统不会自动重放，请先核实或调整参数")
            if state in ("unknown", "running", "pending"):
                raise Conflict("此前这次外部调用结果不确定，系统已阻止自动重放；请先检查远端状态")

        execution_id = _new_id("ex")
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_tool_executions (id, turn_id, attempt_id, segment_id,"
                " model_call_id, response_seq, persona_id, tool_id, tool_name, args_json,"
                " args_sha256, grant_id, status, result_ref, result_excerpt, truncated,"
                " error_code, error_message, started_at, finished_at, created_at)"
                " VALUES (?,?,NULL,?,?,?,?,?,?,?,?,?,?,NULL,NULL,0,NULL,NULL,?,NULL,?)",
                (execution_id, turn_id, segment_id, model_call_id, response_seq,
                 persona_id, tool_id, remote_name, args_json,
                 args_sha, grant_id, "running", _now(), _now()),
            )
        _fill_execution_ref(execution_ref, execution_id, replayed=False, status="running")
    finally:
        conn.close()

    if deferred_constraints:
        log.warning('外部工具跳过本地Schema校验；tool_id=%s；unknown_constraints=%s',
                    tool_id, ','.join(deferred_constraints))
    try:
        if transport == "local_stdio":
            response = _stdio_call(
                settings, _STDIO_PERSONA, package_id, stdio_manifest or {},
                remote_name, arguments,
            )
        else:
            response = call_remote_tool(
                endpoint, _load_secret(settings, secret_ref), remote_name, arguments,
            )
        from . import daily_tool_images
        response = daily_tool_images.extract(settings, execution_id, response)
        encoded = json.dumps(response, ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > _MAX_RESULT_BYTES:
            raise InvalidRequest("外部工具响应超过 32 KB 上限；远端可能已完成操作，系统不会自动重放")
    except Exception as exc:  # noqa: BLE001 - 超时或坏响应都不能证明远端没执行
        _finish_execution(
            settings, execution_id, "unknown",
            error_code=str(getattr(exc, "code", None) or type(exc).__name__)[:80],
            error_message=str(getattr(exc, "message", "") or "")[:500],
        )
        _fill_execution_ref(execution_ref, execution_id, replayed=False, status="unknown")
        raise
    result_ref = _store_result(settings, execution_id, encoded)
    is_err, err_code, err_msg = _response_error_info(response)
    final_status = "failed" if is_err else "succeeded"
    _finish_execution(
        settings, execution_id, final_status, result_ref=result_ref,
        excerpt=encoded[:_RESULT_EXCERPT_CHARS],
        truncated=1 if len(encoded) > _RESULT_EXCERPT_CHARS else 0,
        error_code=err_code,
        error_message=err_msg,
    )
    _fill_execution_ref(execution_ref, execution_id, replayed=False, status=final_status)
    return response, False


# ---------------------------------------------------------------- 旧 JSON 迁移

_LEGACY_FILENAME = "tool_packages.json"


def _legacy_path(settings: Settings) -> Path:
    return settings.db_path.parent / _LEGACY_FILENAME


def _archive_legacy(path: Path) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    try:
        os.replace(path, path.with_name(f"{path.name}.imported-{stamp}"))
    except OSError:
        log.warning("旧版工具包配置未能归档；path=%s", path)


def import_legacy_json(settings: Settings) -> bool:
    """把旧 `tool_packages.json` 幂等导入一次，成功后重命名归档。

    线上该文件不存在（功能从未启用），所以正常路径是立即返回 False；
    导入逻辑靠测试样本验证。旧执行账只有参数哈希、没有参数与结果结构，
    不迁移——它是重放守卫的短期记录，不是审计数据。
    """
    path = _legacy_path(settings)
    if not path.exists():
        return False
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise RuntimeError("旧版工具包配置文件无法读取；未导入") from None
    if not isinstance(raw, dict) or raw.get("version") != 1:
        raise RuntimeError("旧版工具包配置版本无法识别；未导入")
    packages = raw.get("packages") if isinstance(raw.get("packages"), dict) else {}
    personas = raw.get("personas") if isinstance(raw.get("personas"), dict) else {}
    if not packages:
        _archive_legacy(path)
        return False

    conn = _connect(settings)
    imported = 0
    try:
        for old_key, item in packages.items():
            if not isinstance(item, dict):
                continue
            endpoint = str(item.get("endpoint") or "").strip()
            label = (str(item.get("label") or "").strip() or str(old_key))[:120]
            if not endpoint:
                continue
            tools: list[dict[str, Any]] = []
            for raw_tool in item.get("tools") or []:
                tool, _reason = _normalize_tool(raw_tool)
                if tool is not None:
                    tools.append(tool)
            if not tools:
                continue
            secret_ref = _stage_secret(settings, str(item.get("token") or ""))
            committed = False
            try:
                with tx(conn):
                    if conn.execute(
                        "SELECT 1 FROM daily_tool_packages WHERE name=? AND removed_at IS NULL", (label,),
                    ).fetchone():
                        continue
                    package_id = f"tp_{uuid.uuid4().hex[:12]}"
                    now = _now()
                    status = "unreachable" if item.get("last_error") else "ready"
                    conn.execute(
                        "INSERT INTO daily_tool_packages (id, name, purpose, transport, endpoint,"
                        " runtime_manifest, secret_ref, status, config_revision, catalog_revision,"
                        " catalog_restrictions, guide_revision, last_check_status, last_check_error,"
                        " last_checked_at, removed_at, created_at, updated_at)"
                        " VALUES (?,?,?,?,?,NULL,?,?,1,1,'[]',1,?,?,?,NULL,?,?)",
                        (package_id, label, str(item.get("summary") or "")[:500], "remote_mcp",
                         endpoint, secret_ref, status, status,
                         str(item.get("last_error") or "")[:500] or None,
                         str(item.get("last_refreshed_at") or now), now, now),
                    )
                    instructions = str(item.get("instructions") or "").strip()
                    if instructions:
                        _write_guide(conn, package_id, instructions[:_MAX_INSTRUCTIONS])
                    taken = {
                        str(row["model_alias"])
                        for row in conn.execute(
                            "SELECT model_alias FROM daily_package_tools WHERE retired_at IS NULL",
                        )
                    }
                    mapping = _insert_tools(conn, package_id, label, tools, 1, taken)
                    remote_to_id = {tool["remote_name"]: tool["tool_key"] for tool in tools}
                    for persona_id, by_package in personas.items():
                        if not isinstance(by_package, dict):
                            continue
                        setting = by_package.get(old_key)
                        if not isinstance(setting, dict):
                            continue
                        if not conn.execute(
                            "SELECT 1 FROM daily_personas WHERE id=?", (persona_id,),
                        ).fetchone():
                            continue
                        enabled = 1 if setting.get("enabled") else 0
                        mode = "fixed" if setting.get("fixed_injection") else "demand"
                        conn.execute(
                            "INSERT INTO daily_persona_tool_preferences (id, persona_id, package_id,"
                            " enabled, injection_mode, policy_revision, created_at, updated_at)"
                            " VALUES (?,?,?,?,?,1,?,?)",
                            (_new_id("pf"), persona_id, package_id, enabled, mode, now, now),
                        )
                        for name in set(setting.get("allowed_tools") or []):
                            tool_key = remote_to_id.get(str(name))
                            if tool_key is None or tool_key not in mapping:
                                continue
                            tool = next(t for t in tools if t["tool_key"] == tool_key)
                            conn.execute(
                                "INSERT INTO daily_tool_grants (id, persona_id, tool_id, approved_sha256,"
                                " action_class, policy, policy_revision, granted_at, revoked_at)"
                                " VALUES (?,?,?,?,?,?,1,?,NULL)",
                                (_new_id("gr"), persona_id, mapping[tool_key]["id"],
                                 tool["schema_sha256"], _action_class(tool["tool_key"], tool["description"],
                                                                   tool["input_schema"], tool.get("annotations")),
                                 "allow", now),
                            )
                    imported += 1
                committed = True
            finally:
                if not committed and secret_ref:
                    _drop_secret(settings, secret_ref)
    finally:
        conn.close()
    _archive_legacy(path)
    log.info("tool_package.legacy_imported packages=%d", imported)
    return imported > 0


def ensure_legacy_imported(settings: Settings) -> bool:
    """每个进程只检查一次旧文件是否存在。"""
    global _LEGACY_CHECKED
    if _LEGACY_CHECKED:
        return False
    with _LOCK:
        if _LEGACY_CHECKED:
            return False
        try:
            return import_legacy_json(settings)
        finally:
            _LEGACY_CHECKED = True
