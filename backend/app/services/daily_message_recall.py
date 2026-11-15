"""Read the automatic recall saved for a formal reply, never rerun retrieval."""
from __future__ import annotations

import json
import logging

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import NotFound
from . import daily_turn_context

log = logging.getLogger(__name__)
SNAPSHOT_EVENT = "daily.recall.snapshot.saved"
SENT_EVENT = "daily.recall.snapshot.sent"


def _event(conn, conversation_id: str, turn_id: str, kind: str, payload: dict) -> None:
    conn.execute(
        "INSERT INTO daily_events(conversation_id,turn_id,type,payload,created_at) VALUES(?,?,?,?,?)",
        (conversation_id, turn_id, kind, json.dumps(payload, ensure_ascii=False), utcnow_iso()),
    )


def save_manifest(conn, conversation_id: str, turn_id: str, attempt_id: str, record_ids: list[str], engine: str) -> None:
    """Called in the same transaction as the existing recall fragment snapshots."""
    _event(conn, conversation_id, turn_id, SNAPSHOT_EVENT, {
        "attempt_id": attempt_id, "record_ids": record_ids,
        "complete": engine == "v2", "engine": engine,
    })


def mark_sent(conn, conversation_id: str, turn_id: str, attempt_id: str) -> None:
    """A display-only receipt; failure must not interrupt an otherwise valid reply."""
    try:
        with tx(conn):
            _event(conn, conversation_id, turn_id, SENT_EVENT, {"attempt_id": attempt_id})
    except Exception:
        log.warning("召回展示确认记录保存失败；attempt_id=%s", attempt_id, exc_info=True)


def get_message_recall(settings: Settings, conversation_id: str, message_id: str) -> dict:
    conn = connect(settings.db_path)
    try:
        message = conn.execute(
            "SELECT m.turn_id FROM daily_messages m JOIN daily_turns t ON t.id=m.turn_id "
            "WHERE m.id=? AND m.conversation_id=? AND t.conversation_id=? "
            "AND m.role='assistant' AND t.status='completed' AND t.assistant_message_id=m.id",
            (message_id, conversation_id, conversation_id),
        ).fetchone()
        if message is None:
            raise NotFound("这条回复不存在或不属于当前会话")
        turn_id = str(message["turn_id"])
        attempt_id = daily_turn_context.successful_attempt_id(conn, turn_id)
        result = {"message_id": message_id, "turn_id": turn_id, "state": "unavailable", "items": []}
        if attempt_id is None:
            return result
        # Filter by attempt explicitly: failed retries and earlier replies never mix.
        events = conn.execute(
            "SELECT type,payload FROM daily_events WHERE conversation_id=? AND turn_id=? "
            "AND type IN (?,?) AND json_extract(payload,'$.attempt_id')=? ORDER BY seq",
            (conversation_id, turn_id, SNAPSHOT_EVENT, SENT_EVENT, attempt_id),
        ).fetchall()
        manifests = [json.loads(row["payload"]) for row in events if row["type"] == SNAPSHOT_EVENT]
        manifest = manifests[-1] if manifests else None
        sent = any(row["type"] == SENT_EVENT for row in events)
        if manifest is not None and (not manifest.get("complete") or not sent):
            return result
        rows = conn.execute(
            "SELECT id FROM daily_turn_context_items WHERE turn_id=? AND attempt_id=? AND kind='recalled_memory'",
            (turn_id, attempt_id),
        ).fetchall()
        ids = {str(row["id"]) for row in rows}
        try:
            records = daily_turn_context.load_items(conn, turn_id, attempt_id=attempt_id, kinds={"recalled_memory"})
        except (ValueError, TypeError):
            return {**result, "reason": "integrity"}
        items = []
        for record in records:
            payload = record["payload"]
            if not isinstance(payload, dict):
                continue
            content = payload.get("content")
            if not isinstance(content, str) or not content:
                continue
            dependency = payload.get("dependency")
            title = payload.get("title")
            preceding = dependency.get("content") if isinstance(dependency, dict) else None
            items.append({
                "id": record["id"], "title": title if isinstance(title, str) and title else "未命名记忆",
                "content": content, "source_kind": record["source_kind"],
                "entity_id": record["entity_id"], "revision_id": record["revision_id"],
                "paragraph_no": record["paragraph_no"],
                "preceding_content": preceding if isinstance(preceding, str) else None,
            })
        if manifest is None:
            # Older snapshots remain useful, but absence is not evidence of zero recall.
            return {**result, "state": "partial" if items else "unavailable", "items": items, "reason": "legacy"}
        expected = set(manifest.get("record_ids") or [])
        if ids != expected or len(items) != len(ids):
            return {**result, "state": "partial" if items else "unavailable", "items": items, "reason": "integrity"}
        return {**result, "state": "available" if items else "empty", "items": items}
    finally:
        conn.close()
