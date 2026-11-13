"""工具包知识：指南与经验的提议、审核与发布。

为什么要有这一层
----------------
v118 就建了 ``daily_tool_guides`` / ``daily_tool_experiences`` 两张表，但代码只走了一
条捷径：用户在新增/修改工具包时填的 ``instructions`` 直接以 ``status='published'``
落库、``author`` 写死 ``'user'``、``reviewed_by`` 写死 ``'owner'``——没有草稿、没有独
立审核、没有指纹校验。经验表更彻底：一行代码都没接。批 6 把这两张表真正用起来。

三条不变量
----------
1. **AI 只能提议，不能自行发布。** ``author='ai'`` 的记录最多到 ``proposed``；想让模型
   写的东西进入上下文，必须有人显式发布一次。
2. **发布是指纹绑定的。** 发布时同时校验三样东西：库里正文重算出的摘要、库里的
   ``body_sha256``、调用方给的 ``expected_sha256``。三者一致才放行。这挡住两件事——
   「审核的是 A 版、发布的是 B 版」，以及「审核完有人偷偷改正文」。
3. **状态只前进。** ``draft → proposed → published → superseded``；任何非终态都可
   ``retired``（废弃）。已 ``published`` 的记录不能被再次「发布于原状态」，避免历史
   审核记录被静默覆盖。

与旧路径的关系
--------------
``tool_packages._write_guide`` 保持原样：那是「用户在表单里直接写说明」的同步通道，
语义上等于用户给自己发布，不经过 propose 环节。本模块提供的是**异步**通道：AI 或用户
先写草稿/提议，再由人审。两条路径写同一张表，读侧统一走 ``published`` 最新一版。
"""
from __future__ import annotations

import hashlib
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any

from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, InvalidRequest, NotFound

#: 指南正文上限。与 ``tool_packages._MAX_INSTRUCTIONS`` 对齐，避免同一份内容
#: 从一条路径能进、从另一条路径被拒。
GUIDE_MAX_CHARS = 4000
#: 单条经验上限。经验是「一句话教训」，不是第二份指南。
EXPERIENCE_MAX_CHARS = 600
#: 单个包注入的经验条数上限。
MAX_EXPERIENCE_NOTES = 3
#: 单个包注入的经验合计字符上限，防止三条满额经验把指南预算吃掉。
MAX_EXPERIENCE_TOTAL_CHARS = 600

_AUTHORS = ("user", "ai", "system")
_OPEN_STATUSES = ("draft", "proposed")


