"""近况逐消息窗口，使用实际任务、消息表与发布校验。"""
import json
from contextlib import closing

import pytest

from app.db import connect, tx
from app.services import daily_user_profile_jobs as jobs
from app.services import daily_user_profile_worker as worker
from test_daily_user_profile import URL, configured, item, response, seed


def reply(settings, uid, text, stamp):
    with closing(connect(settings.db_path)) as conn, tx(conn):
        conn.execute("INSERT INTO daily_messages(id,conversation_id,turn_id,content,created_at) "
                     "SELECT ?,conversation_id,turn_id,?,? FROM daily_source_messages WHERE id=?",
                     ("reply-"+uid, text, stamp, uid))


def test_last_twelve_individual_messages_and_trigger_label(configured):
    client, settings = configured
    cid = None
    for i in range(13):
        uid, cid = seed(client, settings, text=f"问题{i}", when=f"2026-12-15T00:{i:02}:00Z",
                        cid=cid, enqueue=i == 12)
        reply(settings, uid, f"回答{i}", f"2026-12-15T00:{i:02}:10Z")
    job = jobs.claim(settings)
    system, material = worker.request_messages(job)
    messages = json.loads(material["content"])
    assert [m["text"] for m in messages] == ["回答6"] + [
        text for i in range(7, 12) for text in (f"问题{i}", f"回答{i}")] + ["问题12"]
    assert [m["source"] for m in messages if m["speaker"] == "user"] == [f"U{i}" for i in range(1, 7)]
    assert all(m["source"] == "" and m["time"].endswith(":10Z")
               for m in messages if m["speaker"] == "assistant")
    assert "本次触发：U6" in system["content"]
    assert job["payload"]["labeled"]["U6"]["id"] == uid


@pytest.mark.parametrize("delay", [0, 10])
def test_delayed_worker_never_sees_trigger_reply_or_future_turn(configured, delay):
    client, settings = configured
    stamp = "2026-12-15T10:00:00Z"
    old, cid = seed(client, settings, text="之前的话", when=stamp, enqueue=False)
    reply(settings, old, "之前的回答", stamp)
    current, _ = seed(client, settings, cid=cid, text="你现在在做什么？", when=stamp)
    reply(settings, current, "我在准备下周的展览。", f"2026-12-15T10:00:{delay:02}Z")
    seed(client, settings, cid=cid, text="未来消息", when=stamp, enqueue=False)
    def check(profile, messages):
        assert [m["text"] for m in json.loads(messages[1]["content"])] == [
            "之前的话", "之前的回答", "你现在在做什么？"]
        return response()
    assert worker.run_once(settings, request_model=check)


def test_late_previous_reply_and_wake_do_not_enter_context(configured):
    client, settings = configured
    old, cid = seed(client, settings, text="先前问题", when="2026-12-15T10:00:00Z", enqueue=False)
    reply(settings, old, "迟到的回复", "2026-12-15T11:00:00Z")
    wake, _ = seed(client, settings, cid=cid, kind="autonomous_wake", when="2026-12-15T10:01:00Z", enqueue=False)
    reply(settings, wake, "自主发言", "2026-12-15T10:01:01Z")
    seed(client, settings, cid=cid, text="新问题", when="2026-12-15T10:02:00Z")
    job = jobs.claim(settings)
    assert [m["text"] for m in job["payload"]["transcript"]] == ["先前问题", "新问题"]


@pytest.mark.parametrize("reclaim", [False, True])
def test_changed_context_never_relabels_a_saved_result(configured, reclaim):
    client, settings = configured
    old, cid = seed(client, settings, when="2026-12-15T09:00:00Z", enqueue=False)
    reply(settings, old, "旧回复", "2026-12-15T09:01:00Z")
    seed(client, settings, cid=cid, when="2026-12-15T09:02:00Z")
    job = jobs.claim(settings)
    result = {"parsed":{"updates":[item(sources=["U2"])]}}
    assert jobs.save_result(settings, job, result)
    with closing(connect(settings.db_path)) as c, tx(c):
        c.execute("UPDATE daily_messages SET content='新回复' WHERE id=?", ("reply-"+old,))
        if reclaim:
            c.execute("UPDATE daily_user_profile_jobs SET lease_until='2000-01-01T00:00:00Z'")
    if reclaim:
        job = jobs.claim(settings)
        assert job["payload"]["transcript"][1]["text"] == "旧回复"
    assert not jobs.apply_result(settings, job, result)
    assert not client.get(URL).json()["items"]
    retry = jobs.claim(settings)
    assert retry["result_json"] is None and retry["payload"]["transcript"][1]["text"] == "新回复"
