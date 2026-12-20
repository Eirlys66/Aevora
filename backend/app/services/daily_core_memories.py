"""T4 核心记忆：版本化 Markdown、人格隔离、有限常驻与延迟评估。"""

from __future__ import annotations

from . import daily_memory_store

from . import memory_prompts

import hashlib
import json
import logging
import re
from contextlib import nullcontext
from typing import Any, Callable

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, InvalidRequest, NotFound, ServiceUnavailable
from ..ids import canonical_digest, new_id

_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,95}$")
log = logging.getLogger("aevora.daily.core_memory")


def _event(conn, core_memory_id: str | None, persona_id: str, event_type: str,
           payload: dict[str, Any]) -> None:
    conn.execute(
        "INSERT INTO daily_core_memory_events "
        "(core_memory_id,persona_id,type,payload,created_at) VALUES (?,?,?,?,?)",
        (core_memory_id, persona_id, event_type,
         json.dumps(payload, ensure_ascii=False, sort_keys=True), utcnow_iso()),
    )


def _validate_t3_ids(conn, persona_id: str, t3_ids: list[str]) -> list[str]:
    if not isinstance(t3_ids, list):
        raise InvalidRequest("T3 关联必须是列表；也可以不关联 T3")
    ordered = list(dict.fromkeys(t3_ids))
    if len(ordered) != len(t3_ids):
        raise InvalidRequest("T3 关联不能重复")
    for t3_id in ordered:
        row = conn.execute(
            "SELECT 1 FROM daily_self_awareness WHERE id=? AND persona_id=? "
            "AND status IN ('active','inactive','archived')",
            (t3_id, persona_id),
        ).fetchone()
        if row is None:
            raise InvalidRequest(f"T3 {t3_id} 不存在或不属于当前人格")
    return ordered


def _read_body(settings: Settings, row) -> str:
    try:
        path = daily_memory_store._resolve_memory_path(
            daily_memory_store._memory_root(settings), str(row["relative_path"])
        )
        data = path.read_bytes()
    except (OSError, daily_memory_store.PathSecurityError) as exc:
        raise ServiceUnavailable("T4 正文文件缺失或路径不安全；已保留现场") from exc
    if hashlib.sha256(data).hexdigest() != str(row["sha256"]):
        raise ServiceUnavailable("T4 正文与索引校验值不一致；已保留现场")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ServiceUnavailable("T4 正文不是有效 UTF-8；已保留现场") from exc


