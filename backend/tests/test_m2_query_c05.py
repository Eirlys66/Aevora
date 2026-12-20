"""M2-2 (C05): 查询文本生成与短句切话题防污染回归测试。"""
from __future__ import annotations

from contextlib import closing
from app.clock import utcnow_iso
from app.db import connect, tx
from app.services import daily_recall_query as drq
from tests.memory_fixtures import _conversation, _persona


def _seed_cooking_context(client, settings):
    pid = _persona(client)["id"]
    cid = _conversation(client, pid)["id"]
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        conn.execute("PRAGMA defer_foreign_keys = ON")
        for idx, (u, a) in enumerate([
            ("周末想做红烧肉，怎么焯水不腥？", "红烧肉先冷水下锅加料酒姜片焯水。"),
            ("那红烧肉要炖多久才软烂？", "小火慢炖四十分钟，最后大火收汁。"),
        ], 1):
            tid = f"t_cook_{idx}"
            conn.execute(
                "INSERT INTO daily_turns (id,conversation_id,idempotency_key,request_digest,"
                "status,attempt_count,seq,user_message_id,assistant_message_id,created_at,updated_at) "
                "VALUES (?,?,?,?,'completed',1,?,?,?,?,?)",
                (tid, cid, f"ck-{idx}", "d", idx, f"u_{idx}", f"a_{idx}", now, now),
            )
            conn.execute("INSERT INTO daily_source_messages (id,conversation_id,turn_id,content,created_at) VALUES (?,?,?,?,?)",
                         (f"u_{idx}", cid, tid, u, now))
            conn.execute("INSERT INTO daily_messages (id,conversation_id,turn_id,content,created_at) VALUES (?,?,?,?,?)",
                         (f"a_{idx}", cid, tid, a, now))
    return cid


def test_c05_self_contained_questions_and_codes_do_not_prepend_old_topic(client, settings):
    cid = _seed_cooking_context(client, settings)
    self_contained = [
        "SP-2B",
        "SP-2B 呢？",
        "2B 进度",
        "3A 报告结论",
        "2026年9月压测",
        "柚子最近胃口怎么样",
        "十月去海边看日出那次下雨了吗",
        "SP-2B 那个优化实验的实测报告结论是什么？",
    ]
    for q in self_contained:
        res = drq.build_query_text(settings, cid, "t_now", q)
        assert res["mode"] == "current", f"unexpected mode for {q!r}: {res}"
        assert res["turns"] == 0, f"must not prepend old turns for {q!r}: {res}"
        assert res["text"] == q
        assert "红烧肉" not in res["text"]


def test_c05_anaphora_and_underspecified_followups_keep_context(client, settings):
    cid = _seed_cooking_context(client, settings)
    # Explicit anaphora (including "那第二个呢" and code+anaphora) -> mode="anaphora", keeps up to 2 turns
    for q in ["那第二个呢", "你刚才说的第二种？", "刚才那个 SP-2B 呢", "继续说说"]:
        res = drq.build_query_text(settings, cid, "t_now", q)
        assert res["mode"] == "anaphora", f"expected anaphora for {q!r}: {res}"
        assert res["turns"] >= 1
        assert "红烧肉" in res["text"]

    # Ultra-short underspecified (<8 chars, no code/date) -> mode="short", keeps 1 recent turn
    for q in ["店名叫什么", "为什么呀", "具体点"]:
        res = drq.build_query_text(settings, cid, "t_now", q)
        assert res["mode"] == "short", f"expected short for {q!r}: {res}"
        assert res["turns"] == 1
        assert "红烧肉" in res["text"]
