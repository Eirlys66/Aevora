"""Batch 2 data-equivalence & isolation verification for seed_completed_turns."""
from __future__ import annotations

from app.db import connect
from app.services import daily_distillation as dd, daily_model_io
from distill_seed_fixtures import seed_completed_turns
from test_daily_distillation import _configure, _conversation, _make_model, _persona, _send


def test_seed_completed_turns_is_equivalent_to_real_http_sends(client, settings, monkeypatch):
    _configure(client, "assistant_primary")
    _configure(client, "memory_processing")
    monkeypatch.setattr(daily_model_io, "_request_model", _make_model())
    persona = _persona(client)
    conv_http = _conversation(client, persona["id"])
    conv_seed = _conversation(client, persona["id"])
    for cid in (conv_http["id"], conv_seed["id"]):
        assert client.patch(f"/api/daily/conversations/{cid}", json={"retain_count": 10}).status_code == 200

    contents = [f"等价验证第 {i} 轮" for i in range(8)]
    for i, text in enumerate(contents):
        assert _send(client, conv_http["id"], text, key=f"eq-http-{i}").status_code == 200
    assert seed_completed_turns(settings, conv_seed["id"], contents, key_prefix="eq-seed") == 8

    msgs_http = client.get(f"/api/daily/conversations/{conv_http['id']}/messages").json()["messages"]
    msgs_seed = client.get(f"/api/daily/conversations/{conv_seed['id']}/messages").json()["messages"]
    assert [(m["role"], m["content"]) for m in msgs_seed] == [(m["role"], m["content"]) for m in msgs_http]

    conn = connect(settings.db_path)
    try:
        def _snapshot(cid: str):
            turns = [
                (r["seq"], r["status"], r["attempt_count"], r["turn_kind"], r["error_code"])
                for r in conn.execute(
                    "SELECT seq, status, attempt_count, turn_kind, error_code "
                    "FROM daily_turns WHERE conversation_id=? ORDER BY seq",
                    (cid,),
                ).fetchall()
            ]
            attempts = [
                (r["attempt_no"], r["status"], r["context_schema_version"], r["finished_at"] is not None, r["error_code"])
                for r in conn.execute(
                    "SELECT a.attempt_no, a.status, a.context_schema_version, a.finished_at, a.error_code "
                    "FROM daily_turn_attempts a JOIN daily_turns t ON t.id=a.turn_id "
                    "WHERE t.conversation_id=? ORDER BY t.seq, a.attempt_no",
                    (cid,),
                ).fetchall()
            ]
            sources = [
                (r["content"], r["origin"], r["attachments"])
                for r in conn.execute(
                    "SELECT s.content, s.origin, s.attachments "
                    "FROM daily_source_messages s JOIN daily_turns t ON t.id=s.turn_id "
                    "WHERE s.conversation_id=? ORDER BY t.seq",
                    (cid,),
                ).fetchall()
            ]
            replies = [
                (r["role"], r["content"], r["source_kind"], r["model_role"], r["model_name"])
                for r in conn.execute(
                    "SELECT m.role, m.content, m.source_kind, m.model_role, m.model_name "
                    "FROM daily_messages m JOIN daily_turns t ON t.id=m.turn_id "
                    "WHERE m.conversation_id=? ORDER BY t.seq",
                    (cid,),
                ).fetchall()
            ]
            conv = conn.execute(
                "SELECT title, distill_idle_anchor_at FROM daily_conversations WHERE id=?",
                (cid,),
            ).fetchone()
            return turns, attempts, sources, replies, conv["title"], conv["distill_idle_anchor_at"] is not None

        t_h, a_h, s_h, r_h, title_h, anchor_h = _snapshot(conv_http["id"])
        t_s, a_s, s_s, r_s, title_s, anchor_s = _snapshot(conv_seed["id"])
        assert len(t_s) == len(t_h) == 8
        assert t_s == t_h
        assert len(a_s) == len(a_h) == 8
        assert a_s == a_h
        assert s_s == s_h
        assert r_s == r_h
        assert title_s == title_h
        assert anchor_s == anchor_h is False

        st_http = dd.pending_state(conn, conv_http["id"], 10)
        st_seed = dd.pending_state(conn, conv_seed["id"], 10)
        assert len(st_seed["pending"]) == len(st_http["pending"]) == 6
        assert len(st_seed["retained"]) == len(st_http["retained"]) == 10
        assert [(m["turn_seq"], m["content"]) for m in st_seed["pending"]] == [
            (m["turn_seq"], m["content"]) for m in st_http["pending"]
        ]
        assert [(m["turn_seq"], m["content"]) for m in st_seed["retained"]] == [
            (m["turn_seq"], m["content"]) for m in st_http["retained"]
        ]
    finally:
        conn.close()

    res_http = client.post(f"/api/daily/conversations/{conv_http['id']}/distillations", json={"intent": "manual"}).json()
    res_seed = client.post(f"/api/daily/conversations/{conv_seed['id']}/distillations", json={"intent": "manual"}).json()
    assert res_seed["status"] == res_http["status"] == "succeeded"
    assert res_seed["message_count"] == res_http["message_count"] == 6
    assert res_seed["output_kind"] == res_http["output_kind"] == "atomic"