def _digest(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _hex16() -> str:
    return uuid.uuid4().hex[:16]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _row_package(conn: sqlite3.Connection, package_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT id, name, guide_revision FROM daily_tool_packages"
        " WHERE id=? AND removed_at IS NULL", (package_id,),
    ).fetchone()
    if row is None:
        raise NotFound("工具包不存在")
    return row


def _public_guide(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "package_id": str(row["package_id"]),
        "revision": int(row["revision"]),
        "body": str(row["body"]),
        "body_sha256": str(row["body_sha256"]),
        "author": str(row["author"]),
        "status": str(row["status"]),
        "reviewed_at": row["reviewed_at"],
        "reviewed_by": row["reviewed_by"],
        "created_at": str(row["created_at"]),
    }


def _public_experience(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "package_id": str(row["package_id"]),
        "tool_id": row["tool_id"],
        "applies_sha256": row["applies_sha256"],
        "body": str(row["body"]),
        "body_sha256": str(row["body_sha256"]),
        "evidence_execution_id": row["evidence_execution_id"],
        "status": str(row["status"]),
        "reviewed_at": row["reviewed_at"],
        "reviewed_by": row["reviewed_by"],
        "created_at": str(row["created_at"]),
    }


def _normalize_body(body: str, *, limit: int, label: str) -> str:
    text = (body or "").strip()
    if not text:
        raise InvalidRequest(f"{label}不能为空")
    if len(text) > limit:
        raise InvalidRequest(f"{label}不得超过 {limit} 个字符（当前 {len(text)}）")
    return text


def _resolve_author(author: str, publish_now: bool | None) -> tuple[str, bool]:
    """决定这条知识能不能直接发布。

    ``publish_now=None`` 表示「按作者默认」：人写的自审自发，AI 写的只能提议。
    显式传 ``True`` 时的 AI 请求直接拒绝，不给调用方留「忘了传」的口子。
    """
    if author not in _AUTHORS:
        raise InvalidRequest(f"作者只能是 {'/'.join(_AUTHORS)}")
    if publish_now is None:
        publish_now = author != "ai"
    if author == "ai" and publish_now:
        raise InvalidRequest(
            "AI 不能自行发布知识，只能提交提议；请先 propose 再由人审核发布"
        )
    return author, bool(publish_now)


# ------------------------------------------------------------------------ 指南：提议


def propose_guide(
    settings: Settings,
    package_id: str,
    body: str,
    *,
    author: str = "user",
    actor: str = "owner",
    publish_now: bool | None = None,
) -> dict[str, Any]:
    """新增一版指南。返回新记录。

    直接发布的路径（``publish_now=True``）会先把旧的 ``published`` 置为
    ``superseded``，保证任何时刻至多一版有效。
    """
    text = _normalize_body(body, limit=GUIDE_MAX_CHARS, label="指南正文")
    author, publish_now = _resolve_author(author, publish_now)
    now = _now()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            package = _row_package(conn, package_id)
            top = conn.execute(
                "SELECT COALESCE(MAX(revision), 0) AS revision FROM daily_tool_guides"
                " WHERE package_id=?", (package_id,),
            ).fetchone()
            revision = int(top["revision"]) + 1
            status = "published" if publish_now else "proposed"
            if publish_now:
                conn.execute(
                    "UPDATE daily_tool_guides SET status='superseded', reviewed_at=?"
                    " WHERE package_id=? AND status='published'", (now, package_id),
                )
            guide_id = f"gd_{_hex16()}"
            conn.execute(
                "INSERT INTO daily_tool_guides (id, package_id, revision, body, body_sha256,"
                " author, status, reviewed_at, reviewed_by, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (guide_id, package_id, revision, text, _digest(text), author, status,
                 now if publish_now else None, actor if publish_now else None, now),
            )
            if publish_now:
                conn.execute(
                    "UPDATE daily_tool_packages SET guide_revision=?, updated_at=?"
                    " WHERE id=?", (revision, now, package_id),
                )
            row = conn.execute(
                "SELECT * FROM daily_tool_guides WHERE id=?", (guide_id,),
            ).fetchone()
        return _public_guide(row)
    finally:
        conn.close()


def review_guide(
    settings: Settings,
    guide_id: str,
    *,
    publish: bool,
    actor: str,
    expected_sha256: str,
) -> dict[str, Any]:
    """审核一条指南。``publish=False`` 即废弃（``retired``）。

    ``expected_sha256`` 是调用方在界面上看到的那一版正文的摘要。三者不一致一律拒绝，
    并明确指出是「正文被改过」还是「你看的不是这一版」。
    """
    if not isinstance(expected_sha256, str) or len(expected_sha256) != 64:
        raise InvalidRequest("缺少或格式不对的正文摘要，无法校验审核对象")
    now = _now()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            row = conn.execute(
                "SELECT * FROM daily_tool_guides WHERE id=?", (guide_id,),
            ).fetchone()
            if row is None:
                raise NotFound("指南不存在")
            status = str(row["status"])
            if status not in _OPEN_STATUSES:
                raise Conflict(f"这条指南当前是 {status}，不能再审核")
            actual = _digest(str(row["body"]))
            if actual != str(row["body_sha256"]):
                raise Conflict("正文与登记摘要不一致：这条记录被修改过，请重新提交")
            if actual != expected_sha256:
                raise Conflict("待审核内容已变化，请刷新后重新审核")
            if publish:
                conn.execute(
                    "UPDATE daily_tool_guides SET status='superseded', reviewed_at=?"
                    " WHERE package_id=? AND status='published' AND id<>?",
                    (now, row["package_id"], guide_id),
                )
                conn.execute(
                    "UPDATE daily_tool_guides SET status='published', reviewed_at=?,"
                    " reviewed_by=? WHERE id=?", (now, actor, guide_id),
                )
                conn.execute(
                    "UPDATE daily_tool_packages SET guide_revision=?, updated_at=?"
                    " WHERE id=?", (int(row["revision"]), now, row["package_id"]),
                )
            else:
                conn.execute(
                    "UPDATE daily_tool_guides SET status='retired', reviewed_at=?,"
                    " reviewed_by=? WHERE id=?", (now, actor, guide_id),
                )
            fresh = conn.execute(
                "SELECT * FROM daily_tool_guides WHERE id=?", (guide_id,),
            ).fetchone()
        return _public_guide(fresh)
    finally:
        conn.close()


