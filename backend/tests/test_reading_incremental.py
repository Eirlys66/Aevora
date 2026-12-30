"""自动二次整理只处理明确授权的连续完整窗口和变动讨论。"""
import json
from contextlib import closing

import pytest

from app.db import connect, tx
from app.errors import Forbidden
from app.services import (
    reading_auto_organize as queue, reading_door, reading_highlights, reading_journal,
    reading_organize_worker as worker, reading_resume, reading_summaries as summaries, reading_threads,
)
from app.services.reading_permissions import record_chapter_opened
from test_reading_partner_completion import USER, PARTNER, prepare


def opt(s, sp, enabled=True, reader=USER):
    return queue.set_incremental_enabled(s, sp, reader, enabled)


def cycle(s, model):
    return worker.run_organize_worker_round(s, max_jobs=2, model_fn=model)


def reply(s, hid, text):
    return reading_threads.add_reply(s, hid, USER, body=text, interaction_mode="leave_for_partner")


def discussion(tmp_path):
    s, sp = prepare(tmp_path)
    record_chapter_opened(s, sp, 0, USER)
    hid = reading_highlights.create_highlight(s, sp, USER, {
        "start_para_index": 1, "start_char_offset": 0, "end_para_index": 1,
        "end_char_offset": 5, "visibility": "space", "note_text": "原句笔记",
    })["id"]
    reply(s, hid, "尚未回答")
    return s, sp, hid


def test_permission_and_coalesced_replies(tmp_path):
    s, sp, hid = discussion(tmp_path)
    calls = []

    def model(profile, msgs):
        calls.append(msgs[-1]["content"])
        return {"content": '{"digest":"各有看法"}'}

    worker.set_worker_enabled(s, True)
    assert not cycle(s, model)["ran"]
    with pytest.raises(Forbidden):
        opt(s, sp, reader=PARTNER)
    opt(s, sp)
    reading_threads.add_reply(s, hid, PARTNER, body="伙伴意见", interaction_mode="partner_reply")
    pending = reply(s, hid, "未解问题")
    reading_threads.add_reply(s, hid, USER, body="PRIVATE", visibility="private")
    assert not calls
    assert cycle(s, model)["ran"] == 1
    assert len(calls) == 1
    assert all(w in calls[0] for w in ["user", "persona", "伙伴意见", "未解问题", "甲甲甲甲甲"])
    assert "PRIVATE" not in calls[0]
    record = summaries.list_annotation_digests(s, sp, USER)[0]
    assert any(t["annotation_id"] == pending["id"] and t["highlight_id"] == hid for t in record["open_threads"])
    assert "未解问题" in json.dumps(reading_resume.build_resume_context(s, sp, PARTNER)["pending_questions"], ensure_ascii=False)
    assert not cycle(s, model)["ran"]
    reply(s, hid, "第一条")
    reply(s, hid, "第二条")
    assert cycle(s, model)["ran"] == 1
    assert len(calls) == 2 and "第二条" in calls[-1]
    summaries.update_annotation_digest(s, record["id"], USER, {"digest_text": "手改"})
    reply(s, hid, "新变化")
    assert not cycle(s, model)["ran"]
    assert summaries.list_annotation_digests(s, sp, USER)[0]["digest_text"] == "手改"


def test_full_stage_only_and_refresh(tmp_path):
    s, sp = prepare(tmp_path, count=30)
    opt(s, sp)
    worker.set_worker_enabled(s, True)
    chapters = {}
    calls = []

    def model(profile, msgs):
        calls.append(msgs[-1]["content"])
        return {"content": '{"summary":"阶段结果"}'}

    for ch in [*range(29), 29]:
        record_chapter_opened(s, sp, ch, USER)
        if ch == 29:
            assert not cycle(s, model)["ran"]
        chapters[ch] = summaries.generate_chapter_summary(
            s, sp, ch, USER, model_fn=lambda *_: {"content": '{"summary":"章内梗概"}'})["summary"]
    assert cycle(s, model)["ran"] == 1
    assert len(calls) == 1 and calls[0].count("章内梗概") == 30 and "甲甲甲" not in calls[0]
    assert not cycle(s, model)["ran"]
    summaries.update_chapter_summary(s, chapters[8]["id"], USER, {"summary_text": "新梗概"})
    assert cycle(s, model)["ran"] == 1 and "新梗概" in calls[-1]
    row = summaries.list_stage_summaries(s, sp, USER)[0]
    assert row["coverage_complete"]
    summaries.update_stage_summary(s, row["id"], USER, {"summary_text": "手动阶段"})
    summaries.update_chapter_summary(s, chapters[5]["id"], USER, {"summary_text": "再改"})
    assert not cycle(s, model)["ran"] and len(calls) == 2


