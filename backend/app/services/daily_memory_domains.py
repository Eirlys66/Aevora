"""Owner domain navigation with counts matching the memory lists; strictly read-only."""
from .daily_memory_browser import _persona, reading


def overview(settings, persona_id):
    with reading(settings) as conn:
        conn.execute('BEGIN')
        _persona(conn, persona_id)
        atomic = dict(conn.execute(
            "SELECT m.domain_id,COUNT(*) FROM daily_atomic_memories m "
            "JOIN daily_atomic_memory_revisions r ON r.id=m.current_revision_id "
            "WHERE m.persona_id=? AND m.status='active' GROUP BY m.domain_id", (persona_id,)))
        topics = dict(conn.execute('SELECT domain_id,COUNT(*) FROM daily_topics WHERE persona_id=? GROUP BY domain_id', (persona_id,)))
        domains = []
        for row in conn.execute('SELECT id,name,system_key,status FROM daily_domains WHERE persona_id=? '
                                "ORDER BY (status<>'active'),created_at,id", (persona_id,)):
            item = dict(row)
            item.update(atomic_count=atomic.get(row['id'], 0), topic_count=topics.get(row['id'], 0))
            domains.append(item)
        return {'domains': domains}