def test_seed_completed_turns_is_strictly_isolated_between_conversations(client, settings):
    persona = _persona(client)
    conv_a = _conversation(client, persona["id"])
    conv_b = _conversation(client, persona["id"])

    assert seed_completed_turns(settings, conv_a["id"], [f"隔离消息-{i}" for i in range(5)], key_prefix="iso") == 5

    conn = connect(settings.db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM daily_turns WHERE conversation_id=?", (conv_a["id"],)).fetchone()[0] == 5
        assert conn.execute(
            "SELECT COUNT(*) FROM daily_turn_attempts a JOIN daily_turns t ON t.id=a.turn_id WHERE t.conversation_id=?",
            (conv_a["id"],),
        ).fetchone()[0] == 5
        assert conn.execute("SELECT COUNT(*) FROM daily_turns WHERE conversation_id=?", (conv_b["id"],)).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM daily_turn_attempts a JOIN daily_turns t ON t.id=a.turn_id WHERE t.conversation_id=?",
            (conv_b["id"],),
        ).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM daily_source_messages WHERE conversation_id=?", (conv_b["id"],)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM daily_messages WHERE conversation_id=?", (conv_b["id"],)).fetchone()[0] == 0
        assert conn.execute(
            "SELECT distill_idle_anchor_at FROM daily_conversations WHERE id=?",
            (conv_b["id"],),
        ).fetchone()[0] is None
    finally:
        conn.close()


def test_seed_completed_turns_matches_idle_anchor_in_idle_mode(client, settings, monkeypatch):
    _configure(client, "assistant_primary")
    monkeypatch.setattr(daily_model_io, "_request_model", _make_model())
    persona = _persona(client)
    conv_http = _conversation(client, persona["id"])
    conv_seed = _conversation(client, persona["id"])
    for cid in (conv_http["id"], conv_seed["id"]):
        assert client.patch(f"/api/daily/conversations/{cid}", json={"distill_mode": "idle"}).status_code == 200

    assert _send(client, conv_http["id"], "空闲模式校验", key="idle-http-1").status_code == 200
    assert seed_completed_turns(settings, conv_seed["id"], ["空闲模式校验"], key_prefix="idle-seed") == 1

    conn = connect(settings.db_path)
    try:
        a_http = conn.execute("SELECT distill_idle_anchor_at FROM daily_conversations WHERE id=?", (conv_http["id"],)).fetchone()[0]
        a_seed = conn.execute("SELECT distill_idle_anchor_at FROM daily_conversations WHERE id=?", (conv_seed["id"],)).fetchone()[0]
        assert a_http is not None and a_seed is not None
    finally:
        conn.close()
