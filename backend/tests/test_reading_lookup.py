"""回合级续读提示与小份查阅工具。"""
import json

import pytest

from app.errors import Forbidden, InvalidRequest
from app.services import (
    daily_tool_dispatch, reading_bookmarks, reading_door, reading_facts,
    reading_import, reading_journal, reading_reader, reading_spaces, reading_summaries,
    reading_threads, reading_tools,
)
from app.services.reading_permissions import record_chapter_opened
from test_reading_incremental import discussion, reply
from test_reading_partner_completion import PARTNER, USER, prepare


def lookup(s, sp, **query):
    return reading_tools.execute_tool(s, "p_soren", "reading_get_context", {"space_id": sp, **query})


def call(s, sp, seen, name="reading_read_range", **kwargs):
    return daily_tool_dispatch._execute_memory_tool(
        s, "p_soren", "fake-turn", 1, name, {"space_id": sp, **kwargs}, set(), {"used": 0},
        reading_contexts=seen,
    )


def test_first_resume_only_and_no_organizer(tmp_path):
    s, sp, hid = discussion(tmp_path)
    (tmp_path / "model_profiles.json").unlink()
    reading_reader.update_progress(s, sp, PARTNER, chapter_index=0, para_index=1, char_offset=2)
    reading_journal.create_journal(s, sp, PARTNER, {
        "title": "重逢", "body": "记下的想法", "anchor_chapter_index": 0, "anchor_para_index": 1,
    })
    seen = set()
    first = call(s, sp, seen, chapter_index=0)
    assert first["resumed_from_saved_progress"]
    assert first["read_start"]["char_offset"] == 2
    hint = json.dumps(first["resume_hint"], ensure_ascii=False)
    assert "尚未回答" in hint and "记下的想法" in hint and len(hint) <= 1500
    assert "resume_hint" not in call(s, sp, seen, chapter_index=0)
    assert "resume_hint" not in call(s, sp, set(), chapter_index=0, start_para_index=1)
    assert "resume_hint" not in call(s, sp, set(), chapter_index=0, from_saved_progress=False)
    other = set()
    ctx = call(s, sp, other, "reading_get_context")
    assert ctx["resume"]["fallback_excerpts"] and ctx["resume"]["pending_questions"]
    assert "resume_hint" not in call(s, sp, other, chapter_index=0)
    assert "resume_hint" in call(s, sp, set(), chapter_index=0)


def test_range_person_thread_and_small_pages(tmp_path):
    s, sp, hid = discussion(tmp_path)
    for i in range(10):
        reply(s, hid, f"寻找车票{i}")
    reading_threads.add_reply(s, hid, USER, body="车票PRIVATE", visibility="private")
    record_chapter_opened(s, sp, 1, USER)
    for i in range(2):
        reading_summaries.generate_chapter_summary(
            s, sp, i, USER, model_fn=lambda *_: {"content": json.dumps({"summary": f"故事{i}"})})
        reading_facts.record_fact_version(s, sp, USER, {
            "entity_name": "顾舟", "fact_key": "身份", "fact_value": f"身份{i}",
            "known_at_chapter": i, "known_at_para": i * 2 + 1, "known_at_char": 3,
        })
    result = lookup(s, sp, chapter_from=0, chapter_to=0, person="顾舟")
    assert len(result["items"]) == 1
    fact = result["items"][0]
    assert "身份0" in fact["text"] and fact["para_index"] == 1 and fact["char_offset"] == 3
    assert "身份1" not in json.dumps(result, ensure_ascii=False)
    assert lookup(s, sp, chapter_from=1, chapter_to=1, keyword="故事")["items"][0]["chapter_index"] == 1
    page = lookup(s, sp, keyword="车票")
    assert 0 < len(page["items"]) <= 8 and page["next_offset"]
    items = page["items"] + lookup(s, sp, keyword="车票", offset=page["next_offset"])["items"]
    assert len({i["id"] for i in items}) == 10 and "PRIVATE" not in json.dumps(items)
    assert all(i["highlight_id"] == hid and i["author_kind"] == "user" for i in items)
    assert len(json.dumps(page, ensure_ascii=False, separators=(",", ":"))) <= 6000
    with pytest.raises(InvalidRequest):
        lookup(s, sp, chapter_from=3, chapter_to=2)


