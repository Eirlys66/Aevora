"""精读取文凭据、个人进度和伙伴超前整理的边界（仅伙伴完整 deep_read 触发）。"""
import json
from contextlib import closing

import pytest

from app.db import connect, tx
from app.errors import Forbidden
from app.services import (
    notification_attention, reading_auto_organize as queue, reading_export_backup,
    reading_facts, reading_memory_view, reading_organize_worker as worker,
    reading_organizer, reading_reader, reading_resume, reading_spaces, reading_summaries,
)
from app.services.reading_permissions import owner_reader, persona_reader, record_chapter_opened
from test_reading_chat_range import read
from test_reading_phase3_wrapup import _import_chapters, _make_settings, _save_mock_role

USER = owner_reader("owner")
PARTNER = persona_reader("p_soren")


def prepare(tmp_path, length=20, count=15):
    s = _make_settings(tmp_path)
    _save_mock_role(s, "reading_processing", "mock-org")
    book = _import_chapters(s, "列车", [(f"第{i+1}章 站台", "甲" * length) for i in range(count)])
    sp = reading_spaces.invite_persona_space(
        s, book["book"]["id"], "p_soren", boundary_mode="independent", allow_ahead=True,
    )["id"]
    reading_organizer.acknowledge_organizer_disclosure(s, sp, USER)
    queue.set_auto_organize_enabled(s, sp, USER, True)
    return s, sp


def save(s, sp, ch, start, end, who=PARTNER):
    p = reading_reader.get_chapter(s, sp, ch, USER)["paragraphs"][-1]["para_index"]
    return reading_reader.update_progress(
        s, sp, who, chapter_index=ch, para_index=p, char_offset=end,
        read_spans=[[p, start, p, end]], mark_read=True,
    )


def test_no_combining_or_claiming_unread_text(tmp_path):
    s, sp = prepare(tmp_path, length=7000)
    record_chapter_opened(s, sp, 0, USER)
    save(s, sp, 0, 0, 3000, USER)
    save(s, sp, 0, 3000, 7000, PARTNER)
    assert queue.get_auto_organize_state(s, sp, USER)["counts"]["queued"] == 0
    first = read(s, sp, 0, from_saved_progress=False)
    assert queue.get_auto_organize_state(s, sp, USER)["counts"]["queued"] == 0
    with closing(connect(s.db_path)) as c, tx(c):
        c.execute("UPDATE reading_processing_records SET created_at='2026-01-01T00:00:00Z' WHERE engagement_kind='deep_read'")
    read(s, sp, 0, start_para_index=first["read_end"]["para_index"],
         start_char_offset=first["read_end"]["char_offset"])
    assert queue.get_auto_organize_state(s, sp, USER)["counts"]["queued"] == 1
    save(s, sp, 0, 0, 7000, USER)
    save(s, sp, 0, 0, 7000, PARTNER)
    assert queue.get_auto_organize_state(s, sp, USER)["counts"]["queued"] == 1


def test_fifteen_vs_ten_and_reuse(tmp_path):
    s, sp = prepare(tmp_path)
    for ch in range(10):
        record_chapter_opened(s, sp, ch, USER)
    read(s, sp, 14)
    assert queue.get_auto_organize_state(s, sp, USER)["counts"]["queued"] == 1
    calls = []

    def model(*args):
        calls.append(args)
        return {"content": json.dumps({"summary": "FUTURE", "facts": [
            {"entity_name": "人物", "fact_key": "身份", "fact_value": "FUTURE", "known_at_chapter": 0},
        ]})}

    assert worker.run_organize_worker_round(s, model_fn=model)["ran"] == 0
    worker.set_worker_enabled(s, True)
    result = worker.run_organize_worker_round(s, model_fn=model)
    assert result["ran"] == len(calls) == 1
    assert result["results"][0]["status"] == "succeeded"
    assert "FUTURE" in json.dumps(reading_resume.build_resume_context(s, sp, PARTNER))
    assert reading_facts.list_facts_as_of(s, sp, PARTNER)
    assert not reading_summaries.list_chapter_summaries(s, sp, USER)
    assert not reading_facts.list_facts_as_of(s, sp, USER, include_history=True, as_of_chapter=14)
    for obj in [reading_memory_view.inspect_memory(s, sp), reading_resume.build_resume_context(s, sp, USER),
                notification_attention.collect_attention(s), queue.get_auto_organize_state(s, sp, USER),
                *(reading_export_backup.export_reading_data(s, space_id=sp, fmt=f, include_private=True)
                  for f in ("json", "markdown"))]:
        assert "FUTURE" not in json.dumps(obj)
    with pytest.raises(Forbidden):
        reading_summaries.generate_stage_summary(s, sp, 0, 14, USER, model_fn=model)
    record_chapter_opened(s, sp, 14, USER)
    assert reading_summaries.list_chapter_summaries(s, sp, USER)[0]["summary_text"] == "FUTURE"
    assert reading_facts.list_facts_as_of(s, sp, USER, as_of_chapter=14)
    save(s, sp, 14, 0, 20, USER)
    assert not worker.run_organize_worker_round(s, model_fn=model)["ran"]
    assert len(calls) == 1


