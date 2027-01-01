"""列车读书室第三期测试（下）：隔日续读、预算裁剪、主模型人格手记、工具集成、重读与岁月批注。"""

from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from app.clock import utcnow_iso
from app.config import Settings, effective_reading_dir
from app.db import connect, init_db
from app.errors import Forbidden, InvalidRequest
from app.services import (
    daily_builtin_tools,
    reading_bookmarks,
    reading_highlights,
    reading_import,
    reading_journal,
    reading_organizer,
    reading_reader,
    reading_resume,
    reading_spaces,
    reading_summaries,
    reading_threads,
    reading_tools,
)
from app.services import reading_permissions
from app.services.reading_permissions import owner_reader, persona_reader


def _make_settings(tmp_path: Path) -> Settings:
    db_file = tmp_path / "p3_resume.db"
    init_db(db_file)
    now = utcnow_iso()
    with closing(connect(db_file)) as conn:
        conn.execute(
            "INSERT INTO daily_personas (id, label, ai_persona, created_at, updated_at) "
            "VALUES ('p_soren', '鸯青', '细腻的共读伙伴', ?, ?)",
            (now, now),
        )
        conn.commit()
    s = Settings(
        root=tmp_path,
        db_path=db_file,
        projects_dir=tmp_path / "projects",
        artifacts_dir=tmp_path / "artifacts",
        daily_media_dir=tmp_path / "daily_media",
        owner_id="owner",
        owner_display_name="Owner",
        owner_timezone="Asia/Shanghai",
        api_host="127.0.0.1",
        api_port=0,
        worker_id="w-p3r",
        frontend_dist=tmp_path / "dist",
        debug=False,
        api_token="t",
        max_upload_bytes=25 * 1024 * 1024,
        daily_media_max_request_bytes=40 * 1024 * 1024,
        daily_media_image_estimated_tokens=1024,
        reading_data_dir=tmp_path / "reading",
    )
    s.ensure_dirs()
    effective_reading_dir(s).mkdir(parents=True, exist_ok=True)
    return s


def _import_chapters(s: Settings, count: int) -> tuple[dict[str, Any], str]:
    raw = "\n".join(f"第{i+1}章 章题{i+1}\n第{i+1}章正文段落，包含一段可引用的旅程文字。" for i in range(count))
    imp = reading_import.import_book(s, filename="journey.txt", raw=raw.encode("utf-8"))
    sp = reading_spaces.invite_persona_space(s, imp["book"]["id"], "p_soren", boundary_mode="accompany")["id"]
    ch_last = reading_reader.get_chapter(s, sp, count - 1, owner_reader("owner"))
    p_end = ch_last["paragraphs"][-1]
    for _ci in range(count):
        reading_permissions.record_chapter_opened(s, sp, _ci, owner_reader("owner"))
    reading_reader.update_progress(
        s, sp, owner_reader("owner"),
        chapter_index=count - 1, para_index=p_end["para_index"], char_offset=len(p_end["text"]),
        read_spans=[[0, 0, p_end["para_index"], len(p_end["text"])]],
        mark_read=True, expected_revision=0,
    )
    return imp, sp


def test_resume_ordering_trimming_fallback_and_engagement_kinds(tmp_path: Path):
    s = _make_settings(tmp_path)
    _, sp = _import_chapters(s, 7)

    # 未整理前：自动回退可见原文片段，不借用主模型
    fb = reading_resume.build_resume_context(s, sp, persona_reader("p_soren"))
    assert fb["used_fallback"] is True
    assert len(fb["fallback_excerpts"]) > 0
    assert fb["engagement_counts"]["skimmed"] == 1
    assert fb["engagement_counts"]["organized"] == 0

    # 人格精读一章 -> deep_read 独立计数
    reading_reader.get_chapter(s, sp, 0, persona_reader("p_soren"))
    # 生成 7 章摘要 + 阶段摘要 -> organized 独立计数
    reading_organizer.acknowledge_organizer_disclosure(s, sp, owner_reader("owner"))
    def mock_org(_p: dict[str, Any], _m: list[dict[str, Any]]) -> dict[str, Any]:
        return {"model": "mock-org", "content": json.dumps({"summary": "这是一段用于测试预算裁剪的较长章节摘要。" * 8}, ensure_ascii=False)}
    for ch in range(7):
        reading_summaries.generate_chapter_summary(s, sp, ch, owner_reader("owner"), model_fn=mock_org)
    reading_summaries.generate_stage_summary(s, sp, 0, 1, owner_reader("owner"), model_fn=mock_org)

    # 创建等待书签与待回复问题（裁剪时必须始终保留）
    ch_last = reading_reader.get_chapter(s, sp, 6, owner_reader("owner"))
    p_end = ch_last["paragraphs"][-1]
    bm = reading_bookmarks.create_bookmark(s, sp, owner_reader("owner"), para_index=p_end["para_index"], char_offset=len(p_end["text"]), kind="wait", message="等我一起读这里")
    hl = reading_highlights.create_highlight(
        s, sp, owner_reader("owner"),
        {"start_para_index": 1, "start_char_offset": 0, "end_para_index": 1, "end_char_offset": 6, "visibility": "space"},
    )
    reading_threads.add_reply(s, hl["id"], owner_reader("owner"), body="这句怎么理解？", interaction_mode="leave_for_partner")

    res = reading_resume.build_resume_context(s, sp, persona_reader("p_soren"), max_chars=900)
    assert res["used_fallback"] is False
    assert len(res["recent_chapter_summaries"]) <= 8
    assert res["engagement_counts"]["organized"] == 8
    assert res["engagement_counts"]["deep_read"] == 1
    assert res["engagement_counts"]["skimmed"] == 2
    assert res["budget_trimmed"] is True
    assert any(b["id"] == bm["id"] for b in res["bookmarks"])
    assert len(res["pending_questions"]) == 1