def list_guides(
    settings: Settings, package_id: str, *, include_all: bool = False,
) -> list[dict[str, Any]]:
    conn = connect(settings.db_path)
    try:
        _row_package(conn, package_id)
        sql = "SELECT * FROM daily_tool_guides WHERE package_id=?"
        if not include_all:
            sql += " AND status IN ('draft','proposed','published')"
        sql += " ORDER BY revision DESC"
        return [_public_guide(row) for row in conn.execute(sql, (package_id,))]
    finally:
        conn.close()


# ------------------------------------------------------------------------ 经验


def propose_experience(
    settings: Settings,
    package_id: str,
    body: str,
    *,
    tool_key: str | None = None,
    tool_id: str | None = None,
    author: str = "user",
    actor: str = "owner",
    evidence_execution_id: str | None = None,
    publish_now: bool | None = None,
) -> dict[str, Any]:
    """新增一条经验。

    经验绑定到「具体工具 + 那一版 Schema 摘要」：``applies_sha256`` 记的是工具定义的
    摘要，工具升级后旧经验仍留在库里，但注入侧可以据此判断是否还适用。
    """
    text = _normalize_body(body, limit=EXPERIENCE_MAX_CHARS, label="经验正文")
    author, publish_now = _resolve_author(author, publish_now)
    now = _now()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            _row_package(conn, package_id)
            resolved_tool_id: str | None = None
            applies: str | None = None
            if tool_key:
                tool = conn.execute(
                    "SELECT id, schema_sha256 FROM daily_package_tools"
                    " WHERE package_id=? AND tool_key=? AND retired_at IS NULL",
                    (package_id, tool_key),
                ).fetchone()
                if tool is None:
                    raise NotFound("这个包里没有该工具")
                resolved_tool_id = str(tool["id"])
                applies = str(tool["schema_sha256"])
            elif tool_id:
                tool = conn.execute(
                    "SELECT id, schema_sha256 FROM daily_package_tools"
                    " WHERE id=? AND package_id=? AND retired_at IS NULL",
                    (tool_id, package_id),
                ).fetchone()
                if tool is None:
                    raise NotFound("这个包里没有该工具")
                resolved_tool_id = str(tool["id"])
                applies = str(tool["schema_sha256"])
            experience_id = f"ex_{_hex16()}"
            status = "published" if publish_now else "proposed"
            conn.execute(
                "INSERT INTO daily_tool_experiences (id, package_id, tool_id, applies_sha256,"
                " body, body_sha256, evidence_execution_id, status, reviewed_at, reviewed_by,"
                " created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (experience_id, package_id, resolved_tool_id, applies, text, _digest(text),
                 evidence_execution_id, status, now if publish_now else None,
                 actor if publish_now else None, now),
            )
            row = conn.execute(
                "SELECT * FROM daily_tool_experiences WHERE id=?", (experience_id,),
            ).fetchone()
        return _public_experience(row)
    finally:
        conn.close()