def test_revoke_during_request_and_reread(tmp_path):
    s, sp, hid = discussion(tmp_path)
    opt(s, sp)
    calls = []

    def revoke(*_):
        calls.append(1)
        assert not cycle(s, revoke)["ran"]
        opt(s, sp, False)
        return {"content": '{"digest":"过期"}'}

    assert not cycle(s, revoke)["ran"]
    worker.set_worker_enabled(s, True)
    reading_door.set_manual_lock(s)
    assert not cycle(s, revoke)["ran"]
    reading_door.open_door(s)
    assert cycle(s, revoke)["ran"] == 1
    assert len(calls) == 1 and not summaries.list_annotation_digests(s, sp, USER)
    opt(s, sp)
    reading_journal.start_reread_round(s, sp, USER, confirm=True)
    assert not queue.get_auto_organize_state(s, sp, USER)["incremental_enabled"]


def test_failure_does_not_repeat_and_manual_stays_available(tmp_path):
    s, sp, hid = discussion(tmp_path)
    opt(s, sp)
    worker.set_worker_enabled(s, True)

    def fail(*_):
        raise RuntimeError("provider")

    assert cycle(s, fail)["results"][0]["status"] == "failed"
    assert not cycle(s, fail)["ran"]
    assert queue.get_auto_organize_state(s, sp, USER)["incremental_failed"]
    row = summaries.generate_annotation_digest(
        s, sp, USER, chapter_index=0, model_fn=lambda *_: {"content": '{"digest":"手动"}'})
    assert row["digest"]["digest_text"] == "手动"


def test_expired_claim_cannot_publish_or_clear_replacement(tmp_path):
    from app.services import reading_incremental
    s, sp, hid = discussion(tmp_path)
    opt(s, sp)
    worker.set_worker_enabled(s, True)

    def take_over(*_):
        with closing(connect(s.db_path)) as c, tx(c):
            c.execute("UPDATE meta SET value=json_set(value, '$.expires','2020-01-01T00:00:00Z') WHERE key=?",
                      (reading_incremental.PREFIX + sp,))
        result = cycle(s, lambda *_: {"content": '{"digest":"新领取"}'})
        assert result["results"][0]["status"] == "succeeded"
        return {"content": '{"digest":"迟到"}'}

    assert cycle(s, take_over)["results"][0]["status"] == "superseded"
    assert summaries.list_annotation_digests(s, sp, USER)[0]["digest_text"] == "新领取"
    assert not cycle(s, take_over)["ran"]


def test_stale_confirmation_and_parent_toggle(tmp_path):
    from app.errors import Conflict
    s, sp, hid = discussion(tmp_path)
    grant = queue.get_auto_organize_state(s, sp, USER)["incremental_scope"]
    with pytest.raises(Conflict):
        queue.set_incremental_enabled(s, sp, USER, True, expected_scope="old")
    assert queue.set_incremental_enabled(s, sp, USER, True, expected_scope=grant)["incremental_enabled"]
    queue.set_auto_organize_enabled(s, sp, USER, False)
    assert not queue.set_auto_organize_enabled(s, sp, USER, True)["incremental_enabled"]


def test_private_changes_do_not_rebill_shared_discussion(tmp_path):
    s, sp, hid = discussion(tmp_path)
    opt(s, sp)
    worker.set_worker_enabled(s, True)
    assert cycle(s, lambda *_: {"content": '{"digest":"done"}'})["ran"] == 1
    reading_threads.add_reply(s, hid, USER, body="私下想法", visibility="private")
    assert not cycle(s, lambda *_: pytest.fail("private reply triggered model"))["ran"]
    private = reading_highlights.create_highlight(s, sp, USER, {
        "start_para_index": 1, "start_char_offset": 5, "end_para_index": 1,
        "end_char_offset": 7, "visibility": "private",
    })
    reading_highlights.update_highlight(s, private["id"], USER, {"note_text": "私下"})
    reading_highlights.delete_highlight(s, private["id"], USER)
    assert not cycle(s, lambda *_: pytest.fail("private highlight triggered model"))["ran"]