def test_persona_main_model_journal_privacy_and_reading_tools(tmp_path: Path):
    s = _make_settings(tmp_path)
    _, sp = _import_chapters(s, 2)

    # 用户私人手记对人格不可见
    reading_journal.create_journal(s, sp, owner_reader("owner"), {"title": "私密", "body": "USER_PRIV_JOURNAL_SECRET", "visibility": "private"})
    reading_journal.create_journal(s, sp, owner_reader("owner"), {"title": "共享", "body": "一起读的感想", "visibility": "space"})

    seen_roles: list[str] = []
    def mock_main(prof: dict[str, Any], _msgs: list[dict[str, Any]]) -> dict[str, Any]:
        seen_roles.append(str(prof.get("_role") or ""))
        return {"model": "mock-main-chat", "content": "车窗外灯火一盏盏掠过，我也想停下来多看两眼。"}

    pj = reading_journal.generate_persona_journal(s, sp, owner_reader("owner"), title="初读随笔", model_fn=mock_main)
    assert seen_roles == ["assistant_primary"]
    assert pj["model_role"] == "assistant_primary"
    assert pj["model_role"] != "reading_processing"
    assert pj["is_generated"] is True

    # 检查阅读工具集合：22 项，无开门/越权工具
    _, group_tools = daily_builtin_tools.GROUPS["reading"]
    assert len(group_tools) == 22 and "reading_create_highlight" in group_tools and "reading_search_books" in group_tools
    assert {"reading_bookshop", "reading_bring_book", "reading_leave_wish", "reading_recommend_book"} <= group_tools
    assert group_tools == reading_tools.TOOL_NAMES
    assert "reading_write_journal" in group_tools
    assert "reading_list_journals" in group_tools
    assert not any("open_door" in t or "unlock" in t for t in group_tools)

    # 通过工具写入与查询手记，并验证隐私隔离
    wj = reading_tools.execute_tool(s, "p_soren", "reading_write_journal", {"space_id": sp, "title": "工具手记", "body": "记下这一幕", "visibility": "space"})
    assert wj["journal"]["author_kind"] == "persona"
    lj = reading_tools.execute_tool(s, "p_soren", "reading_list_journals", {"space_id": sp})
    assert "USER_PRIV_JOURNAL_SECRET" not in json.dumps(lj, ensure_ascii=False)
    assert len(lj["journals"]) == 3

    ctx = reading_tools.execute_tool(s, "p_soren", "reading_get_context", {"space_id": sp})
    assert "resume" in ctx
    assert "USER_PRIV_JOURNAL_SECRET" not in json.dumps(ctx, ensure_ascii=False)


