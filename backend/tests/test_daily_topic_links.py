"""夜间主题巩固 · 兼容改造与跨域连线（P2-E）。"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from app.db import connect, init_db
from app.services import daily_topic_links as topic_links


@pytest.fixture()
def enabled_settings(settings):
    return replace(settings, nightly_consolidation_enabled=True)


def _persona(conn, pid="p1"):
    conn.execute(
        "INSERT INTO daily_personas(id,label,ai_persona,created_at,updated_at) "
        "VALUES(?,?,?,?,?)", (pid, "测试人格", "{}", "now", "now"),
    )


def _domain(conn, pid="p1", skey="work", name="工作", did="d1"):
    conn.execute(
        "INSERT INTO daily_domains(id,persona_id,system_key,name,normalized_name,"
        "scope,aliases_json,origin,status,is_fallback,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (did, pid, skey, name, name, "", "[]", "model", "active", 0, "now", "now"),
    )


def _topic(conn, pid="p1", did="d1", tid="t1", name="主题"):
    conn.execute(
        "INSERT INTO daily_topics(id,persona_id,domain_id,name,normalized_name,status,origin,aliases_json,scope_desc,topic_embedding,created_at,updated_at) VALUES (?,?,?,?,?,'active','model','[]',NULL,NULL,'now','now')",
        (tid,pid,did,name,name,),
    )


# ── 跨域连线 ──────────────────────────────────────────────────────


def test_create_and_list_links(enabled_settings, tmp_path):
    db = tmp_path / "t.db"
    s = replace(enabled_settings, db_path=db)
    init_db(db)
    conn = connect(db)
    try:
        _persona(conn)
        _domain(conn, did="d1", skey="work")
        _domain(conn, did="d2", skey="life", name="生活")
        _topic(conn, did="d1", tid="t1", name="工作主题")
        _topic(conn, did="d2", tid="t2", name="生活主题")
        conn.commit()
    finally:
        conn.close()

    out = topic_links.create_link(s, "p1", "t1", "t2", relation_note="相关", created_by="human")
    assert out["status"] == "active"
    # 幂等：重复创建返回原连线。
    again = topic_links.create_link(s, "p1", "t1", "t2")
    assert again["id"] == out["id"]

    listing = topic_links.list_links(s, "p1")
    assert len(listing["links"]) == 1
    assert listing["links"][0]["source_topic_id"] == "t1"


def test_create_link_rejects_self_and_private(enabled_settings, tmp_path):
    db = tmp_path / "t.db"
    s = replace(enabled_settings, db_path=db)
    init_db(db)
    conn = connect(db)
    try:
        _persona(conn)
        _domain(conn, did="d1", skey="work")
        _domain(conn, did="dp", skey="private", name="私密")
        _topic(conn, did="d1", tid="t1", name="工作主题")
        _topic(conn, did="dp", tid="tp", name="私密主题")
        conn.commit()
    finally:
        conn.close()

    from app.errors import InvalidRequest
    with pytest.raises(InvalidRequest, match="自己"):
        topic_links.create_link(s, "p1", "t1", "t1")
    with pytest.raises(InvalidRequest, match="私密"):
        topic_links.create_link(s, "p1", "t1", "tp")


def test_remove_link_soft_deletes(enabled_settings, tmp_path):
    db = tmp_path / "t.db"
    s = replace(enabled_settings, db_path=db)
    init_db(db)
    conn = connect(db)
    try:
        _persona(conn)
        _domain(conn, did="d1", skey="work")
        _domain(conn, did="d2", skey="life", name="生活")
        _topic(conn, did="d1", tid="t1", name="工作主题")
        _topic(conn, did="d2", tid="t2", name="生活主题")
        conn.commit()
    finally:
        conn.close()

    link = topic_links.create_link(s, "p1", "t1", "t2")
    out = topic_links.remove_link(s, "p1", link["id"])
    assert out["status"] == "removed"
    assert topic_links.list_links(s, "p1")["links"] == []


def test_link_receipt_replay_restore_and_concurrent_create(settings, monkeypatch, tmp_path):
    settings = replace(settings, db_path=tmp_path / "links.db")
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    init_db(settings.db_path)
    conn = connect(settings.db_path)
    _persona(conn)
    _domain(conn)
    _topic(conn, tid='t1')
    _topic(conn, tid='t2', name='second')
    conn.close()
    first = topic_links.create_link(settings, 'p1', 't1', 't2', relation_note='old')
    assert topic_links.create_link(settings, 'p1', 't1', 't2', relation_note='new') == first
    topic_links.remove_link(settings, 'p1', first['id'])
    restored = topic_links.create_link(settings, 'p1', 't1', 't2', relation_note='restored')
    assert restored['id'] == first['id']
    assert restored['relation_note'] == topic_links.list_links(settings, 'p1')['links'][0]['relation_note'] == 'restored'
    gate = Barrier(2)
    real_connect = topic_links.connect
    def concurrent_connect(path):
        c = real_connect(path)
        gate.wait(timeout=5)
        return c
    monkeypatch.setattr(topic_links, 'connect', concurrent_connect)
    with ThreadPoolExecutor(2) as pool:
        receipts = list(pool.map(lambda note: topic_links.create_link(settings, 'p1', 't2', 't1', relation_note=note), ['one', 'two']))
    assert receipts[0] == receipts[1]
    monkeypatch.setattr(topic_links, 'connect', real_connect)
    assert len(topic_links.list_links(settings, 'p1')['links']) == 2


def test_link_create_two_connections_serializes_check_and_insert(settings, monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    settings = replace(settings, db_path=tmp_path / 'concurrent.db')
    init_db(settings.db_path)
    conn = connect(settings.db_path)
    _persona(conn); _domain(conn); _topic(conn, tid='t1'); _topic(conn, tid='t2', name='second')
    conn.close()
    gate = Barrier(2)
    class Observed:
        def __init__(self, conn): self.conn = conn
        def __getattr__(self, name): return getattr(self.conn, name)
        def execute(self, sql, *args):
            cursor = self.conn.execute(sql, *args)
            if 'SELECT id, status' in sql and not self.conn.in_transaction:
                # Expose the old check-then-insert race. Under BEGIN IMMEDIATE
                # the second reader cannot enter until the first commits.
                row = cursor.fetchone()
                gate.wait(timeout=5)
                class Read:
                    def fetchone(self): return row
                return Read()
            return cursor
    monkeypatch.setattr(topic_links, 'connect', lambda path: Observed(connect(path)))
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda note: topic_links.create_link(settings, 'p1', 't1', 't2', relation_note=note), ['one', 'two']))
    assert results[0] == results[1]
