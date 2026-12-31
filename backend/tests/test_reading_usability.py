from app.db import connect, tx
from contextlib import closing
"""共读时继续翻页、调整样式和自由转述的回归。"""
import json

from app.services import (
    reading_auto_organize, reading_highlights, reading_import, reading_organizer,
    reading_reader, reading_spaces, reading_summaries,
)
from app.services import reading_permissions
from app.services.reading_permissions import owner_reader, persona_reader
from test_reading_phase3_wrapup import _make_settings, _save_mock_role

owner = owner_reader("owner")
persona = persona_reader("p_soren")


def _read_first(tmp_path):
    s = _make_settings(tmp_path)
    text = "第一章 离站\n他站在车站外，直到最后一点灯光消失。\n第二章 月台\n第二天，他又回来了。"
    book = reading_import.import_book(s, filename="沿途.txt", raw=text.encode())["book"]
    sp = reading_spaces.invite_persona_space(s, book["id"], "p_soren")["id"]
    reading_organizer.acknowledge_organizer_disclosure(s, sp, owner)
    reading_permissions.record_chapter_opened(s, sp, 0, owner)
    reading_reader.update_progress(
        s, sp, owner, chapter_index=0, para_index=1, char_offset=18,
        read_spans=[[0, 0, 1, 18]], mark_read=True,
    )
    return s, sp


def test_next_page_during_summary_and_free_paraphrase(tmp_path):
    s, sp = _read_first(tmp_path)

    def model(_, messages):
        assert "第二天" not in str(messages)
        reading_permissions.record_chapter_opened(s, sp, 1, owner)
        reading_reader.update_progress(
            s, sp, owner, chapter_index=1, para_index=3, char_offset=3,
            read_spans=[[2, 0, 3, 3]], mark_read=True,
        )
        return {"content": json.dumps({"summary": "他似乎舍不得离开。"})}

    reading_summaries.generate_chapter_summary(s, sp, 0, owner, model_fn=model)
    rows = reading_summaries.list_chapter_summaries(s, sp, persona)
    assert [x["summary_text"] for x in rows] == ["他似乎舍不得离开。"]


def test_optional_model_coordinates_do_not_break_summary(tmp_path):
    s, sp = _read_first(tmp_path)
    def model(*_):
        fact = {"entity_name": "旅客", "fact_key": "地点", "fact_value": "车站",
                "known_at_para": "第一段", "known_at_char": None, "known_at_chapter": 99}
        return {"content": json.dumps({"summary": "他留在车站。", "facts": [fact]})}

    result = reading_summaries.generate_chapter_summary(s, sp, 0, owner, model_fn=model)
    assert result["summary"]["summary_text"] == "他留在车站。"
    fact = result["facts_added"][0]
    assert (fact["known_at_chapter"], fact["known_at_para"]) == (0, 1)


def test_style_change_preserves_digest_but_privacy_change_removes_it(tmp_path):
    s, sp = _read_first(tmp_path)
    h = reading_highlights.create_highlight(s, sp, owner, {
        "start_para_index": 1, "start_char_offset": 0, "end_para_index": 1,
        "end_char_offset": 6, "visibility": "space", "note_text": "他在等谁？",
    })
    def model(*_):
        reading_highlights.update_highlight(s, h["id"], owner, {"color_key": "rose"})
        return {"content": json.dumps({"digest": "我们猜他在等人。"})}

    reading_summaries.generate_annotation_digest(s, sp, owner, model_fn=model)
    reading_highlights.update_highlight(s, h["id"], owner, {"style": "wavy"})
    assert len(reading_summaries.list_annotation_digests(s, sp, persona)) == 1
    reading_highlights.update_highlight(s, h["id"], owner, {"visibility": "private"})
    assert reading_summaries.list_annotation_digests(s, sp, persona) == []


def test_duplicate_heading_not_required_and_never_marked_read(tmp_path):
    s = _make_settings(tmp_path)
    _save_mock_role(s, "reading_processing", "mock")
    book = reading_import.import_book(s, filename="灯.txt", raw="第一章 车灯\n灯光渐暗。".encode())["book"]
    sp = reading_spaces.invite_persona_space(s, book["id"], "p_soren")["id"]
    reading_organizer.acknowledge_organizer_disclosure(s, sp, owner)
    reading_auto_organize.set_auto_organize_enabled(s, sp, owner, True)
    reading_reader.update_progress(
        s, sp, owner, chapter_index=0, para_index=1, char_offset=5,
        read_spans=[[1, 0, 1, 5]], mark_read=True,
    )
    assert reading_auto_organize.get_auto_organize_state(s, sp, owner)["counts"]["queued"] == 0
    assert reading_reader.get_progress(s, sp, owner)["self"]["read_spans"] == [[1, 0, 1, 5]]
    reading_permissions.record_chapter_opened(s, sp, 0, owner)
    ver_id = reading_reader.get_chapter(s, sp, 0, owner)["chapter"]["version_id"]
    for end in [4, 5]:
        with closing(connect(s.db_path)) as conn, tx(conn):
            reading_organizer.record_engagement(
                conn, space_id=sp, book_id=book["id"], version_id=ver_id,
                round_number=1, actor_kind="persona", actor_id="p_soren", engagement_kind="deep_read",
                target_kind="chapter", target_id="0", chapter_index=0,
                detail={"paragraphs": 1, "spans": [[1, 0, 1, end]]},
            )
            space = reading_permissions.assert_space_access(conn, sp, owner)
            reading_auto_organize.enqueue_partner_completed_chapters_tx(conn, space, chapter_indices=[0])
        state = reading_auto_organize.get_auto_organize_state(s, sp, owner)
        assert state["counts"]["queued"] == (1 if end == 5 else 0)