def _save_revision(
    settings: Settings, persona_id: str, title: str, body: str, idempotency_key: str,
    t3_ids: list[str], *, entity_id: str | None = None, expected_revision_id: str | None = None,
    edit_actor: str | None = None,
    _prepared: daily_memory_store.PreparedRevision | None = None,
    _conn=None,
) -> dict[str, Any]:
    # 批次调用方持有整个发布事务；独立写入仍使用原有恢复流程。
    if _conn is not None and not _conn.in_transaction:
        raise RuntimeError("共享写连接必须已开启事务")
    title = " ".join(str(title).split()).strip()
    body = str(body).strip()
    key = str(idempotency_key or "").strip()
    if not title or len(title) > 200:
        raise InvalidRequest("T4 标题不能为空且不得超过 200 个字符")
    if not body or len(body) > 100_000:
        raise InvalidRequest("T4 第一人称正文不能为空且不得超过 100000 个字符")
    if not re.search(r"(?<!自)我|\b(?:I|me|my|mine)\b", body, flags=re.IGNORECASE):
        raise InvalidRequest("T4 正文必须使用第一人称视角")
    if len(key) < 8 or len(key) > 128:
        raise InvalidRequest("幂等键长度必须为 8 至 128 个字符")
    if not _ID_RE.fullmatch(persona_id) or (entity_id and not _ID_RE.fullmatch(entity_id)):
        raise InvalidRequest("人格或 T4 ID 不适用于安全存储路径")
    content = f"# {title}\n\n{body}\n"
    content_bytes = content.encode("utf-8")
    sha256 = hashlib.sha256(content_bytes).hexdigest()
    if _conn is not None and _prepared is None:
        raise RuntimeError('批次产品必须在发布事务前准备正文文件')
    if _prepared is not None and (
        _conn is None or entity_id is not None or _prepared.kind != 't4'
        or _prepared.persona_id != persona_id or _prepared.sha256 != sha256
    ):
        raise RuntimeError('预写产物与本次版本不一致')
    digest = canonical_digest({"entity_id": entity_id, "title": title, "body": body,
                               "t3_ids": t3_ids, "expected_revision_id": expected_revision_id,
                               **({"edit_actor": edit_actor} if edit_actor else {})})
    conn = _conn if _conn is not None else connect(settings.db_path)
    try:
        with (nullcontext(conn) if _conn is not None else tx(conn)):
            if conn.execute("SELECT 1 FROM daily_personas WHERE id=? AND status='active'", (persona_id,)).fetchone() is None:
                raise NotFound("人格不存在或已归档")
            prior = conn.execute(
                "SELECT id,core_memory_id,state,request_digest FROM daily_core_memory_revisions "
                "WHERE persona_id=? AND idempotency_key=?", (persona_id, key),
            ).fetchone()
            if prior is not None:
                if prior["request_digest"] != digest or (entity_id and entity_id != prior["core_memory_id"]):
                    raise Conflict("相同幂等键不能用于不同的 T4 操作")
                if prior["state"] == "pending":
                    raise Conflict("T4 版本待恢复；不会覆盖现场")
                if prior["state"] == "inconsistent":
                    raise Conflict("T4 版本不一致；请先检查存储状态")
                return ({"id": str(prior["core_memory_id"]), "revision_id": str(prior["id"])}
                        if _conn is not None else read_core_memory(settings, str(prior["core_memory_id"])))

            linked_t3 = _validate_t3_ids(conn, persona_id, t3_ids)
            now = utcnow_iso()
            is_new = entity_id is None
            if is_new:
                entity_id = _prepared.entity_id if _prepared else new_id("t4")
                resident_count = int(conn.execute(
                    "SELECT COUNT(*) FROM daily_core_memories WHERE persona_id=? "
                    "AND status='active' AND residency_state='resident'", (persona_id,),
                ).fetchone()[0])
                residency = "resident" if resident_count < settings.core_memory_resident_limit else "pending_review"
                conn.execute(
                    "INSERT INTO daily_core_memories "
                    "(id,persona_id,title,status,residency_state,created_at,updated_at) "
                    "VALUES (?,?,?,'active',?,?,?)", (entity_id, persona_id, title, residency, now, now),
                )
                if residency == "pending_review":
                    conn.execute(
                        "INSERT INTO daily_core_residency_state "
                        "(persona_id,pending_generation,last_attempt_pending_generation,updated_at) "
                        "VALUES (?,1,0,?) ON CONFLICT(persona_id) DO UPDATE SET "
                        "pending_generation=daily_core_residency_state.pending_generation+1,"
                        "updated_at=excluded.updated_at",
                        (persona_id, now),
                    )
                _event(conn, entity_id, persona_id, "daily.core_memory.created",
                       {"residency_state": residency, "t3_count": len(linked_t3)})
            else:
                row = conn.execute(
                    "SELECT status,current_revision_id FROM daily_core_memories WHERE id=? AND persona_id=?",
                    (entity_id, persona_id),
                ).fetchone()
                if row is None or row["status"] != "active":
                    raise NotFound("当前人格下没有可更新的 T4")
                if row["current_revision_id"] != expected_revision_id:
                    raise Conflict("T4 已更新；请重新读取后再修改")
                if conn.execute(
                    "SELECT 1 FROM daily_core_memory_revisions WHERE core_memory_id=? AND state='pending'",
                    (entity_id,),
                ).fetchone():
                    raise Conflict("该 T4 有待恢复版本，不能并发更新")

            revision_no = int(conn.execute(
                "SELECT COALESCE(MAX(revision_no),0)+1 FROM daily_core_memory_revisions WHERE core_memory_id=?",
                (entity_id,),
            ).fetchone()[0])
            revision_id = _prepared.revision_id if _prepared else new_id("t4rev")
            relative_path = f"personas/{persona_id}/core-memories/{entity_id}/revisions/{revision_no:06d}.md"
            if _prepared:
                relative_path = _prepared.relative_path
            conn.execute(
                "INSERT INTO daily_core_memory_revisions "
                "(id,core_memory_id,persona_id,revision_no,title,relative_path,sha256,body_chars,"
                "request_digest,idempotency_key,state,created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,'pending',?)",
                (revision_id, entity_id, persona_id, revision_no, title, relative_path,
                 sha256, len(body), digest, key, now),
            )
            conn.execute("UPDATE daily_core_memory_revisions SET edit_actor=? WHERE id=?", (edit_actor or 'assistant', revision_id))
            if is_new:
                for t3_id in linked_t3:
                    conn.execute(
                        "INSERT INTO daily_core_memory_t3_links (core_memory_id,t3_id,persona_id,created_at) "
                        "VALUES (?,?,?,?)", (entity_id, t3_id, persona_id, now),
                    )
            _event(conn, entity_id, persona_id, "daily.core_memory.revision_prepared",
                   {"revision_no": revision_no, "body_chars": len(body), "t3_count": len(linked_t3),
                    **{"edit_actor": edit_actor or "assistant", "revision_id": revision_id}})
        if _prepared is None:
            daily_memory_store._atomic_write(daily_memory_store._memory_root(settings), relative_path, content, sha256)
        with (nullcontext(conn) if _conn is not None else tx(conn)):
            revision = conn.execute(
                "SELECT state FROM daily_core_memory_revisions WHERE id=?", (revision_id,),
            ).fetchone()
            if revision is None:
                raise NotFound("T4 待提交版本不存在")
            if revision["state"] == "pending":
                prior = conn.execute(
                    "SELECT current_revision_id FROM daily_core_memories WHERE id=?", (entity_id,),
                ).fetchone()[0]
                if prior:
                    conn.execute("UPDATE daily_core_memory_revisions SET state='superseded' WHERE id=? AND state='current'", (prior,))
                conn.execute("UPDATE daily_core_memory_revisions SET state='current' WHERE id=?", (revision_id,))
                conn.execute(
                    "UPDATE daily_core_memories SET title=?,current_revision_id=?,updated_at=? WHERE id=?",
                    (title, revision_id, utcnow_iso(), entity_id),
                )
                _event(conn, entity_id, persona_id, "daily.core_memory.revision_committed",
                       {"revision_no": revision_no})
        return ({"id": str(entity_id), "revision_id": revision_id} if _conn is not None
                else read_core_memory(settings, str(entity_id)))
    finally:
        if _conn is None:
            conn.close()


