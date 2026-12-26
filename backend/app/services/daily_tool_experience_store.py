"""Scoped tool experience lifecycle: personal/shared isolation, revisions, evidence, and queries.

Companion module to ``daily_tool_knowledge`` sharing the ``daily_tool_experiences`` table (v147).
Key invariants:
1. AI may immediately activate ``scope='personal'`` experiences for its own persona,
   but may NEVER publish ``scope='shared'`` experiences (only propose).
2. Persona A can never read, revise, or retire Persona B's personal experiences.
3. Experiences never grant, expand, or bypass tool authorization or destructive approval.
4. Stale experiences (tool retired or schema_sha256 drifted) are dynamically detected and
   excluded from automatic delivery while preserved for user review.
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any, Mapping

from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, Forbidden, InvalidRequest, NotFound

EXPERIENCE_MAX_CHARS = 600
MAX_EXPERIENCE_NOTES = 3
MAX_EXPERIENCE_TOTAL_CHARS = 600

_SCOPES = ("personal", "shared")
_AUTHORS = ("user", "ai", "system")

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._\-]{16,}", re.IGNORECASE),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{16,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b"),
    re.compile(r"(?:api[_-]?key|access[_-]?token|secret[_-]?key|password)\s*[:=]\s*['\"]?[A-Za-z0-9._\-/+=]{12,}", re.IGNORECASE),
)


def _digest(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _hex16() -> str:
    return uuid.uuid4().hex[:16]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def validate_experience_body(body: str) -> str:
    text = (body or "").strip()
    if not text:
        raise InvalidRequest("经验正文不能为空")
    if len(text) > EXPERIENCE_MAX_CHARS:
        raise InvalidRequest(f"经验正文不得超过 {EXPERIENCE_MAX_CHARS} 个字符（当前 {len(text)}）")
    for pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            raise InvalidRequest("经验正文疑似包含访问令牌、密钥或凭据，已拒绝保存")
    stripped = text.strip()
    if len(stripped) > 220 and (
        (stripped.startswith("{") and stripped.endswith("}"))
        or (stripped.startswith("[") and stripped.endswith("]"))
    ):
        raise InvalidRequest("请提炼简短可复用的操作经验，不要直接保存整段原始 JSON 载荷")
    if stripped.count('":') >= 6:
        raise InvalidRequest("请提炼简短可复用的操作经验，不要直接保存原始工具返回载荷")
    return text


def _row_package(conn: sqlite3.Connection, package_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT id, name FROM daily_tool_packages WHERE id=? AND removed_at IS NULL",
        (package_id,),
    ).fetchone()
    if row is None:
        raise NotFound("工具包不存在")
    return row


def _resolve_tool(
    conn: sqlite3.Connection,
    package_id: str,
    *,
    tool_key: str | None = None,
    tool_id: str | None = None,
) -> tuple[str | None, str | None]:
    if tool_key:
        row = conn.execute(
            "SELECT id, schema_sha256 FROM daily_package_tools"
            " WHERE package_id=? AND (tool_key=? OR remote_name=? OR model_alias=?) AND retired_at IS NULL",
            (package_id, tool_key, tool_key, tool_key),
        ).fetchone()
        if row is None:
            raise NotFound("这个包里没有该工具")
        return str(row["id"]), str(row["schema_sha256"])
    if tool_id:
        row = conn.execute(
            "SELECT id, schema_sha256 FROM daily_package_tools"
            " WHERE id=? AND package_id=? AND retired_at IS NULL",
            (tool_id, package_id),
        ).fetchone()
        if row is None:
            raise NotFound("这个包里没有该工具")
        return str(row["id"]), str(row["schema_sha256"])
    return None, None


def _assert_persona_authorized(
    conn: sqlite3.Connection, persona_id: str, package_id: str, tool_id: str | None,
) -> None:
    pref = conn.execute(
        "SELECT enabled FROM daily_persona_tool_preferences WHERE persona_id=? AND package_id=?",
        (persona_id, package_id),
    ).fetchone()
    if pref is None or not pref["enabled"]:
        raise Forbidden("当前人格未启用该工具包")
    if tool_id is not None:
        grant = conn.execute(
            "SELECT g.approved_sha256, t.schema_sha256, t.retired_at"
            " FROM daily_tool_grants g"
            " JOIN daily_package_tools t ON t.id = g.tool_id"
            " WHERE g.persona_id=? AND g.tool_id=? AND g.revoked_at IS NULL",
            (persona_id, tool_id),
        ).fetchone()
        if grant is None or grant["retired_at"] is not None or str(grant["approved_sha256"]) != str(grant["schema_sha256"]):
            raise Forbidden("当前人格未获该工具的有效授权")


def _resolve_evidence(
    conn: sqlite3.Connection,
    *,
    persona_id: str | None,
    package_id: str,
    tool_id: str | None,
    turn_id: str | None = None,
    evidence_call_id: str | None = None,
    evidence_execution_id: str | None = None,
    user_correction: bool = False,
) -> tuple[str | None, str]:
    lookup = (evidence_execution_id or evidence_call_id or "").strip()
    if lookup:
        row = conn.execute(
            "SELECT e.id, e.persona_id, e.tool_id, e.status, t.package_id"
            " FROM daily_tool_executions e"
            " LEFT JOIN daily_package_tools t ON t.id = e.tool_id"
            " WHERE e.id=? OR e.model_call_id=?"
            " ORDER BY e.created_at DESC LIMIT 1",
            (lookup, lookup),
        ).fetchone()
        if row is None:
            raise InvalidRequest("指定的执行记录不存在，不能作为经验执行依据")
        if persona_id and str(row["persona_id"]) != str(persona_id):
            raise InvalidRequest("不能关联其他人格的工具执行记录")
        if str(row["package_id"] or "") != str(package_id):
            raise InvalidRequest("指定的执行记录不属于当前工具包")
        if tool_id is not None and str(row["tool_id"] or "") != str(tool_id):
            raise InvalidRequest("指定的执行记录与目标工具不匹配")
        status = str(row["status"])
        if status in ("pending", "running", "denied"):
            raise InvalidRequest("未执行、被拒绝或等待审批的操作不能作为已验证执行依据")
        if status == "succeeded":
            return str(row["id"]), "execution_verified"
        return str(row["id"]), "execution_failed"

    if turn_id and persona_id:
        params: list[Any] = [turn_id, persona_id, package_id]
        sql = (
            "SELECT e.id, e.status FROM daily_tool_executions e"
            " JOIN daily_package_tools t ON t.id = e.tool_id"
            " WHERE e.turn_id=? AND e.persona_id=? AND t.package_id=?"
            " AND e.status IN ('succeeded', 'failed', 'unknown')"
        )
        if tool_id is not None:
            sql += " AND e.tool_id=?"
            params.append(tool_id)
        sql += " ORDER BY e.created_at DESC LIMIT 1"
        row = conn.execute(sql, params).fetchone()
        if row is not None:
            return str(row["id"]), ("execution_verified" if str(row["status"]) == "succeeded" else "execution_failed")

    return None, ("user_correction" if user_correction else "unverified")


def _compute_is_stale(row: sqlite3.Row) -> bool:
    tid = row["tool_id"]
    if tid is None:
        return False
    if row["tool_name"] is None or row["tool_retired_at"] is not None:
        return True
    applies = str(row["applies_sha256"] or "")
    live = str(row["live_sha256"] or "")
    # Conservative: tool-scoped experience without a known applies_sha256 is treated as stale.
    if not applies:
        return True
    if live and applies != live:
        return True
    return False


def _public_row(row: sqlite3.Row) -> dict[str, Any]:
    stale = _compute_is_stale(row)
    return {
        "id": str(row["id"]),
        "package_id": str(row["package_id"]),
        "tool_id": row["tool_id"],
        "tool_name": row["tool_name"],
        "applies_sha256": row["applies_sha256"],
        "body": str(row["body"]),
        "body_sha256": str(row["body_sha256"]),
        "evidence_execution_id": row["evidence_execution_id"],
        "evidence_source": str(row["evidence_source"] or "unverified"),
        "status": str(row["status"]),
        "is_stale": stale,
        "effective_status": "stale" if (str(row["status"]) == "published" and stale) else str(row["status"]),
        "scope": str(row["scope"] or "shared"),
        "persona_id": row["persona_id"],
        "author_kind": str(row["author_kind"] or "user"),
        "author_persona_id": row["author_persona_id"],
        "source_experience_id": row["source_experience_id"],
        "revision": int(row["revision"] or 1),
        "has_previous": bool(row["previous_body"]),
        "previous_body": row["previous_body"],
        "previous_revision": row["previous_revision"],
        "previous_updated_at": row["previous_updated_at"],
        "previous_applies_sha256": row["previous_applies_sha256"],
        "retired_reason": row["retired_reason"],
        "idempotency_key": row["idempotency_key"],
        "reviewed_at": row["reviewed_at"],
        "reviewed_by": row["reviewed_by"],
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"] or row["created_at"]),
    }


def model_experience_view(item: dict[str, Any], *, viewer_persona_id: str) -> dict[str, Any]:
    """Strict model-facing field whitelist (separated from user management APIs).

    Shared experiences NEVER expose previous_body, source_experience_id, evidence_execution_id,
    idempotency_key, author_persona_id, or internal review metadata.
    """
    scope = str(item.get("scope") or "shared")
    if scope == "shared":
        return {
            "id": str(item["id"]),
            "package_id": str(item["package_id"]),
            "tool_name": item.get("tool_name"),
            "scope": "shared",
            "body": str(item["body"]),
            "effective_status": str(item["effective_status"]),
            "is_stale": bool(item["is_stale"]),
            "revision": int(item.get("revision") or 1),
            "updated_at": str(item.get("updated_at") or item.get("created_at") or ""),
        }
    # Personal experience belonging to viewer_persona_id
    out: dict[str, Any] = {
        "id": str(item["id"]),
        "package_id": str(item["package_id"]),
        "tool_name": item.get("tool_name"),
        "scope": "personal",
        "body": str(item["body"]),
        "status": str(item["status"]),
        "effective_status": str(item["effective_status"]),
        "is_stale": bool(item["is_stale"]),
        "revision": int(item.get("revision") or 1),
        "evidence_source": str(item.get("evidence_source") or "unverified"),
        "retired_reason": item.get("retired_reason"),
        "updated_at": str(item.get("updated_at") or item.get("created_at") or ""),
    }
    if "deduplicated" in item:
        out["deduplicated"] = bool(item["deduplicated"])
    if item.get("share_proposal_id"):
        out["share_suggested"] = True
    return out


def _fetch_one(conn: sqlite3.Connection, experience_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT e.*, t.tool_key AS tool_name, t.schema_sha256 AS live_sha256,"
        " t.retired_at AS tool_retired_at"
        " FROM daily_tool_experiences e"
        " LEFT JOIN daily_package_tools t ON t.id = e.tool_id AND t.package_id = e.package_id"
        " WHERE e.id=?",
        (experience_id,),
    ).fetchone()


def save_experience(
    settings: Settings,
    package_id: str,
    body: str,
    *,
    scope: str = "shared",
    persona_id: str | None = None,
    tool_key: str | None = None,
    tool_id: str | None = None,
    author_kind: str = "user",
    actor: str = "owner",
    turn_id: str | None = None,
    evidence_call_id: str | None = None,
    evidence_execution_id: str | None = None,
    user_correction: bool = False,
    idempotency_key: str | None = None,
    publish_now: bool | None = None,
    suggest_share: bool = False,
    require_persona_auth: bool = False,
) -> dict[str, Any]:
    if scope not in _SCOPES:
        raise InvalidRequest(f"scope 只能是 {'/'.join(_SCOPES)}")
    if author_kind not in _AUTHORS:
        raise InvalidRequest(f"author_kind 只能是 {'/'.join(_AUTHORS)}")
    text = validate_experience_body(body)
    body_hash = _digest(text)

    if scope == "personal":
        if not persona_id or not str(persona_id).strip():
            raise InvalidRequest("个人经验必须绑定 persona_id")
        persona_id = str(persona_id).strip()
        if publish_now is None:
            publish_now = True
        status = "published" if publish_now else "proposed"
        owner_persona_id: str | None = persona_id
        author_persona_id: str | None = persona_id
    else:
        # Shared scope: AI may NEVER self-publish; only user/system may publish directly.
        if publish_now is None:
            publish_now = author_kind != "ai"
        if author_kind == "ai" and publish_now:
            raise InvalidRequest(
                "AI 不能自行发布共享经验，只能提交提议；请先 propose 再由用户审核发布"
            )
        status = "published" if publish_now else "proposed"
        owner_persona_id = None
        author_persona_id = str(persona_id).strip() if persona_id else None

    idem = str(idempotency_key).strip()[:128] if idempotency_key else None
    now = _now()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            _row_package(conn, package_id)
            resolved_tool_id, applies = _resolve_tool(
                conn, package_id, tool_key=tool_key, tool_id=tool_id,
            )
            if require_persona_auth and persona_id:
                _assert_persona_authorized(conn, persona_id, package_id, resolved_tool_id)

            # 1. Idempotency key replay check (must match same scope & tool_id, and pass current grant check)
            if idem:
                existing = conn.execute(
                    "SELECT id FROM daily_tool_experiences"
                    " WHERE package_id=? AND idempotency_key=?"
                    " AND ((persona_id IS NULL AND ? IS NULL) OR persona_id=?)",
                    (package_id, idem, owner_persona_id, owner_persona_id),
                ).fetchone()
                if existing is not None:
                    row = _fetch_one(conn, str(existing["id"]))
                    if (
                        str(row["scope"] or "shared") != scope
                        or (row["tool_id"] or None) != (resolved_tool_id or None)
                    ):
                        raise Conflict("该 idempotency_key 已被同工具包下的其他工具或范围使用，请更换新的请求标识")
                    if require_persona_auth and persona_id:
                        _assert_persona_authorized(conn, persona_id, package_id, row["tool_id"])
                    if row["body_sha256"] != body_hash:
                        raise Conflict("该 idempotency_key 对应的经验正文不同，请更换请求标识")
                    out = _public_row(row)
                    out["deduplicated"] = True
                    return out

            # 2. Exact active body deduplication within same scope/owner/tool
            dup = conn.execute(
                "SELECT id FROM daily_tool_experiences"
                " WHERE package_id=? AND scope=? AND status=? AND body_sha256=?"
                " AND ((persona_id IS NULL AND ? IS NULL) OR persona_id=?)"
                " AND ((tool_id IS NULL AND ? IS NULL) OR tool_id=?)"
                " ORDER BY created_at DESC LIMIT 1",
                (package_id, scope, status, body_hash,
                 owner_persona_id, owner_persona_id, resolved_tool_id, resolved_tool_id),
            ).fetchone()
            if dup is not None:
                row = _fetch_one(conn, str(dup["id"]))
                out = _public_row(row)
                out["deduplicated"] = True
                return out

            ev_id, ev_source = _resolve_evidence(
                conn,
                persona_id=persona_id,
                package_id=package_id,
                tool_id=resolved_tool_id,
                turn_id=turn_id,
                evidence_call_id=evidence_call_id,
                evidence_execution_id=evidence_execution_id,
                user_correction=user_correction or (author_kind == "user"),
            )

            exp_id = f"ex_{_hex16()}"
            conn.execute(
                "INSERT INTO daily_tool_experiences ("
                " id, package_id, tool_id, applies_sha256, body, body_sha256,"
                " evidence_execution_id, evidence_source, status, reviewed_at, reviewed_by,"
                " created_at, updated_at, persona_id, scope, author_kind, author_persona_id,"
                " revision, idempotency_key"
                ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    exp_id, package_id, resolved_tool_id, applies, text, body_hash,
                    ev_id, ev_source, status,
                    now if (status == "published" and scope == "shared") else None,
                    actor if (status == "published" and scope == "shared") else None,
                    now, now, owner_persona_id, scope, author_kind, author_persona_id,
                    1, idem,
                ),
            )

            share_proposal_id: str | None = None
            if suggest_share and scope == "personal":
                existing_prop = conn.execute(
                    "SELECT id FROM daily_tool_experiences"
                    " WHERE package_id=? AND scope='shared' AND status='proposed'"
                    " AND body_sha256=? AND ((tool_id IS NULL AND ? IS NULL) OR tool_id=?)"
                    " LIMIT 1",
                    (package_id, body_hash, resolved_tool_id, resolved_tool_id),
                ).fetchone()
                if existing_prop is None:
                    share_proposal_id = f"ex_{_hex16()}"
                    conn.execute(
                        "INSERT INTO daily_tool_experiences ("
                        " id, package_id, tool_id, applies_sha256, body, body_sha256,"
                        " evidence_execution_id, evidence_source, status, reviewed_at, reviewed_by,"
                        " created_at, updated_at, persona_id, scope, author_kind, author_persona_id,"
                        " source_experience_id, revision"
                        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            share_proposal_id, package_id, resolved_tool_id, applies, text, body_hash,
                            None, ev_source, "proposed", None, None,
                            now, now, None, "shared", author_kind, author_persona_id,
                            exp_id, 1,
                        ),
                    )
                else:
                    share_proposal_id = str(existing_prop["id"])

            row = _fetch_one(conn, exp_id)
        out = _public_row(row)
        out["deduplicated"] = False
        if share_proposal_id:
            out["share_proposal_id"] = share_proposal_id
        return out
    finally:
        conn.close()


def _assert_can_mutate(row: sqlite3.Row, *, actor_kind: str, persona_id: str | None) -> None:
    if actor_kind == "user":
        return
    if str(row["scope"] or "shared") != "personal":
        raise Forbidden("人格不能修改或停用共享经验")
    if not persona_id or str(row["persona_id"] or "") != str(persona_id):
        raise Forbidden("人格只能修改或停用自己的个人经验")


def revise_experience(
    settings: Settings,
    experience_id: str,
    body: str,
    expected_revision: int,
    *,
    actor_kind: str = "user",
    persona_id: str | None = None,
) -> dict[str, Any]:
    if type(expected_revision) is not int or expected_revision < 1:
        raise InvalidRequest("expected_revision 必须是正整数")
    text = validate_experience_body(body)
    body_hash = _digest(text)
    now = _now()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            row = _fetch_one(conn, experience_id)
            if row is None:
                raise NotFound("经验不存在")
            _assert_can_mutate(row, actor_kind=actor_kind, persona_id=persona_id)
            if actor_kind == "ai" and persona_id:
                _assert_persona_authorized(conn, persona_id, str(row["package_id"]), row["tool_id"])
            cur_rev = int(row["revision"] or 1)
            if cur_rev != expected_revision:
                raise Conflict(f"经验版本冲突：当前为 v{cur_rev}，请求基于 v{expected_revision}，请刷新后重试")
            if str(row["status"]) == "retired":
                raise Conflict("已停用的经验请先恢复后再修订")
            new_applies = row["applies_sha256"]
            if row["tool_id"] is not None and row["tool_retired_at"] is None and row["live_sha256"]:
                new_applies = str(row["live_sha256"])
            # Revised body is new text: old execution evidence does not verify the edited body.
            new_ev_id = row["evidence_execution_id"] if body_hash == str(row["body_sha256"]) else None
            new_ev_source = (
                str(row["evidence_source"] or "unverified")
                if body_hash == str(row["body_sha256"])
                else ("user_correction" if actor_kind == "user" else "unverified")
            )
            conn.execute(
                "UPDATE daily_tool_experiences SET"
                " previous_body=body, previous_body_sha256=body_sha256,"
                " previous_revision=revision, previous_updated_at=COALESCE(updated_at, created_at),"
                " previous_applies_sha256=applies_sha256,"
                " previous_evidence_execution_id=evidence_execution_id,"
                " previous_evidence_source=evidence_source,"
                " body=?, body_sha256=?, applies_sha256=?,"
                " evidence_execution_id=?, evidence_source=?,"
                " revision=?, updated_at=?"
                " WHERE id=?",
                (
                    text, body_hash, new_applies,
                    new_ev_id, new_ev_source,
                    cur_rev + 1, now, experience_id,
                ),
            )
            fresh = _fetch_one(conn, experience_id)
        return _public_row(fresh)
    finally:
        conn.close()


def rollback_experience(
    settings: Settings,
    experience_id: str,
    expected_revision: int,
    *,
    actor_kind: str = "user",
    persona_id: str | None = None,
) -> dict[str, Any]:
    if type(expected_revision) is not int or expected_revision < 1:
        raise InvalidRequest("expected_revision 必须是正整数")
    now = _now()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            row = _fetch_one(conn, experience_id)
            if row is None:
                raise NotFound("经验不存在")
            _assert_can_mutate(row, actor_kind=actor_kind, persona_id=persona_id)
            if actor_kind == "ai" and persona_id:
                _assert_persona_authorized(conn, persona_id, str(row["package_id"]), row["tool_id"])
            cur_rev = int(row["revision"] or 1)
            if cur_rev != expected_revision:
                raise Conflict(f"经验版本冲突：当前为 v{cur_rev}，请求基于 v{expected_revision}")
            prev_body = row["previous_body"]
            if not prev_body:
                raise InvalidRequest("这条经验没有可回退的上一版本")
            prev_text = str(prev_body)
            # Restore applies_sha256 conservatively: if tool-scoped legacy record has no
            # previous_applies_sha256, set None so _compute_is_stale marks it stale.
            restored_applies = row["previous_applies_sha256"] if row["tool_id"] is not None else None
            restored_ev_id = row["previous_evidence_execution_id"]
            restored_ev_source = str(row["previous_evidence_source"] or "unverified")
            # Single-step rollback: clear previous_* snapshot so consecutive rollback is blocked
            # until a new revision creates a fresh rollback point.
            conn.execute(
                "UPDATE daily_tool_experiences SET"
                " previous_body=NULL, previous_body_sha256=NULL,"
                " previous_revision=NULL, previous_updated_at=NULL,"
                " previous_applies_sha256=NULL,"
                " previous_evidence_execution_id=NULL,"
                " previous_evidence_source=NULL,"
                " body=?, body_sha256=?, applies_sha256=?,"
                " evidence_execution_id=?, evidence_source=?,"
                " revision=?, updated_at=?"
                " WHERE id=?",
                (
                    prev_text, _digest(prev_text), restored_applies,
                    restored_ev_id, restored_ev_source,
                    cur_rev + 1, now, experience_id,
                ),
            )
            fresh = _fetch_one(conn, experience_id)
        return _public_row(fresh)
    finally:
        conn.close()


def retire_experience(
    settings: Settings,
    experience_id: str,
    *,
    expected_revision: int | None = None,
    reason: str = "",
    actor_kind: str = "user",
    persona_id: str | None = None,
) -> dict[str, Any]:
    now = _now()
    clean_reason = (reason or "").strip()[:300] or None
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            row = _fetch_one(conn, experience_id)
            if row is None:
                raise NotFound("经验不存在")
            _assert_can_mutate(row, actor_kind=actor_kind, persona_id=persona_id)
            if actor_kind == "ai" and persona_id:
                _assert_persona_authorized(conn, persona_id, str(row["package_id"]), row["tool_id"])
            cur_rev = int(row["revision"] or 1)
            if expected_revision is not None and cur_rev != expected_revision:
                raise Conflict(f"经验版本冲突：当前为 v{cur_rev}，请求基于 v{expected_revision}")
            conn.execute(
                "UPDATE daily_tool_experiences SET status='retired', retired_reason=?, updated_at=?"
                " WHERE id=?",
                (clean_reason, now, experience_id),
            )
            fresh = _fetch_one(conn, experience_id)
        return _public_row(fresh)
    finally:
        conn.close()


def restore_experience(
    settings: Settings,
    experience_id: str,
    *,
    actor: str = "owner",
) -> dict[str, Any]:
    """Restore a retired experience WITHOUT overwriting applies_sha256 (stale check remains intact)."""
    now = _now()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            row = _fetch_one(conn, experience_id)
            if row is None:
                raise NotFound("经验不存在")
            if str(row["status"]) != "retired":
                raise Conflict(f"只有已停用的经验可以恢复（当前状态：{row['status']}）")
            conn.execute(
                "UPDATE daily_tool_experiences SET status='published', retired_reason=NULL,"
                " reviewed_at=?, reviewed_by=?, updated_at=?"
                " WHERE id=?",
                (now, actor, now, experience_id),
            )
            fresh = _fetch_one(conn, experience_id)
        return _public_row(fresh)
    finally:
        conn.close()


def publish_shared_from_personal(
    settings: Settings,
    experience_id: str,
    *,
    body: str | None = None,
    tool_key: str | None = None,
    tool_id: str | None = None,
    package_level: bool = False,
    actor: str = "owner",
) -> dict[str, Any]:
    """User promotes a personal experience to an independent shared copy."""
    now = _now()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            src = _fetch_one(conn, experience_id)
            if src is None:
                raise NotFound("源经验不存在")
            if str(src["scope"] or "shared") != "personal":
                raise InvalidRequest("只有个人经验可以发布为独立共享版本")
            text = validate_experience_body(body if body is not None else str(src["body"]))
            body_hash = _digest(text)
            package_id = str(src["package_id"])
            if package_level:
                resolved_tool_id, applies = None, None
            elif tool_key or tool_id:
                resolved_tool_id, applies = _resolve_tool(conn, package_id, tool_key=tool_key, tool_id=tool_id)
            else:
                resolved_tool_id = src["tool_id"]
                applies = str(src["live_sha256"]) if (src["tool_id"] and src["live_sha256"]) else src["applies_sha256"]

            shared_id = f"ex_{_hex16()}"
            conn.execute(
                "INSERT INTO daily_tool_experiences ("
                " id, package_id, tool_id, applies_sha256, body, body_sha256,"
                " evidence_execution_id, evidence_source, status, reviewed_at, reviewed_by,"
                " created_at, updated_at, persona_id, scope, author_kind, author_persona_id,"
                " source_experience_id, revision"
                ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    shared_id, package_id, resolved_tool_id, applies, text, body_hash,
                    None, str(src["evidence_source"] or "unverified"),
                    "published", now, actor, now, now,
                    None, "shared", "user", src["author_persona_id"] or src["persona_id"],
                    experience_id, 1,
                ),
            )
            fresh = _fetch_one(conn, shared_id)
        return _public_row(fresh)
    finally:
        conn.close()


def unshare_experience(
    settings: Settings,
    experience_id: str,
    *,
    reason: str = "用户撤销共享",
    actor: str = "owner",
) -> dict[str, Any]:
    conn = connect(settings.db_path)
    try:
        row = _fetch_one(conn, experience_id)
        if row is None:
            raise NotFound("经验不存在")
        if str(row["scope"] or "shared") != "shared":
            raise InvalidRequest("该记录不是共享经验")
    finally:
        conn.close()
    return retire_experience(settings, experience_id, reason=reason, actor_kind="user")


def get_experience_detail(
    settings: Settings,
    experience_id: str,
    *,
    for_persona_id: str | None = None,
) -> dict[str, Any]:
    conn = connect(settings.db_path)
    try:
        row = _fetch_one(conn, experience_id)
        if row is None:
            raise NotFound("经验不存在")
        if for_persona_id is not None:
            if str(row["scope"] or "shared") == "personal" and str(row["persona_id"] or "") != str(for_persona_id):
                raise Forbidden("无权查看其他人格的个人经验")
        out = _public_row(row)
        if row["evidence_execution_id"] and (for_persona_id is None or str(row["scope"]) == "personal"):
            ev = conn.execute(
                "SELECT id, tool_name, status, error_code, created_at FROM daily_tool_executions WHERE id=?",
                (row["evidence_execution_id"],),
            ).fetchone()
            if ev is not None:
                out["evidence_summary"] = {
                    "execution_id": str(ev["id"]),
                    "tool_name": str(ev["tool_name"]),
                    "status": str(ev["status"]),
                    "error_code": ev["error_code"],
                    "created_at": str(ev["created_at"]),
                }
        return out
    finally:
        conn.close()


def query_experiences(
    settings: Settings,
    *,
    package_id: str | None = None,
    persona_id: str | None = None,
    tool_name: str | None = None,
    scope: str | None = None,
    status_filter: str = "active",
    query: str | None = None,
    limit: int = 20,
    cursor: int = 0,
    for_persona_id: str | None = None,
) -> dict[str, Any]:
    """Unified filtered & paginated experience reader for both user management and persona tools."""
    if type(limit) is not int or limit < 1 or limit > 50:
        raise InvalidRequest("limit 必须在 1 到 50 之间")
    if type(cursor) is not int or cursor < 0:
        raise InvalidRequest("cursor 必须是非负整数")

    conn = connect(settings.db_path)
    try:
        authorized_tool_ids: set[str] | None = None
        enabled_pkg_ids: set[str] | None = None
        authorized_pkg_ids: set[str] | None = None
        if for_persona_id is not None:
            enabled_pkg_ids = {
                str(r["package_id"])
                for r in conn.execute(
                    "SELECT package_id FROM daily_persona_tool_preferences WHERE persona_id=? AND enabled=1",
                    (for_persona_id,),
                )
            }
            grant_rows = conn.execute(
                "SELECT g.tool_id, t.package_id FROM daily_tool_grants g"
                " JOIN daily_package_tools t ON t.id = g.tool_id"
                " WHERE g.persona_id=? AND g.revoked_at IS NULL"
                " AND t.retired_at IS NULL AND g.approved_sha256 = t.schema_sha256",
                (for_persona_id,),
            ).fetchall()
            authorized_tool_ids = {str(r["tool_id"]) for r in grant_rows}
            authorized_pkg_ids = {str(r["package_id"]) for r in grant_rows}

        sql = (
            "SELECT e.*, t.tool_key AS tool_name, t.schema_sha256 AS live_sha256,"
            " t.retired_at AS tool_retired_at"
            " FROM daily_tool_experiences e"
            " LEFT JOIN daily_package_tools t ON t.id = e.tool_id AND t.package_id = e.package_id"
            " WHERE 1=1"
        )
        params: list[Any] = []
        if package_id:
            sql += " AND e.package_id=?"
            params.append(package_id)
        if for_persona_id is not None:
            sql += " AND (e.scope='shared' OR (e.scope='personal' AND e.persona_id=?))"
            params.append(for_persona_id)
        elif persona_id:
            sql += " AND (e.scope='shared' OR e.persona_id=?)"
            params.append(persona_id)
        if tool_name:
            sql += " AND (t.tool_key=? OR t.remote_name=? OR t.model_alias=? OR e.tool_id IS NULL)"
            params.extend([tool_name, tool_name, tool_name])
        sql += " ORDER BY COALESCE(e.updated_at, e.created_at) DESC, e.rowid DESC"

        q_lower = (query or "").strip().lower()
        filtered: list[dict[str, Any]] = []
        counts = {"personal": 0, "shared": 0, "proposed": 0, "inactive": 0}
        for row in conn.execute(sql, params):
            item = _public_row(row)
            eff = item["effective_status"]
            # Persona-side strict authorization gate BEFORE any status filter (active/all/stale/retired/inactive).
            if for_persona_id is not None:
                if enabled_pkg_ids is None or item["package_id"] not in enabled_pkg_ids:
                    continue
                if item["tool_id"] is not None:
                    if authorized_tool_ids is None or item["tool_id"] not in authorized_tool_ids:
                        continue
                else:
                    if authorized_pkg_ids is None or item["package_id"] not in authorized_pkg_ids:
                        continue
                if item["scope"] == "shared":
                    if item["status"] != "published" or item["is_stale"]:
                        continue

            if q_lower:
                hay = f"{item['body']} {item.get('tool_name') or ''}".lower()
                if q_lower not in hay:
                    continue

            # Track per-tab counts on the authorized, query-matched universe
            if item["status"] == "proposed":
                counts["proposed"] += 1
            elif eff != "published":
                counts["inactive"] += 1
            elif item["scope"] == "personal":
                counts["personal"] += 1
            elif item["scope"] == "shared":
                counts["shared"] += 1

            if scope in _SCOPES and item["scope"] != scope:
                continue

            if status_filter == "active":
                if eff != "published":
                    continue
            elif status_filter == "non_retired":
                if item["status"] not in ("draft", "proposed", "published"):
                    continue
            elif status_filter == "proposed":
                if item["status"] != "proposed":
                    continue
            elif status_filter == "retired":
                if item["status"] not in ("retired", "superseded"):
                    continue
            elif status_filter == "stale":
                if not item["is_stale"]:
                    continue
            elif status_filter == "inactive":
                if eff == "published" or item["status"] == "proposed":
                    continue
            # status_filter == "all": include everything visible

            filtered.append(item)

        total = len(filtered)
        page = filtered[cursor:cursor + limit]
        next_cursor = cursor + len(page) if (cursor + len(page)) < total else None
        return {
            "items": page,
            "total": total,
            "cursor": cursor,
            "next_cursor": next_cursor,
            "has_more": next_cursor is not None,
            "counts": counts,
        }
    finally:
        conn.close()


def published_experience_notes(
    conn: sqlite3.Connection,
    package_id: str,
    limit: int | None = MAX_EXPERIENCE_NOTES,
    *,
    authorized_tools: Mapping[str, str] | None = None,
    target_tool_id: str | None = None,
    persona_id: str | None = None,
) -> list[dict[str, Any]]:
    """Read effective published experiences with strict persona, tool grant, and schema isolation.

    Priority order:
    1. Current persona's tool-specific personal experience
    2. Tool-specific shared experience
    3. Current persona's package-level personal experience
    4. Package-level shared experience
    """
    if persona_id:
        scope_clause = "(e.scope='shared' OR (e.scope='personal' AND e.persona_id=?))"
        params: tuple[Any, ...] = (package_id, persona_id)
    else:
        scope_clause = "e.scope='shared'"
        params = (package_id,)

    rows = conn.execute(
        "SELECT e.id, e.body, e.body_sha256, e.tool_id, e.applies_sha256,"
        " e.scope, e.persona_id, e.evidence_source,"
        " t.tool_key AS tool_name, t.schema_sha256 AS live_sha256, t.retired_at AS tool_retired_at"
        " FROM daily_tool_experiences e"
        " LEFT JOIN daily_package_tools t ON t.id = e.tool_id AND t.package_id = e.package_id"
        f" WHERE e.package_id=? AND e.status='published' AND {scope_clause}"
        " ORDER BY"
        "   CASE WHEN e.tool_id IS NOT NULL THEN 0 ELSE 1 END ASC,"
        "   CASE WHEN e.scope='personal' THEN 0 ELSE 1 END ASC,"
        "   COALESCE(e.updated_at, e.created_at) DESC, e.rowid DESC",
        params,
    ).fetchall()

    notes: list[dict[str, Any]] = []
    seen_bodies: set[str] = set()
    total = 0
    for row in rows:
        body = str(row["body"]).strip()
        if not body or body in seen_bodies:
            continue
        tid = str(row["tool_id"]) if row["tool_id"] is not None else None
        applies_sha = str(row["applies_sha256"]) if row["applies_sha256"] else None
        if tid is not None:
            # 统一使用 _compute_is_stale 判定有效性：工具已退役、缺失适用版本指纹或与当前 Schema 不匹配均不得自动提供
            if _compute_is_stale(row):
                continue
            if authorized_tools is not None:
                auth_sha = authorized_tools.get(tid)
                if auth_sha is None or not applies_sha or auth_sha != applies_sha:
                    continue
            if target_tool_id is not None and tid != target_tool_id:
                continue
        else:
            if authorized_tools is not None and not authorized_tools:
                continue

        if limit is not None:
            if len(notes) >= limit:
                break
            if total + len(body) > MAX_EXPERIENCE_TOTAL_CHARS:
                continue
        notes.append({
            "id": str(row["id"]),
            "scope": str(row["scope"] or "shared"),
            "body": body,
            "body_sha256": str(row["body_sha256"]),
            "tool_id": tid,
            "tool_name": str(row["tool_name"]) if row["tool_name"] is not None else None,
            "applies_sha256": applies_sha,
            "evidence_source": str(row["evidence_source"] or "unverified"),
        })
        seen_bodies.add(body)
        total += len(body)
    return notes