def test_wait_skip_and_revoke(tmp_path):
    s, sp, hid = discussion(tmp_path)
    read = lambda: lookup(s, sp, keyword="尚未")["items"]
    assert read()
    bookmark = reading_bookmarks.create_bookmark(s, sp, USER, kind="wait", para_index=1, char_offset=2)
    assert not read()
    reading_bookmarks.release_bookmark(s, bookmark["id"], USER)
    reading_facts.record_fact_version(s, sp, USER, {
        "entity_name": "顾舟", "fact_key": "身份", "fact_value": "隐藏", "known_at_chapter": 1, "known_at_para": 3,
    })
    assert lookup(s, sp, person="顾舟")["items"]
    reading_spaces.update_space(s, sp, {"allow_ahead": False})
    record_chapter_opened(s, sp, 2, USER)
    assert not lookup(s, sp, person="顾舟")["items"]
    reading_door.set_manual_lock(s)
    with pytest.raises(Forbidden):
        read()
    reading_door.open_door(s)
    reading_spaces.update_space(s, sp, {"status": "revoked"})
    with pytest.raises(Forbidden):
        read()


@pytest.mark.parametrize("change", ["round", "version"])
def test_old_dialogue_never_crosses_scope(tmp_path, change):
    s, sp, hid = discussion(tmp_path)
    assert lookup(s, sp, keyword="尚未")["items"]
    if change == "round":
        reading_journal.start_reread_round(s, sp, USER, confirm=True)
    else:
        book = reading_reader.get_chapter(s, sp, 0, USER)["space"]["book_id"]
        reading_import.import_book(
            s, filename="换版.txt", raw="第一章 新版\n章节内容已替换。".encode(),
            duplicate_action="new_version", target_book_id=book,
        )
    record_chapter_opened(s, sp, 0, USER)
    assert not lookup(s, sp, keyword="尚未")["items"]
    assert "尚未" not in json.dumps(lookup(s, sp), ensure_ascii=False)


def test_exact_relocation_keeps_original_thread_but_not_old_summary(tmp_path):
    s, sp, hid = discussion(tmp_path)
    reading_summaries.generate_chapter_summary(
        s, sp, 0, USER, model_fn=lambda *_: {"content": '{"summary":"旧版概要"}'})
    book = reading_reader.get_chapter(s, sp, 0, USER)["space"]["book_id"]
    reading_import.retry_or_reparse_book(s, book)
    record_chapter_opened(s, sp, 0, USER)
    assert lookup(s, sp, keyword="尚未")["items"][0]["highlight_id"] == hid
    assert not lookup(s, sp, keyword="旧版概要")["items"]


def test_replaced_book_drops_unmatched_pending_from_context(tmp_path):
    s, sp, hid = discussion(tmp_path)
    book = reading_reader.get_chapter(s, sp, 0, USER)["space"]["book_id"]
    reading_import.import_book(s, filename="换版.txt", raw="第一章 新版\n章节内容已替换。".encode(),
                               duplicate_action="new_version", target_book_id=book)
    record_chapter_opened(s, sp, 0, USER)
    assert "尚未" not in json.dumps(lookup(s, sp), ensure_ascii=False)


def test_chat_loop_keeps_hint_state_across_calls(client, settings, monkeypatch):
    from contextlib import closing
    from app.db import connect
    from app.services import daily_builtin_tools
    from app.services.reading_permissions import persona_reader
    from test_daily_builtin_tools import _call, _model, _result, _send, _setup

    conv = _setup(client, monkeypatch)
    with closing(connect(settings.db_path)) as c:
        pid = c.execute("SELECT persona_id FROM daily_conversations WHERE id=?", (conv,)).fetchone()[0]
    book = reading_import.import_book(settings, filename="长夜.txt", raw="第一章 山谷\n静静地看着车窗外。".encode())
    sp = reading_spaces.invite_persona_space(settings, book["book"]["id"], pid)["id"]
    record_chapter_opened(settings, sp, 0, USER)
    reading_reader.update_progress(settings, sp, persona_reader(pid), chapter_index=0, para_index=1, char_offset=2)
    params = {"tool_name": "reading_read_range", "arguments": {"space_id": sp, "chapter_index": 0}}
    calls = [[_call(daily_builtin_tools.CALL_TOOL, params) | {"id": n}] for n in ("first", "next")]
    seen = _model(monkeypatch, calls)
    _send(client, conv)
    assert "resume_hint" in _result(seen, "first")["result"]
    assert "resume_hint" not in _result(seen, "next")["result"]