def create_core_memory(settings: Settings, persona_id: str, title: str, body: str,
                       t3_ids: list[str], idempotency_key: str) -> dict[str, Any]:
    result = _save_revision(settings, persona_id, title, body, idempotency_key, t3_ids)
    conn = connect(settings.db_path)
    try:
        pending_count = int(conn.execute(
            "SELECT COUNT(*) FROM daily_core_memories WHERE persona_id=? AND status='active' "
            "AND residency_state='pending_review'", (persona_id,),
        ).fetchone()[0])
    finally:
        conn.close()
    result["pending_review_count"] = pending_count
    result["residency_review_warning"] = (
        "hard_line" if pending_count >= settings.core_memory_pending_hard_limit else
        "soft_line" if pending_count >= settings.core_memory_pending_soft_limit else None
    )
    if result["residency_review_warning"]:
        result["assistant_instruction"] = (
            "T4 已成功保存。请优先在本轮说明需要整理常驻 T4；保存已完成，不要要求用户重发。"
            "由对话模型负责评估常驻集合。" if result["residency_review_warning"] == "hard_line" else
            "T4 已成功保存。待评估数量达到软线，请提醒需要安排 T4 常驻整理；不要撤销此次保存。"
        )
    return result


def revise_core_memory(settings: Settings, entity_id: str, persona_id: str, title: str,
                        body: str, expected_revision_id: str, idempotency_key: str) -> dict[str, Any]:
    return _save_revision(settings, persona_id, title, body, idempotency_key, [],
                           entity_id=entity_id, expected_revision_id=expected_revision_id)


def _current_row(conn, entity_id: str, persona_id: str | None = None):
    row = conn.execute(
        "SELECT * FROM daily_core_memories WHERE id=? AND (? IS NULL OR persona_id=?)",
        (entity_id, persona_id, persona_id),
    ).fetchone()
    if row is None:
        raise NotFound("核心记忆不存在")
    if row["status"] not in {"active", "archived"} or not row["current_revision_id"]:
        raise Conflict("核心记忆当前不可读取")
    return row