def review_experience(
    settings: Settings,
    experience_id: str,
    *,
    publish: bool,
    actor: str,
    expected_sha256: str,
) -> dict[str, Any]:
    """审核一条经验。校验规则与指南完全一致（同一条不变量，不搞两套）。"""
    if not isinstance(expected_sha256, str) or len(expected_sha256) != 64:
        raise InvalidRequest("缺少或格式不对的正文摘要，无法校验审核对象")
    now = _now()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            row = conn.execute(
                "SELECT * FROM daily_tool_experiences WHERE id=?", (experience_id,),
            ).fetchone()
            if row is None:
                raise NotFound("经验不存在")
            status = str(row["status"])
            if status not in _OPEN_STATUSES:
                raise Conflict(f"这条经验当前是 {status}，不能再审核")
            actual = _digest(str(row["body"]))
            if actual != str(row["body_sha256"]):
                raise Conflict("正文与登记摘要不一致：这条记录被修改过，请重新提交")
            if actual != expected_sha256:
                raise Conflict("待审核内容已变化，请刷新后重新审核")
            conn.execute(
                "UPDATE daily_tool_experiences SET status=?, reviewed_at=?, reviewed_by=?"
                " WHERE id=?",
                ("published" if publish else "retired", now, actor, experience_id),
            )
            fresh = conn.execute(
                "SELECT * FROM daily_tool_experiences WHERE id=?", (experience_id,),
            ).fetchone()
        return _public_experience(fresh)
    finally:
        conn.close()


def list_experiences(
    settings: Settings, package_id: str, *, include_all: bool = False,
) -> list[dict[str, Any]]:
    conn = connect(settings.db_path)
    try:
        _row_package(conn, package_id)
        sql = "SELECT * FROM daily_tool_experiences WHERE package_id=?"
        if not include_all:
            sql += " AND status IN ('draft','proposed','published')"
        sql += " ORDER BY created_at DESC"
        return [_public_experience(row) for row in conn.execute(sql, (package_id,))]
    finally:
        conn.close()


# ------------------------------------------------------------------ 注入侧只读接口


def published_experience_notes(
    conn: sqlite3.Connection, package_id: str, limit: int = MAX_EXPERIENCE_NOTES,
) -> list[dict[str, Any]]:
    """取要注入的经验。按注入上限裁剪，并守住合计字符数。

    只取 ``published``——``proposed`` 里的东西是待审的，绝不能悄悄进上下文，否则
    「AI 只能提议」这条不变量就白写了。
    """
    rows = conn.execute(
        "SELECT id, body, body_sha256, tool_id FROM daily_tool_experiences"
        " WHERE package_id=? AND status='published' ORDER BY created_at DESC",
        (package_id,),
    ).fetchall()
    notes: list[dict[str, Any]] = []
    total = 0
    for row in rows:
        body = str(row["body"]).strip()
        if not body:
            continue
        if len(notes) >= limit:
            break
        if total + len(body) > MAX_EXPERIENCE_TOTAL_CHARS:
            break
        notes.append({
            "id": str(row["id"]),
            "body": body,
            "body_sha256": str(row["body_sha256"]),
            "tool_id": row["tool_id"],
        })
        total += len(body)
    return notes


def injection_snapshot(
    settings: Settings, package_id: str,
) -> dict[str, Any]:
    """当前真正会注入的内容快照，供回合事件留痕与事后对账。

    记的是「实际生效的那一版」的摘要，不是「库里有几行」——后者对验证毫无意义。
    """
    conn = connect(settings.db_path)
    try:
        guide = conn.execute(
            "SELECT revision, body, body_sha256 FROM daily_tool_guides"
            " WHERE package_id=? AND status='published' ORDER BY revision DESC LIMIT 1",
            (package_id,),
        ).fetchone()
        notes = published_experience_notes(conn, package_id)
    finally:
        conn.close()
    guide_body = str(guide["body"]) if guide else ""
    return {
        "package_id": package_id,
        "guide_revision": int(guide["revision"]) if guide else 0,
        "guide_sha256": str(guide["body_sha256"]) if guide else "",
        "guide_chars": len(guide_body),
        "experiences": [
            {"id": note["id"], "sha256": note["body_sha256"], "chars": len(note["body"])}
            for note in notes
        ],
        "total_chars": len(guide_body) + sum(len(note["body"]) for note in notes),
    }