def test_reread_round_preserves_history_and_aged_annotations_default_hidden(tmp_path: Path):
    s = _make_settings(tmp_path)
    _, sp = _import_chapters(s, 2)
    ch0 = reading_reader.get_chapter(s, sp, 0, owner_reader("owner"))
    p1 = ch0["paragraphs"][1]

    # Round 1 划线与事后评论
    hl1 = reading_highlights.create_highlight(
        s, sp, owner_reader("owner"),
        {"start_para_index": p1["para_index"], "start_char_offset": 0, "end_para_index": p1["para_index"], "end_char_offset": 6, "visibility": "space", "note_text": "HINDSIGHT_NOTE_SPOILER"},
    )
    reading_threads.add_reply(s, hl1["id"], owner_reader("owner"), body="HINDSIGHT_REPLY_SPOILER", interaction_mode="note")
    reading_journal.create_journal(s, sp, owner_reader("owner"), {"title": "第一轮手记", "body": "第一轮读后感"})

    # 必须 confirm=True 才能开启重读
    with pytest.raises(InvalidRequest):
        reading_journal.start_reread_round(s, sp, owner_reader("owner"), confirm=False)

    rr = reading_journal.start_reread_round(s, sp, owner_reader("owner"), confirm=True)
    assert rr["previous_round"] == 1
    assert rr["current_round"] == 2

    # 当前游标已归零，轮次历史保留第 1 轮快照
    prog = reading_reader.get_progress(s, sp, owner_reader("owner"))["self"]
    assert prog["chapter_index"] == 0 and prog["para_index"] == 0 and prog["progress_ratio"] == 0.0
    rounds = reading_journal.list_rounds(s, sp, owner_reader("owner"))
    assert [r["round_number"] for r in rounds] == [2, 1]
    assert rounds[1]["status"] == "completed"
    assert len(rounds[1]["snapshot"]["progress"]) >= 1

    # 岁月批注默认收起往轮事后评论
    hidden = reading_journal.get_aged_annotations(s, sp, owner_reader("owner"), reveal_prior_spoilers=False)
    assert len(hidden) == 1
    assert hidden[0]["spoiler_hidden"] is True
    assert hidden[0]["round_number"] == 1
    raw_hidden = json.dumps(hidden, ensure_ascii=False)
    assert "HINDSIGHT_NOTE_SPOILER" not in raw_hidden
    assert "HINDSIGHT_REPLY_SPOILER" not in raw_hidden

    # 展开后可见往轮评论与时间戳/轮次
    shown = reading_journal.get_aged_annotations(s, sp, owner_reader("owner"), reveal_prior_spoilers=True)
    assert shown[0]["spoiler_hidden"] is False
    raw_shown = json.dumps(shown, ensure_ascii=False)
    assert "HINDSIGHT_NOTE_SPOILER" in raw_shown
    assert "HINDSIGHT_REPLY_SPOILER" in raw_shown
    assert shown[0]["annotations"][0]["round_number"] == 1
    assert shown[0]["annotations"][0]["created_at"]


def test_memory_view_matches_persona_without_recording_reads(tmp_path: Path):
    from app.services import reading_door, reading_memory_view

    s = _make_settings(tmp_path)
    _, sp = _import_chapters(s, 7)
    owner = owner_reader("owner")
    reader = persona_reader("p_soren")
    view = reading_memory_view.inspect_memory
    assert view(s, sp)["preview"]["fallback"]
    reading_organizer.acknowledge_organizer_disclosure(s, sp, owner)

    def mock_org(_profile, _messages):
        return {"model": "mock-org", "content": json.dumps({"summary": "夜色中的站台。" * 80}, ensure_ascii=False)}

    for ch in range(7):
        reading_summaries.generate_chapter_summary(s, sp, ch, owner, model_fn=mock_org)
    reading_journal.create_journal(s, sp, owner, {"body": "我的私记", "visibility": "private"})
    reading_journal.create_journal(s, sp, reader, {"body": "对方私记", "visibility": "private"})
    reading_journal.create_journal(s, sp, owner, {"body": "共享感想", "visibility": "space"})

    def counts():
        with closing(connect(s.db_path)) as conn:
            return [conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0] for name in (
                "reading_activity_sessions", "reading_processing_records", "reading_progress", "reading_opened_chapters",
            )]

    before = counts()
    data = view(s, sp)
    assert counts() == before
    assert "对方私记" not in json.dumps(data, ensure_ascii=False)
    assert data["preview"]["configured_budget"] == 16000
    assert data["preview"]["trimmed"] is False
    assert data["preview"]["overall_status"] == "完整保留"
    chapters = data["groups"]["recent_chapter_summaries"]
    assert len(chapters) == 7 and sum(r["candidate"] for r in chapters) == 7
    assert all(not j["excerpt"] for j in data["groups"]["latest_journals"] if j["private"])
    actual = reading_tools.execute_tool(s, "p_soren", "reading_get_context", {"space_id": sp})["resume"]
    assert {r["id"]: r["excerpt"] for r in chapters if r["excerpt"]} == {
        r["id"]: r["summary_text"] for r in actual["recent_chapter_summaries"]
    }
    reading_door.set_manual_lock(s, reason="休息")
    closed = view(s, sp)
    assert closed["preview"] is None and closed["reason"]
    assert len(closed["groups"]["recent_chapter_summaries"]) == 7


def test_memory_view_hides_unopened_text_even_with_ahead_access(tmp_path: Path):
    from app.services import reading_memory_view

    s = _make_settings(tmp_path)
    imp = reading_import.import_book(s, filename="ahead.txt", raw="第一章 起点\n\n还未打开的情节".encode())
    book = imp["book"]["id"]
    sp = reading_spaces.invite_persona_space(s, book, "p_soren", boundary_mode="independent", allow_ahead=True)["id"]
    actual = reading_resume.build_resume_context(s, sp, persona_reader("p_soren"), log_skimmed=False)
    assert "还未打开的情节" in str(actual["fallback_excerpts"])
    view = reading_memory_view.inspect_memory(s, sp)
    assert view["preview"]["ahead"] and "还未打开的情节" not in str(view)
    reading_permissions.record_chapter_opened(s, sp, 0, owner_reader("owner"))
    assert "还未打开的情节" in str(reading_memory_view.inspect_memory(s, sp)["preview"]["fallback"])
    reading_spaces.update_space(s, sp, {"status": "revoked"})
    assert reading_memory_view.inspect_memory(s, sp)["preview"] is None
