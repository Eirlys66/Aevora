"""Read contracts and SQL counts at 1/25/100 atom scale, with real associations."""
import hashlib
import pytest

from app.db import connect, tx
from app.services import daily_atomic_memories as atoms, daily_recall_retrieval as recall
from test_daily_atomic_memories import _seed_persona_and_messages


@pytest.mark.parametrize("lane", ["entity", "page"])
def test_page_associations_and_entity_queries(client, settings, monkeypatch, lane):
    pid, cid = _seed_persona_and_messages(client, settings)
    conn = connect(settings.db_path)
    domain = conn.execute("SELECT id FROM daily_domains WHERE persona_id=? AND system_key='work'", (pid,)).fetchone()[0]
    sources = []
    for kind, table, mid in [('assistant', 'daily_messages', 'amsg_1'), ('user', 'daily_source_messages', 'umsg_1')]:
        content = conn.execute(f'SELECT content FROM {table} WHERE id=?', (mid,)).fetchone()[0]
        sources.append(dict(kind=kind, message_id=mid, content_sha256=hashlib.sha256(content.encode()).hexdigest()))
    with tx(conn):
        created = atoms.insert_batch_atomic_memories_tx(conn, settings, batch_id='batch_1', persona_id=pid,
            conversation_id=cid, items=[dict(content=f'Aevora item {i}', domain_id=domain,
            entities=['Aevora'], sources=sources if i % 2 == 0 else [], event_date='2026-11-21', event_date_precision='day')
            for i in range(100)], enqueue_index=False)
        for i in range(2):
            conn.execute("INSERT INTO daily_assets(id,persona_id,conversation_id,kind,origin,mime_type,size_bytes,sha256,storage_relpath,created_at) VALUES (?,?,?,'file','user_upload','text/plain',1,?,'synthetic','now')",
                         (f'asset{i}', pid, cid, str(i)*64))
        for item in created[::2]:
            for i in (1, 0):
                conn.execute("INSERT INTO daily_atomic_memory_assets(atomic_memory_id,revision_id,persona_id,asset_id,asset_sha256,extraction_version,created_at) VALUES (?,?,?,?,?,'v1','now')",
                             (item['id'], item['revision_id'], pid, f'asset{i}', str(i)*64))
    snapshot = recall.load_snapshot(conn, settings, persona_id=pid)['sources']
    queries = []
    trace = lambda sql: queries.append(sql) if sql.lstrip().upper().startswith('SELECT') else None
    conn.set_trace_callback(trace)
    if lane == "entity":
        for count in (1, 25, 100):
            queries.clear()
            hits = recall.entity_hits(conn, pid, snapshot[:count], 'Aevora', top_k=100)
            assert len(hits) == count
            assert [h['source']['entity_id'] for h in hits] == sorted(s['entity_id'] for s in snapshot[:count])
            assert not queries
        conn.close()
        return
    conn.close()
    original_connect = atoms.connect
    def traced(path):
        c = original_connect(path)
        c.set_trace_callback(trace)
        return c
    monkeypatch.setattr(atoms, 'connect', traced)
    for count in (1, 25, 100):
        queries.clear()
        page = atoms.list_atomic_memories(settings, pid, limit=count)
        assert len(page['items']) == count
        assert len(queries) == 6  # O(1) batch queries incl. cognition introspect & T3 links
        for item in page['items']:
            assert item == atoms.read_atomic_memory(settings, item['id'], persona_id=pid)
            if item['sources']:
                assert [s['kind'] for s in item['sources']] == ['assistant', 'user']
                assert [a['asset_id'] for a in item['assets']] == ['asset1', 'asset0']
            else:
                assert item['assets'] == []
    queries.clear()
    assert atoms.list_atomic_memories(settings, pid, q='absent')['items'] == []
    assert len(queries) == 2
