"""共享记忆文件审计与会话／卡片影响检查；不执行删除。"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any, Literal

from ..config import Settings
from ..errors import InvalidRequest, NotFound
from ..ids import canonical_digest
from ..security import PathSecurityError
from .daily_memory_store import _memory_root, _resolve_memory_path

_ENTITY = {'card': {'table': 'daily_emotion_cards', 'revision_table': 'daily_emotion_card_revisions', 'parent_column': 'card_id', 'prefix': 'feel', 'directory': 'emotion-cards', 'source_table': 'daily_emotion_card_sources', 'event_prefix': 'daily.emotion_card'}}


def _readonly_connection(settings: Settings) -> sqlite3.Connection:
    """Open SQLite without the write-oriented WAL setup used by ``connect``."""
    conn = sqlite3.connect(f"{settings.db_path.as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _seal_deletion_impact(
    report: dict[str, Any], *, complete_media_references: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    snapshot = {key: value for key, value in report.items() if key != "operation"}
    if complete_media_references is not None:
        snapshot["media_references"] = complete_media_references
    report["plan_digest"] = canonical_digest(snapshot)
    return report


def deletion_impact(
    settings: Settings, kind: Literal["conversation", "card"], entity_id: str,
) -> dict[str, Any]:
    """Return dependencies for a future user-confirmed delete; never mutates data.

    Attachment values are opaque references as stored on original user messages. They are
    returned only in this authenticated, explicit preflight response so a caller can show
    exactly which media references would be affected.
    """
    if kind not in {"conversation", "card"}:
        raise InvalidRequest("仅支持会话或心语卡影响检查")
    conn = _readonly_connection(settings)
    try:
        if kind == "conversation":
            entity = conn.execute(
                "SELECT id,persona_id,title,archived_at FROM daily_conversations WHERE id=?",
                (entity_id,),
            ).fetchone()
            if entity is None:
                raise NotFound("会话不存在")
            user_rows = conn.execute(
                "SELECT id,attachments FROM daily_source_messages WHERE conversation_id=? ORDER BY created_at,id",
                (entity_id,),
            ).fetchall()
            assistant_rows = conn.execute(
                "SELECT id FROM daily_messages WHERE conversation_id=? ORDER BY created_at,id",
                (entity_id,),
            ).fetchall()
            memory_rows = conn.execute(
                "SELECT DISTINCT src.atomic_memory_id AS memory_id FROM daily_atomic_memory_sources src "
                "LEFT JOIN daily_source_messages u ON u.id=src.source_user_message_id "
                "LEFT JOIN daily_messages a ON a.id=src.source_assistant_message_id "
                "WHERE u.conversation_id=? OR a.conversation_id=? ORDER BY src.atomic_memory_id",
                (entity_id, entity_id),
            ).fetchall()
            card_rows = conn.execute(
                "SELECT DISTINCT src.card_id FROM daily_emotion_card_sources src "
                "LEFT JOIN daily_source_messages u ON u.id=src.source_user_message_id "
                "LEFT JOIN daily_messages a ON a.id=src.source_assistant_message_id "
                "WHERE u.conversation_id=? OR a.conversation_id=? ORDER BY src.card_id",
                (entity_id, entity_id),
            ).fetchall()
            memory_ids = [str(row["memory_id"]) for row in memory_rows]
            card_ids = {str(row["card_id"]) for row in card_rows}
            if memory_ids:
                placeholders = ",".join("?" for _ in memory_ids)
                card_ids.update(str(row[0]) for row in conn.execute(
                    f"SELECT DISTINCT card_id FROM daily_atomic_memory_emotion_cards WHERE atomic_memory_id IN ({placeholders})",
                    memory_ids,
                ).fetchall())
            attachment_refs: list[dict[str, str]] = []
            complete_attachment_refs: list[dict[str, str]] = []
            malformed_attachment_rows = 0
            total_attachment_refs = 0
            for row in user_rows:
                try:
                    values = json.loads(str(row["attachments"]))
                except (TypeError, json.JSONDecodeError):
                    malformed_attachment_rows += 1
                    continue
                if not isinstance(values, list):
                    malformed_attachment_rows += 1
                    continue
                for value in values:
                    if isinstance(value, str):
                        total_attachment_refs += 1
                        complete_attachment_refs.append({"source_message_id": str(row["id"]), "reference": value})
                        if len(attachment_refs) < 200:
                            attachment_refs.append({"source_message_id": str(row["id"]), "reference": value})
                    else:
                        malformed_attachment_rows += 1
            return _seal_deletion_impact({
                "kind": kind, "id": entity_id, "persona_id": str(entity["persona_id"]),
                "archived": entity["archived_at"] is not None,
                "user_message_count": len(user_rows), "assistant_message_count": len(assistant_rows),
                "source_message_ids": [str(row["id"]) for row in user_rows]
                    + [str(row["id"]) for row in assistant_rows],
                "memory_ids": memory_ids, "emotion_card_ids": sorted(card_ids),
                "media_reference_count": total_attachment_refs,
                "media_references": attachment_refs,
                "media_reference_list_truncated": total_attachment_refs > len(attachment_refs),
                "malformed_attachment_rows": malformed_attachment_rows,
                "operation": "read_only_delete_preflight",
            }, complete_media_references=complete_attachment_refs)

        spec = _ENTITY[kind]
        entity = conn.execute(
            f"SELECT id,persona_id,title,status,current_revision_id FROM {spec['table']} WHERE id=?",
            (entity_id,),
        ).fetchone()
        if entity is None:
            raise NotFound("记忆或心语卡片不存在")
        parent_column = spec["parent_column"]
        source_table = spec["source_table"]
        source_count = int(conn.execute(
            f"SELECT COUNT(*) FROM {source_table} WHERE {parent_column}=?", (entity_id,)
        ).fetchone()[0])
        user_attachment_rows = conn.execute(
            f"SELECT s.id,s.attachments,src.ordinal,src.source_user_message_id,src.source_assistant_message_id "
            f"FROM {source_table} src "
            "JOIN daily_source_messages s ON s.id=src.source_user_message_id "
            f"WHERE src.{parent_column}=?", (entity_id,),
        ).fetchall()
        media_refs: list[dict[str, str]] = []
        complete_media_refs: list[dict[str, str]] = []
        malformed_attachment_rows = 0
        total_media_refs = 0
        for row in user_attachment_rows:
            try:
                values = json.loads(str(row["attachments"]))
            except (TypeError, json.JSONDecodeError):
                malformed_attachment_rows += 1
                continue
            if not isinstance(values, list):
                malformed_attachment_rows += 1
                continue
            for value in values:
                if isinstance(value, str):
                    total_media_refs += 1
                    complete_media_refs.append({"source_message_id": str(row["id"]), "reference": value})
                    if len(media_refs) < 200:
                        media_refs.append({"source_message_id": str(row["id"]), "reference": value})
                else:
                    malformed_attachment_rows += 1

        linked = [dict(r) for r in conn.execute(
            "SELECT m.id,m.status FROM daily_atomic_memory_emotion_cards l JOIN daily_atomic_memories m "
            "ON m.id=l.atomic_memory_id AND m.persona_id=l.persona_id WHERE l.card_id=? AND l.persona_id=? ORDER BY m.id",
            (entity_id, entity['persona_id']))]
        topics = [dict(r) for r in conn.execute(
            "SELECT t.id,t.name,t.status FROM daily_topic_emotion_cards l JOIN daily_topics t "
            "ON t.id=l.topic_id AND t.persona_id=l.persona_id WHERE l.card_id=? AND l.persona_id=? ORDER BY t.id",
            (entity_id, entity['persona_id']))]
        dependencies = {'linked_atomic_memories': linked, 'linked_topics': topics}

        source_rows = conn.execute(
            f"SELECT ordinal,source_user_message_id,source_assistant_message_id "
            f"FROM {source_table} WHERE {parent_column}=? ORDER BY ordinal", (entity_id,),
        ).fetchall()
        return _seal_deletion_impact({
            "kind": kind, "id": entity_id, "persona_id": str(entity["persona_id"]),
            "title": str(entity["title"]), "status": str(entity["status"]),
            "current_revision_id": entity["current_revision_id"],
            "source_message_count": source_count,
            "media_reference_count": total_media_refs, "media_references": media_refs,
            "media_reference_list_truncated": total_media_refs > len(media_refs),
            "malformed_attachment_rows": malformed_attachment_rows,
            "source_message_ids": [
                str(row["source_user_message_id"] or row["source_assistant_message_id"])
                for row in source_rows
            ],
            "dependencies": dependencies,
            "operation": "read_only_delete_preflight",
        }, complete_media_references=complete_media_refs)
    finally:
        conn.close()


def inspect_store(settings: Settings) -> dict[str, Any]:
    """只读核对 SQL 版本与 Markdown 文件；不覆盖、不删除、不猜写正文。"""
    root = _memory_root(settings)
    conn = _readonly_connection(settings)
    try:
        rows = []
        for kind, spec in _ENTITY.items():
            rows.extend(
                (kind, row)
                for row in conn.execute(
                    f"SELECT r.id,r.{spec['parent_column']} AS entity_id,r.relative_path,r.sha256,r.state,"
                    f"e.status AS entity_status FROM {spec['revision_table']} r "
                    f"JOIN {spec['table']} e ON e.id=r.{spec['parent_column']} ORDER BY r.created_at,r.id"
                ).fetchall()
            )
        table_names = {str(row["name"]) for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}
        if "daily_self_awareness_revisions" in table_names:
            rows.extend(
                ("self_awareness", row)
                for row in conn.execute(
                    "SELECT r.id,r.self_awareness_id AS entity_id,r.relative_path,r.sha256,r.state,"
                    "e.status AS entity_status FROM daily_self_awareness_revisions r "
                    "JOIN daily_self_awareness e ON e.id=r.self_awareness_id ORDER BY r.created_at,r.id"
                ).fetchall()
            )
        if "daily_core_memory_revisions" in table_names:
            rows.extend(
                ("core_memory", row)
                for row in conn.execute(
                    "SELECT r.id,r.core_memory_id AS entity_id,r.relative_path,r.sha256,r.state,"
                    "e.status AS entity_status FROM daily_core_memory_revisions r "
                    "JOIN daily_core_memories e ON e.id=r.core_memory_id ORDER BY r.created_at,r.id"
                ).fetchall()
            )
    finally:
        conn.close()

    known: set[str] = set()
    issues: list[dict[str, Any]] = []
    for kind, row in rows:
        relative = str(row["relative_path"])
        known.add(relative)
        if row["entity_status"] == "deleted" and kind != "core_memory":
            continue
        if row["entity_status"] == "delete_pending":
            issues.append({"kind": kind, "id": row["entity_id"], "revision_id": row["id"], "state": "delete_pending_recovery"})
            continue
        try:
            path = _resolve_memory_path(root, relative)
            data = path.read_bytes()
        except (OSError, PathSecurityError):
            issues.append({"kind": kind, "id": row["entity_id"], "revision_id": row["id"], "state": "missing_or_unsafe_file"})
            continue
        if hashlib.sha256(data).hexdigest() != row["sha256"]:
            issues.append({"kind": kind, "id": row["entity_id"], "revision_id": row["id"], "state": "hash_mismatch"})
        elif row["state"] == "pending":
            issues.append({"kind": kind, "id": row["entity_id"], "revision_id": row["id"], "state": "pending_recoverable"})
        elif row["state"] == "inconsistent":
            issues.append({"kind": kind, "id": row["entity_id"], "revision_id": row["id"], "state": "marked_inconsistent"})

    conn = _readonly_connection(settings)
    try:
        for row in conn.execute("PRAGMA foreign_key_check").fetchall():
            issues.append({
                "state": "foreign_key_violation",
                "table": row["table"],
                "rowid": row["rowid"],
                "parent": row["parent"],
                "fk_index": row["fkid"],
            })
        for kind, spec in _ENTITY.items():
            for entity in conn.execute(
                f"SELECT id,status,current_revision_id FROM {spec['table']}"
            ).fetchall():
                current_id = entity["current_revision_id"]
                if current_id is None:
                    if entity["status"] in {"active", "archived"}:
                        issues.append({"kind": kind, "id": entity["id"], "state": "current_revision_missing"})
                    continue
                revision = next(
                    (row for row_kind, row in rows
                     if row_kind == kind and row["id"] == current_id and row["entity_id"] == entity["id"]),
                    None,
                )
                if entity["status"] != "deleted" and (revision is None or revision["state"] != "current"):
                    issues.append({"kind": kind, "id": entity["id"], "revision_id": current_id, "state": "current_pointer_mismatch"})
        if "daily_self_awareness" in {str(row["name"]) for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}:
            self_awareness_revisions = {str(row["id"]): row for kind, row in rows if kind == "self_awareness"}
            for entity in conn.execute(
                "SELECT id,status,current_revision_id FROM daily_self_awareness"
            ).fetchall():
                current_id = entity["current_revision_id"]
                if current_id is None:
                    if entity["status"] in {"active", "inactive"}:
                        issues.append({"kind": "self_awareness", "id": entity["id"], "state": "current_revision_missing"})
                    continue
                revision = self_awareness_revisions.get(str(current_id))
                if entity["status"] not in {"deleted", "delete_pending"} and (
                    revision is None or revision["state"] != "current"
                    or revision["entity_id"] != entity["id"]
                ):
                    issues.append({"kind": "self_awareness", "id": entity["id"],
                                   "revision_id": current_id, "state": "current_pointer_mismatch"})
        if "daily_core_memories" in {str(row["name"]) for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}:
            core_revisions = {str(row["id"]): row for kind, row in rows if kind == "core_memory"}
            for entity in conn.execute(
                "SELECT id,status,current_revision_id FROM daily_core_memories"
            ).fetchall():
                current_id = entity["current_revision_id"]
                if current_id is None:
                    if entity["status"] in {"active", "archived"}:
                        issues.append({"kind": "core_memory", "id": entity["id"],
                                       "state": "current_revision_missing"})
                    continue
                revision = core_revisions.get(str(current_id))
                if revision is None or revision["state"] != "current" or revision["entity_id"] != entity["id"]:
                    issues.append({"kind": "core_memory", "id": entity["id"],
                                   "revision_id": current_id, "state": "current_pointer_mismatch"})
    finally:
        conn.close()

    if root.is_symlink():
        issues.append({"state": "memory_root_is_symlink"})
    elif root.exists() and not root.is_dir():
        issues.append({"state": "memory_root_not_directory"})
    elif root.exists():
        for path in root.rglob("*"):
            if path.is_symlink():
                issues.append({"state": "unindexed_symlink", "relative_path": path.relative_to(root).as_posix()})
                continue
            if not path.is_file() or (path.suffix != ".md" and not path.name.startswith(".memory.")):
                continue
            try:
                rel = path.relative_to(root).as_posix()
                resolved = _resolve_memory_path(root, rel)
            except (OSError, ValueError, PathSecurityError):
                continue
            if resolved.is_file() and rel not in known:
                issue_state = "unindexed_temp_file" if path.name.startswith(".memory.") else "unindexed_markdown"
                issues.append({"state": issue_state, "relative_path": rel})
    return {"checked_revisions": len(rows), "issues": issues}