def read_core_memory(settings: Settings, entity_id: str, persona_id: str | None = None) -> dict[str, Any]:
    conn = connect(settings.db_path)
    try:
        row = _current_row(conn, entity_id, persona_id)
        revision = conn.execute(
            "SELECT * FROM daily_core_memory_revisions WHERE id=? AND core_memory_id=?",
            (row["current_revision_id"], entity_id),
        ).fetchone()
        if revision is None or revision["state"] != "current":
            raise ServiceUnavailable("核心记忆版本指针不一致；已保留现场")
        links = [dict(item) for item in conn.execute(
            "SELECT link.t3_id,t3.title,t3.status FROM daily_core_memory_t3_links link "
            "JOIN daily_self_awareness t3 ON t3.id=link.t3_id "
            "WHERE link.core_memory_id=? ORDER BY link.created_at,link.t3_id", (entity_id,),
        ).fetchall()]
        body = _read_body(settings, revision)
        return {"id": entity_id, "persona_id": row["persona_id"], "title": revision["title"],
                "status": row["status"], "residency_state": row["residency_state"],
                "revision_id": revision["id"], "revision_no": revision["revision_no"],
                "created_at": revision["created_at"], "markdown": body,
                "t3_links": links}
    finally:
        conn.close()


def list_core_memory_revisions(settings: Settings, entity_id: str) -> list[dict[str, Any]]:
    conn = connect(settings.db_path)
    try:
        _current_row(conn, entity_id)
        rows = conn.execute(
            "SELECT id,revision_no,title,state,created_at,body_chars FROM daily_core_memory_revisions "
            "WHERE core_memory_id=? AND state IN ('current','superseded') ORDER BY revision_no DESC",
            (entity_id,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def recover_pending(settings: Settings) -> list[str]:
    conn = connect(settings.db_path)
    try:
        pending = [dict(row) for row in conn.execute(
            "SELECT id,core_memory_id,persona_id,relative_path,sha256 FROM daily_core_memory_revisions "
            "WHERE state='pending' ORDER BY created_at,id"
        ).fetchall()]
    finally:
        conn.close()
    recovered: list[str] = []
    for row in pending:
        try:
            path = daily_memory_store._resolve_memory_path(
                daily_memory_store._memory_root(settings), str(row["relative_path"])
            )
            data = path.read_bytes()
        except (OSError, daily_memory_store.PathSecurityError):
            continue
        if hashlib.sha256(data).hexdigest() != str(row["sha256"]):
            continue
        conn = connect(settings.db_path)
        try:
            with tx(conn):
                entity = conn.execute(
                    "SELECT current_revision_id FROM daily_core_memories WHERE id=?", (row["core_memory_id"],),
                ).fetchone()
                revision = conn.execute(
                    "SELECT * FROM daily_core_memory_revisions WHERE id=? AND state='pending'", (row["id"],),
                ).fetchone()
                if entity is None or revision is None:
                    continue
                if entity["current_revision_id"]:
                    conn.execute(
                        "UPDATE daily_core_memory_revisions SET state='superseded' "
                        "WHERE id=? AND state='current'", (entity["current_revision_id"],),
                    )
                conn.execute("UPDATE daily_core_memory_revisions SET state='current' WHERE id=?", (row["id"],))
                conn.execute(
                    "UPDATE daily_core_memories SET title=?,current_revision_id=?,updated_at=? WHERE id=?",
                    (revision["title"], row["id"], utcnow_iso(), row["core_memory_id"]),
                )
                _event(conn, str(row["core_memory_id"]), str(row["persona_id"]),
                       "daily.core_memory.revision_recovered", {"sha256_verified": True})
            recovered.append(str(row["id"]))
        finally:
            conn.close()
    return recovered


def list_core_memories(settings: Settings, persona_id: str, *, include_deleted: bool = False) -> dict[str, Any]:
    conn = connect(settings.db_path)
    try:
        if conn.execute("SELECT 1 FROM daily_personas WHERE id=?", (persona_id,)).fetchone() is None:
            raise NotFound("人格不存在")
        statuses = "" if include_deleted else "AND memory.status IN ('active','archived')"
        rows = conn.execute(
            "SELECT memory.id,memory.title,memory.status,memory.residency_state,memory.updated_at,"
            "revision.id AS revision_id,revision.revision_no,"
            "(SELECT COUNT(*) FROM daily_core_memory_t3_links link WHERE link.core_memory_id=memory.id) AS t3_count "
            "FROM daily_core_memories memory LEFT JOIN daily_core_memory_revisions revision "
            "ON revision.id=memory.current_revision_id "
            f"WHERE memory.persona_id=? {statuses} ORDER BY "
            "CASE memory.residency_state WHEN 'resident' THEN 0 WHEN 'pending_review' THEN 1 ELSE 2 END,"
            "memory.updated_at DESC,memory.id", (persona_id,),
        ).fetchall()
        pending = int(conn.execute(
            "SELECT COUNT(*) FROM daily_core_memories WHERE persona_id=? AND status='active' "
            "AND residency_state='pending_review'", (persona_id,),
        ).fetchone()[0])
        return {"core_memories": [dict(row) for row in rows], "resident_limit": settings.core_memory_resident_limit,
                "review_batch_size": settings.core_memory_review_batch_size,
                "pending_review_count": pending}
    finally:
        conn.close()


def add_t3_links(settings: Settings, entity_id: str, persona_id: str, t3_ids: list[str]) -> dict[str, Any]:
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            _current_row(conn, entity_id, persona_id)
            ordered = _validate_t3_ids(conn, persona_id, t3_ids)
            now = utcnow_iso()
            for t3_id in ordered:
                conn.execute(
                    "INSERT OR IGNORE INTO daily_core_memory_t3_links "
                    "(core_memory_id,t3_id,persona_id,created_at) VALUES (?,?,?,?)",
                    (entity_id, t3_id, persona_id, now),
                )
            _event(conn, entity_id, persona_id, "daily.core_memory.t3_links_added", {"t3_ids": ordered})
    finally:
        conn.close()
    return read_core_memory(settings, entity_id, persona_id)


def delete_core_memory(settings: Settings, entity_id: str, persona_id: str) -> dict[str, Any]:
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            row = _current_row(conn, entity_id, persona_id)
            conn.execute(
                "UPDATE daily_core_memories SET status='deleted',residency_state='nonresident',updated_at=? WHERE id=?",
                (now, entity_id),
            )
            _sync_linked_t3_recall_index(conn, settings, entity_id)
            _event(conn, entity_id, persona_id, "daily.core_memory.deleted",
                   {"previous_residency_state": row["residency_state"], "markdown_retained": True})
    finally:
        conn.close()
    return {"id": entity_id, "status": "deleted", "markdown_retained": True}


def merge_core_memories(settings: Settings, target_id: str, persona_id: str, source_ids: list[str],
                        title: str, body: str, idempotency_key: str,
                        expected_revision_id: str) -> dict[str, Any]:
    source_ids = list(dict.fromkeys(source_ids))
    if not source_ids or len(source_ids) > 20 or target_id in source_ids:
        raise InvalidRequest("合并至少指定 1 条、最多 20 条不同来源，且不能包含目标自身")
    conn = connect(settings.db_path)
    try:
        _current_row(conn, target_id, persona_id)
        t3_ids = [str(row[0]) for row in conn.execute(
            "SELECT t3_id FROM daily_core_memory_t3_links WHERE core_memory_id=? ORDER BY t3_id", (target_id,),
        ).fetchall()]
        for source_id in source_ids:
            source = _current_row(conn, source_id, persona_id)
            del source
            t3_ids.extend(str(row[0]) for row in conn.execute(
                "SELECT t3_id FROM daily_core_memory_t3_links WHERE core_memory_id=? ORDER BY t3_id", (source_id,),
            ).fetchall())
    finally:
        conn.close()
    result = revise_core_memory(settings, target_id, persona_id, title, body,
                                expected_revision_id, idempotency_key)
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            now = utcnow_iso()
            for t3_id in dict.fromkeys(t3_ids):
                conn.execute(
                    "INSERT OR IGNORE INTO daily_core_memory_t3_links "
                    "(core_memory_id,t3_id,persona_id,created_at) VALUES (?,?,?,?)",
                    (target_id, t3_id, persona_id, now),
                )
            for source_id in source_ids:
                row = _current_row(conn, source_id, persona_id)
                conn.execute(
                    "UPDATE daily_core_memories SET status='archived',residency_state='nonresident',updated_at=? WHERE id=?",
                    (now, source_id),
                )
                _event(conn, source_id, persona_id, "daily.core_memory.merged_into",
                       {"target_id": target_id, "previous_residency_state": row["residency_state"]})
            _event(conn, target_id, persona_id, "daily.core_memory.merge_completed",
                   {"source_ids": source_ids, "t3_links_preserved": list(dict.fromkeys(t3_ids))})
    finally:
        conn.close()
    return read_core_memory(settings, target_id, persona_id)


def _sync_linked_t3_recall_index(conn, settings: Settings, core_memory_id: str) -> None:
    """当 T4 常驻状态或生命周期变动时，同步关联 T3 的召回索引（升格常驻摘除，非驻恢复）。"""
    rows = conn.execute(
        "SELECT t3_id FROM daily_core_memory_t3_links WHERE core_memory_id=?",
        (core_memory_id,),
    ).fetchall()
    if not rows:
        return
    from . import daily_recall_index
    for r in rows:
        daily_recall_index.enqueue_for_self_awareness(conn, settings, str(r["t3_id"]))


def load_resident_context(settings: Settings, persona_id: str) -> tuple[str, list[str]]:
    """Return bounded always-on T4 text; no emotion-card reads or atomic/T3 tool-budget use."""
    conn = connect(settings.db_path)
    try:
        rows = conn.execute(
            "SELECT memory.id,memory.title,revision.* FROM daily_core_memories memory "
            "JOIN daily_core_memory_revisions revision ON revision.id=memory.current_revision_id "
            "WHERE memory.persona_id=? AND memory.status='active' AND memory.residency_state='resident' "
            "AND revision.state='current' ORDER BY memory.created_at,memory.id",
            (persona_id,),
        ).fetchall()
        parts: list[str] = []
        selected: list[str] = []
        header = ("你在长期相处中沉淀下来的自我认知（常驻 T4，作为内在认知的延续；具体经历以记忆和原话为准）：\n")
        remaining = max(0, settings.core_memory_resident_chars - len(header))
        for row in rows:
            if remaining <= 0 or len(selected) >= settings.core_memory_resident_limit:
                break
            body = _read_body(settings, row)
            excerpt = body[:min(settings.core_memory_entry_chars, remaining)]
            block = json.dumps({"core_memory_id": row["id"], "title": row["title"],
                                "first_person_core": excerpt,
                                "truncated": len(excerpt) < len(body)},
                               ensure_ascii=False, separators=(",", ":"))
            if len(block) > remaining:
                block = json.dumps({"core_memory_id": row["id"], "title": row["title"],
                                    "first_person_core": ""}, ensure_ascii=False, separators=(",", ":"))
                if len(block) > remaining:
                    break
            parts.append(block)
            selected.append(str(row["id"]))
            remaining -= len(block)
        if not parts:
            return "", []
        text = header + "\n".join(parts)
        return text, selected
    finally:
        conn.close()


def has_residency_review_due(settings: Settings, persona_id: str, *, force: bool = False) -> bool:
    """Fast check whether a T4 residency review is due before resolving model profiles."""
    conn = connect(settings.db_path)
    try:
        pending_count = int(conn.execute(
            "SELECT COUNT(*) FROM daily_core_memories WHERE persona_id=? AND status='active' "
            "AND residency_state='pending_review'", (persona_id,),
        ).fetchone()[0])
        if not pending_count:
            return False
        if force:
            return True
        state = conn.execute(
            "SELECT pending_generation,last_attempt_pending_generation "
            "FROM daily_core_residency_state WHERE persona_id=?",
            (persona_id,),
        ).fetchone()
        generation = 0 if state is None else int(state["pending_generation"])
        last_attempt = 0 if state is None else int(state["last_attempt_pending_generation"])
        return generation - last_attempt >= settings.core_memory_review_batch_size
    finally:
        conn.close()


def review_if_due(settings: Settings, persona_id: str, profile: dict[str, str],
                  request_model: Callable[..., dict[str, Any]], *, force: bool = False,
                  persona_context: str = "") -> dict[str, Any]:
    """Batch-select the resident T4 set. Previously displaced T4s never re-enter this pool."""
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            pending_count = int(conn.execute(
                "SELECT COUNT(*) FROM daily_core_memories WHERE persona_id=? AND status='active' "
                "AND residency_state='pending_review'", (persona_id,),
            ).fetchone()[0])
            if not pending_count:
                return {"reviewed": False, "reason": "no_pending"}
            state = conn.execute(
                "SELECT pending_generation,last_attempt_pending_generation "
                "FROM daily_core_residency_state WHERE persona_id=?",
                (persona_id,),
            ).fetchone()
            generation = 0 if state is None else int(state["pending_generation"])
            last_attempt = 0 if state is None else int(state["last_attempt_pending_generation"])
            if not force and generation - last_attempt < settings.core_memory_review_batch_size:
                return {"reviewed": False, "reason": "batch_not_ready", "pending_count": pending_count}
            candidates = [dict(row) for row in conn.execute(
                "SELECT memory.id,memory.title,memory.residency_state,memory.current_revision_id,"
                "revision.relative_path,revision.sha256 "
                "FROM daily_core_memories memory JOIN daily_core_memory_revisions revision "
                "ON revision.id=memory.current_revision_id WHERE memory.persona_id=? "
                "AND memory.status='active' AND memory.residency_state IN ('resident','pending_review') "
                "AND revision.state='current' ORDER BY CASE memory.residency_state "
                "WHEN 'resident' THEN 0 ELSE 1 END,memory.created_at,memory.id",
                (persona_id,),
            ).fetchall()]
            conn.execute(
                "INSERT INTO daily_core_residency_state "
                "(persona_id,pending_generation,last_attempt_pending_generation,updated_at) "
                "VALUES (?,?,?,?) ON CONFLICT(persona_id) DO UPDATE SET "
                "last_attempt_pending_generation=excluded.last_attempt_pending_generation,"
                "updated_at=excluded.updated_at",
                (persona_id, generation, generation, utcnow_iso()),
            )
        conn.close()
        conn = None
        for candidate in candidates:
            candidate["body"] = _read_body(settings, candidate)[:settings.core_memory_entry_chars]
        allowed = {str(item["id"]) for item in candidates}
        target_count = min(settings.core_memory_resident_limit, len(candidates))
        prompt = [
            {"role": "system", "content": (
                (persona_context + "\n\n" if persona_context else "") +
                memory_prompts.load(settings, "core_residency").render(target_count=target_count)
            )},
            {"role": "user", "content": json.dumps({"candidates": [
                {"id": item["id"], "title": item["title"], "current_state": item["residency_state"],
                 "first_person_core": item["body"]} for item in candidates
            ]}, ensure_ascii=False)},
        ]
        memory_prompts.check_capacity(profile, prompt)
        response = request_model(profile, prompt)
        if response.get("tool_calls"):
            raise ValueError("T4 常驻判断模型不应返回工具调用")
        raw = str(response.get("content") or "").strip()
        if raw.startswith("```"):
            raw = raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        parsed = json.loads(raw)
        selected = parsed.get("resident_ids") if isinstance(parsed, dict) else None
        if (not isinstance(selected, list) or len(selected) != target_count
                or len(set(selected)) != len(selected) or not set(selected) <= allowed):
            raise ValueError("T4 常驻判断结果不符合名额或候选 ID")
        now = utcnow_iso()
        conn = connect(settings.db_path)
        try:
            with tx(conn):
                for candidate in candidates:
                    current = conn.execute(
                        "SELECT status,residency_state,current_revision_id FROM daily_core_memories "
                        "WHERE id=? AND persona_id=?", (candidate["id"], persona_id),
                    ).fetchone()
                    if (current is None or current["status"] != "active"
                            or current["residency_state"] != candidate["residency_state"]
                            or current["current_revision_id"] != candidate["current_revision_id"]):
                        raise Conflict("T4 候选在模型判断期间已变化；本次裁决取消")
                for candidate in candidates:
                    state_value = "resident" if candidate["id"] in selected else "nonresident"
                    conn.execute(
                        "UPDATE daily_core_memories SET residency_state=?,updated_at=? "
                        "WHERE id=? AND persona_id=? AND status='active'",
                        (state_value, now, candidate["id"], persona_id),
                    )
                    _sync_linked_t3_recall_index(conn, settings, str(candidate["id"]))
                _event(conn, None, persona_id, "daily.core_memory.residency_review.completed",
                       {"candidate_ids": [item["id"] for item in candidates],
                        "resident_ids": selected,
                        "displaced_ids": [item["id"] for item in candidates if item["id"] not in selected]})
        finally:
            conn.close()
        return {"reviewed": True, "resident_ids": selected,
                "candidate_count": len(candidates)}
    except Exception as exc:
        log.warning("T4 常驻评估失败；persona_id=%s；error=%s", persona_id, type(exc).__name__)
        event_conn = connect(settings.db_path)
        try:
            with tx(event_conn):
                _event(event_conn, None, persona_id, "daily.core_memory.residency_review.failed",
                       {"error_code": type(exc).__name__})
        finally:
            event_conn.close()
        return {"reviewed": False, "reason": "evaluation_failed"}
    finally:
        if conn is not None:
            conn.close()
