"""普通聊天逐次取正文，复用自主阅读的章内码点游标。"""
import json
from contextlib import closing

import pytest

from app.db import connect
from app.errors import Forbidden
from app.services import (
    reading_autonomy_policy, reading_bookmarks, reading_door, reading_highlights,
    reading_permissions, reading_spaces, reading_tools,
)
from app.services.reading_permissions import owner_reader
from test_reading_phase4b_autonomy_and_quota import _auto_ctx, _import_book, _make_settings

TITLE = "第一章 长夜"
LIMIT = 6000


def setup_book(tmp_path, body):
    s = _make_settings(tmp_path)
    book = _import_book(s, "chat", [(TITLE, body), ("第二章 隐藏", "未开放的正文")])
    sp = reading_spaces.invite_persona_space(
        s, book["book"]["id"], "p_soren", free_reading_enabled=True,
    )["id"]
    reading_permissions.record_chapter_opened(s, sp, 0, owner_reader("owner"))
    return s, sp


def read(s, sp, chapter=0, ctx=None, **kwargs):
    return reading_tools.execute_tool(
        s, "p_soren", "reading_read_range",
        {"space_id": sp, "chapter_index": chapter, **kwargs}, autonomy_ctx=ctx,
    )


def content(page):
    for p in page["paragraphs"]:
        assert p["slice_end_cp"] - p["slice_start_cp"] == p["char_count"] == len(p["text"])
    return "".join(p["text"] for p in page["paragraphs"])


def check_stats(s, expected):
    with closing(connect(s.db_path)) as conn:
        rows = conn.execute("SELECT chars_processed,paragraphs_processed FROM reading_activity_sessions "
                            "WHERE actor_kind='persona' AND engagement_kind='deep_read'")
        assert sorted(map(tuple, rows)) == sorted(expected)
        details = conn.execute("SELECT detail_json FROM reading_processing_records "
                               "WHERE actor_kind='persona' AND engagement_kind='deep_read'")
        assert sorted(json.loads(r[0])["paragraphs"] for r in details) == sorted(p for _, p in expected)
        assert not conn.execute("SELECT 1 FROM reading_autonomy_usage").fetchone()
        assert not conn.execute("SELECT 1 FROM reading_completion_records").fetchone()
        assert not conn.execute("SELECT 1 FROM reading_progress WHERE reader_kind='persona' "
                                "AND (progress_ratio>0 OR read_spans_json!='[]')").fetchone()


@pytest.mark.parametrize("size", [23, 6000, 6001, 36007])
def test_chat_exact_continuation(tmp_path, size):
    body = ("雪🚂abc山河，" * size)[:size - len(TITLE)]
    s, sp = setup_book(tmp_path, body)
    cursor, stats = {}, []
    for offset in range(0, size, LIMIT):
        page = read(s, sp, **cursor)
        text = content(page)
        assert text == (TITLE + body)[offset:offset+LIMIT]
        more = offset + LIMIT < size
        assert page["has_more_in_chapter"] is page["budget_truncated"] is more
        assert page["next_cursor"] == (page["read_end"] if more else None)
        if more:
            assert page["read_end"] == {"para_index": 1, "char_offset": offset+LIMIT-len(TITLE)}
            cursor = dict(start_para_index=1, start_char_offset=page["next_cursor"]["char_offset"])
        stats.append((len(text), len(page["paragraphs"])))
        check_stats(s, stats)
    assert not read(s, sp, start_para_index=1, start_char_offset=len(body))["paragraphs"]
    check_stats(s, stats)


def test_exact_paragraph_end_saved_cursor_and_highlight(tmp_path):
    body = "山" * (LIMIT-len(TITLE))
    s, sp = setup_book(tmp_path, body + "\n下一段原文")
    mark = reading_highlights.create_highlight(s, sp, owner_reader("owner"), {
        "start_para_index": 2, "start_char_offset": 0, "end_para_index": 2, "end_char_offset": 5,
    })
    first = read(s, sp)
    assert "下一段原文" not in json.dumps(first, ensure_ascii=False)
    check_stats(s, [(LIMIT, 2)])
    assert first["next_cursor"] == {"para_index": 1, "char_offset": len(body)}
    reading_tools.execute_tool(s, "p_soren", "reading_update_progress", {
        "space_id": sp, "chapter_index": 0, **first["next_cursor"],
    })
    tail = read(s, sp)
    assert tail["resumed_from_saved_progress"] and content(tail) == "下一段原文"
    assert [h["id"] for h in tail["highlights"]] == [mark["id"]]
    assert not tail["has_more_in_chapter"]
    assert content(read(s, sp, from_saved_progress=False)) == TITLE + body
    check_stats(s, [(LIMIT, 2), (5, 1), (LIMIT, 2)])


@pytest.mark.parametrize("stop", [19, LIMIT, LIMIT+5])
def test_wait_boundary_and_permission_recheck(tmp_path, stop):
    visible = "水" * (stop-len(TITLE))
    s, sp = setup_book(tmp_path, visible + "终点秘密" * 2000)
    reading_bookmarks.create_bookmark(
        s, sp, owner_reader("owner"), para_index=1, char_offset=len(visible), kind="wait",
    )
    locked = read(s, sp, chapter=1)
    assert locked["chapter"]["locked"] and not locked["paragraphs"] and locked["next_cursor"] is None
    page = read(s, sp)
    assert content(page) == (TITLE+visible)[:LIMIT]
    assert page["has_more_in_chapter"] == (stop > LIMIT)
    if stop > LIMIT:
        page = read(s, sp, start_para_index=1, start_char_offset=page["next_cursor"]["char_offset"])
        assert content(page) == (TITLE+visible)[LIMIT:]
    assert page["next_cursor"] is None
    assert not read(s, sp, start_para_index=1, start_char_offset=len(visible))["paragraphs"]
    reading_door.set_manual_lock(s)
    with pytest.raises(Forbidden):
        read(s, sp, start_para_index=1, start_char_offset=1)
    check_stats(s, [(min(stop, LIMIT), 2)] + ([(5, 1)] if stop > LIMIT else []))


def test_autonomous_budget_independent(tmp_path):
    s, sp = setup_book(tmp_path, "夜" * 15000)
    reading_autonomy_policy.update_policy(s, "p_soren", {
        "enabled": True, "quiet_hours_respect": False,
        "per_session_char_limit": 12000, "daily_char_limit": 30000,
    })
    assert len(content(read(s, sp))) == LIMIT
    assert len(content(read(s, sp, ctx=_auto_ctx("turn:auto")))) == 12000
    with pytest.raises(Forbidden, match="上限"):
        read(s, sp, ctx=_auto_ctx("turn:auto"))
    assert len(content(read(s, sp))) == LIMIT
    assert reading_autonomy_policy.get_quota_status(s, "p_soren")["usage_today"]["chars_used"] == 12000