def test_owner_first_and_existing_revision(tmp_path):
    s, sp = prepare(tmp_path)
    record_chapter_opened(s, sp, 0, USER)
    save(s, sp, 0, 0, 20, USER)
    assert queue.get_auto_organize_state(s, sp, USER)["counts"]["queued"] == 0
    read(s, sp, 0)
    assert queue.get_auto_organize_state(s, sp, USER)["counts"]["queued"] == 1
    res = reading_summaries.generate_chapter_summary(
        s, sp, 0, USER, model_fn=lambda *_: {"content": '{"summary":"first"}'})
    reading_summaries.update_chapter_summary(s, res["summary"]["id"], USER, {"summary_text": "edited"})
    result = queue.run_auto_organize_queue(s, sp, USER, model_fn=lambda *_: pytest.fail("duplicate"))
    assert result["processed"][0]["status"] == "skipped_manual"
    assert reading_summaries.list_chapter_summaries(s, sp, PARTNER)[0]["summary_text"] == "edited"


def test_new_wait_after_queued_and_hidden_error(tmp_path):
    from app.services import reading_bookmarks
    s, sp = prepare(tmp_path)
    read(s, sp, 0)
    record_chapter_opened(s, sp, 0, USER)
    bm = reading_bookmarks.create_bookmark(s, sp, USER, para_index=1, char_offset=10, kind="wait")
    job = worker.claim_next_organize_job(s, "test")
    assert job is not None
    result = worker.process_claimed_job(s, job, model_fn=lambda *_: pytest.fail("partial summary"))
    assert result["status"] == "failed"
    reading_bookmarks.release_bookmark(s, bm["id"], USER)
    queue.retry_auto_organize_job(s, job["id"], USER, model_fn=lambda *_: {"content": '{"summary":"OK"}'})
    read(s, sp, 1)

    def error(*_):
        raise RuntimeError("FUTURE")

    assert "FUTURE" not in json.dumps(queue.run_auto_organize_queue(s, sp, USER, model_fn=error))


def test_partial_stage_visible_only_for_opened_sources(tmp_path):
    s, sp = prepare(tmp_path, count=3)
    record_chapter_opened(s, sp, 0, USER)

    def model(*_):
        return {"content": '{"summary":"PARTIAL"}'}

    reading_summaries.generate_chapter_summary(s, sp, 0, USER, model_fn=model)
    row = reading_summaries.generate_stage_summary(s, sp, 0, 29, USER, model_fn=model)["summary"]
    assert row["missing_chapters"] == [1, 2]
    assert reading_summaries.list_stage_summaries(s, sp, USER)[0]["id"] == row["id"]
    reading_summaries.update_stage_summary(s, row["id"], USER, {"summary_text": "edited"})
    assert reading_memory_view.inspect_memory(s, sp)["groups"]["stage_summaries"][0]["body"] == "edited"

    reading_summaries.generate_chapter_summary(s, sp, 2, USER, model_fn=model)
    mixed = reading_summaries.generate_stage_summary(s, sp, 0, 2, USER, model_fn=model)["summary"]
    assert mixed["missing_chapters"] == [1]
    assert [r["id"] for r in reading_summaries.list_stage_summaries(s, sp, USER)] == [row["id"]]
    assert len(reading_memory_view.inspect_memory(s, sp)["groups"]["stage_summaries"]) == 1
    with pytest.raises(Forbidden):
        reading_summaries.update_stage_summary(s, mixed["id"], USER, {"summary_text": "edited"})
    record_chapter_opened(s, sp, 2, USER)
    assert len(reading_summaries.list_stage_summaries(s, sp, USER)) == 2
