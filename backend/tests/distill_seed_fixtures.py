"""Direct-SQLite completed-turn seeder for long-conversation distillation tests.

Applicable scope:
- ONLY for pre-seeding bulk completed user+assistant conversation history (e.g.
  25-95 historical turns) in distillation batching, token-budget, failure-retry,
  or threshold tests where setup is not testing the per-turn HTTP pipeline.
- Populates ``daily_turns``, ``daily_turn_attempts`` (status='completed',
  attempt_no=1, context_schema_version='1'), ``daily_source_messages``
  (origin='chat_input'), ``daily_messages`` (source_kind='model_output'), and
  ``daily_conversations`` (``title`` if empty, ``distill_idle_anchor_at``,
  ``updated_at``) in one transaction.
- NOT for tests verifying HTTP turn streaming, ``daily_events``, user-profile
  queue ingestion, or auto-distillation triggering during send; callers MUST opt
  in explicitly and retain real HTTP ``POST /turns`` interactions at key trigger,
  threshold, concurrency, and lock-recovery boundaries.
"""
from __future__ import annotations

import hashlib
from typing import Iterable

from app.clock import utcnow_iso
from app.db import connect, tx
from app.ids import new_id


def seed_completed_turns(
    settings,
    conversation_id: str,
    user_contents: Iterable[str],
    *,
    assistant_reply: str = "收到。",
    key_prefix: str = "seed",
    model_name: str = "test-assistant_primary",
) -> int:
    """Seed completed user+assistant turns and attempt rows directly into SQLite."""
    items = list(user_contents)
    if not items:
        return 0
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conv_row = conn.execute(
                "SELECT title FROM daily_conversations WHERE id=?",
                (conversation_id,),
            ).fetchone()
            assert conv_row is not None, f"conversation not found: {conversation_id}"
            row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM daily_turns WHERE conversation_id=?",
                (conversation_id,),
            ).fetchone()
            base_seq = int(row[0] or 0)
            # Temporarily defer FK check only for the circular turn<->source_message link
            # (identical to _create_turn inserting turn + source_message in one tx).
            conn.execute("PRAGMA defer_foreign_keys = ON")
            for idx, body in enumerate(items, start=1):
                seq = base_seq + idx
                turn_id = new_id("turn")
                attempt_id = new_id("attempt")
                user_msg_id = new_id("message")
                asst_msg_id = new_id("message")
                idem_key = f"{key_prefix}-{seq:04d}-{turn_id[-6:]}"
                digest = hashlib.sha256(f"{conversation_id}:{idem_key}:{body}".encode("utf-8")).hexdigest()
                conn.execute(
                    "INSERT INTO daily_turns("
                    "id, conversation_id, idempotency_key, request_digest, status, attempt_count, "
                    "seq, user_message_id, assistant_message_id, error_code, topic_ids, turn_kind, "
                    "wake_meta_json, created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, 'completed', 1, ?, ?, ?, NULL, NULL, 'user', NULL, ?, ?)",
                    (turn_id, conversation_id, idem_key, digest, seq, user_msg_id, asst_msg_id, now, now),
                )
                conn.execute(
                    "INSERT INTO daily_turn_attempts("
                    "id, turn_id, attempt_no, status, context_schema_version, created_at, finished_at, error_code"
                    ") VALUES (?, ?, 1, 'completed', '1', ?, ?, NULL)",
                    (attempt_id, turn_id, now, now),
                )
                conn.execute(
                    "INSERT INTO daily_source_messages("
                    "id, conversation_id, turn_id, content, attachments, origin, created_at"
                    ") VALUES (?, ?, ?, ?, '[]', 'chat_input', ?)",
                    (user_msg_id, conversation_id, turn_id, body, now),
                )
                conn.execute(
                    "INSERT INTO daily_messages("
                    "id, conversation_id, turn_id, role, content, source_kind, model_role, model_name, created_at"
                    ") VALUES (?, ?, ?, 'assistant', ?, 'model_output', 'assistant_primary', ?, ?)",
                    (asst_msg_id, conversation_id, turn_id, assistant_reply, model_name, now),
                )
            title = conv_row["title"] or items[0][:60]
            conn.execute(
                "UPDATE daily_conversations SET title=?, distill_idle_anchor_at=NULL, updated_at=? WHERE id=?",
                (title, now, conversation_id),
            )
            conn.execute(
                "UPDATE daily_conversations SET distill_idle_anchor_at=? "
                "WHERE id=? AND distill_mode='idle' AND archived_at IS NULL",
                (now, conversation_id),
            )
    finally:
        conn.close()
    return len(items)
