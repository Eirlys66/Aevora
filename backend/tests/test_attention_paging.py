"""同秒混合来源按业务记录独立核对，不用第一页推算总数。"""
from contextlib import closing
from statistics import median
from time import perf_counter

from app.clock import utcnow_iso
from app.db import connect, tx
from app.services import notification_attention as feed, notifications, reading_notifications, reading_spaces, reading_tools
from test_reading_phase3_wrapup import prepare_queued_pair
from test_reading_phase4d_memorial_stats_backup import _import_book
from test_starcore_message_center import _seed_turn


def test_attention_projection(tmp_path, monkeypatch):
    s, space = prepare_queued_pair(tmp_path)
    other = _import_book(s, "另一班列车", "第一章 起点\n\n月台的灯亮了。")
    reading_spaces.create_recommendation(s, title="另一班列车", book_id=other, to_kind="persona", to_id="p_soren")
    inv = reading_tools.execute_tool(s, "p_soren", "reading_send_invitation",
                                     {"book_id": other, "invitation_text": "一起读"})["invitation"]
    waiting = {"attention:reading_inv:" + inv["id"]}
    ordinary = set()
    now = utcnow_iso()
    with closing(connect(s.db_path)) as conn, tx(conn):
        book = conn.execute("SELECT book_id FROM reading_spaces WHERE id=?", (space,)).fetchone()[0]
        for i in range(33):
            notifications._insert(conn, key=f"action-{i}", category="action", kind="t1_paused",
                                  title="暂停", body="内容", source_kind="batch", source_id=str(i))
            ordinary.add("attention:notice:" + str(conn.execute("SELECT last_insert_rowid()").fetchone()[0]))
        for i in range(28):
            _seed_turn(conn, {"id": inv["conversation_id"]}, turn_id=f"failed{i}", status="failed", now=now)
            ordinary.add(f"attention:turn:failed{i}")
        _seed_turn(conn, {"id": inv["conversation_id"]}, turn_id="cancel", status="failed", error_code="cancelled")
        for i in range(11):
            reading_notifications.upsert_reading_notification(
                conn, space_id=space, book_id=book, persona_id="p_soren", thread_key=f"thread{i}", kind="reply")
        for row in conn.execute("SELECT id FROM reading_notifications"):
            waiting.add(reading_notifications.attention_key(conn, row["id"]))
        for table in ("reading_invitations", "reading_notifications", "starcore_notifications"):
            conn.execute(f"UPDATE {table} SET updated_at=?", (now,))
    expected = sorted(waiting, reverse=True) + sorted(ordinary, reverse=True)
    feed.mark_attention_read(s, [expected[0], "attention:turn:failed1", expected[-1]])
    built, statements = [], []
    original, readonly = feed._item, feed._readonly

    def watch(settings):
        conn = readonly(settings)
        conn.set_trace_callback(statements.append)
        return conn

    def render(**fields):
        built.append(fields["key"])
        return original(**fields)

    monkeypatch.setattr(feed, "_readonly", watch)
    monkeypatch.setattr(feed, "_item", render)
    times = []
    for _ in range(9):
        built.clear()
        statements.clear()
        start = perf_counter()
        counts = feed.collect_attention(s, limit=0)
        times.append((perf_counter() - start) * 1000)
    print("counts", counts, "cards", len(built), "SELECT", sum(q.lstrip().upper().startswith("SELECT") for q in statements),
          "median ms", round(median(times[2:]), 2))
    assert counts == {"items": [], "total": len(expected), "unread": len(expected)-3}
    assert not built
    for offset in range(0, len(expected)+10, 10):
        built.clear()
        page = feed.collect_attention(s, limit=10, offset=offset)
        ids = [row["id"] for row in page["items"]]
        assert ids == expected[offset:offset+10]
        assert sorted(built) == sorted(ids)
        assert page["total"] == len(expected) and page["unread"] == len(expected)-3


def test_pending_after_thirty_and_seven_day_boundary(client, settings, monkeypatch):
    from datetime import timedelta
    import hashlib
    from app.clock import iso_utc, utcnow
    from app.services import daily_tool_approvals

    persona = client.post("/api/daily/personas", json={"label": "车长"}).json()
    conv = client.post("/api/daily/conversations", json={"persona_id": persona["id"]}).json()
    now = utcnow().replace(hour=12, minute=0, second=0, microsecond=0)
    monkeypatch.setattr(feed, "utcnow", lambda: now)
    expected = set()
    with closing(connect(settings.db_path)) as c, tx(c):
        for delta in (0, 1):
            _seed_turn(c, conv, turn_id=f"edge{delta}", status="failed",
                       now=iso_utc(now - timedelta(days=7, seconds=delta)))
        attempt = _seed_turn(c, conv, turn_id="pending")
        c.execute("UPDATE daily_turns SET seq=10 WHERE id='pending'")
        for i in range(31):
            args = {"n": i}
            digest = hashlib.sha256(('{"n":%d}' % i).encode()).hexdigest()
            row = daily_tool_approvals.request(
                c, persona_id=persona["id"], conversation_id=conv["id"], turn_id="pending", tool_id="ext",
                scope={"package_id": "pkg", "tool": "send", "args_sha256": digest},
                display={"tool_name": "send", "package_id": "pkg", "arguments": args,
                         "call_id": str(i), "attempt_id": attempt})
            expected.add("attention:approval:" + row["id"])
    page = client.get("/api/starcore/attention?limit=100").json()
    keys = [x["id"] for x in page["items"]]
    assert set(keys[:31]) == expected
    assert "attention:turn:edge0" in keys and "attention:turn:edge1" not in keys
    assert client.get("/api/starcore/counts").json()["attention"] == {
        "total": page["total"], "unread": page["unread"]}
