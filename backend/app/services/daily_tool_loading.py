"""Conversation-local tool choices. Cached names never confer execution authority."""
import json

from ..clock import utcnow_iso
from ..db import connect, tx
from ..errors import NotFound


def restore(settings, persona_id: str, conversation_id: str) -> dict[str, tuple[str, ...]]:
    conn = connect(settings.db_path)
    try:
        rows = conn.execute(
            'SELECT l.package_id,l.tool_names FROM daily_conversation_tool_loads l '
            'JOIN daily_conversations c ON c.id=l.conversation_id '
            'WHERE l.conversation_id=? AND c.persona_id=? ORDER BY l.rowid',
            (conversation_id, persona_id),
        ).fetchall()
        result = {}
        for row in rows:
            names = json.loads(row['tool_names'])
            if isinstance(names, list) and names and all(isinstance(n, str) for n in names):
                result[str(row['package_id'])] = tuple(names)
        return result
    finally:
        conn.close()


def remember(settings, persona_id: str, conversation_id: str, selection):
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            if conn.execute('SELECT 1 FROM daily_conversations WHERE id=? AND persona_id=?',
                            (conversation_id, persona_id)).fetchone() is None:
                raise NotFound('当前人格下没有这个会话')
            for package_id, names in selection.items():
                if names:
                    conn.execute(
                        'INSERT INTO daily_conversation_tool_loads '
                        '(conversation_id,package_id,tool_names,updated_at) VALUES (?,?,?,?) '
                        'ON CONFLICT(conversation_id,package_id) DO UPDATE SET '
                        'tool_names=excluded.tool_names,updated_at=excluded.updated_at',
                        (conversation_id, package_id, json.dumps(list(names)), utcnow_iso()),
                    )
    finally:
        conn.close()
