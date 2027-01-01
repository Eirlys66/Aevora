"""二期收尾防剧透与在途守卫专项审计测试（R2-01..R2-05 全覆盖）。

覆盖六项强制回归：
1. 用户仅读长段前 4 个字符，后续唯一剧透标识在所有人格阅读工具及服务入口的完整返回 JSON 中零出现；
2. 同一段存在多个不连续已读区间，未读间隙不可通过划线、摘抄、讨论串、待读问题或上下文获得；
3. 未读章节标题（含 EPUB href / char_count / paragraph_count）在目录和直接请求章节时均脱敏隐藏；
4. independent + allow_ahead=1 下，等待书签仍硬截断所有人格阅读入口；
5. 关门、撤权、收紧阅读边界（切换模式 / 放置等待书签 / 缩小已读区间）后，在途模型结果不得写回或通知；
6. 第三期摘要统一过滤入口 filter_summary_inputs 严格裁剪未读正文与跨边界材料。
"""
from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from app.clock import utcnow_iso
from app.config import Settings, effective_reading_dir
from app.db import connect, init_db
from app.errors import Conflict, Forbidden
from app.services import (
    reading_bookmarks,
    reading_door,
    reading_highlights,
    reading_import,
    reading_library,
    reading_reader,
    reading_spaces,
    reading_threads,
    reading_tools,
)
from app.services.reading_filter import ReadableMaterialFilter
from app.services import reading_permissions
from app.services.reading_permissions import owner_reader, persona_reader


def _make_settings(tmp_path: Path) -> Settings:
    db_file = tmp_path / "audit.db"
    init_db(db_file)
    now = utcnow_iso()
    with closing(connect(db_file)) as conn:
        conn.execute(
            "INSERT INTO daily_personas (id, label, ai_persona, created_at, updated_at) "
            "VALUES ('p_soren', '鸯青', '温柔细腻的共读伙伴', ?, ?)",
            (now, now),
        )
        conn.commit()
    s = Settings(
        root=tmp_path, db_path=db_file, projects_dir=tmp_path / "p", artifacts_dir=tmp_path / "a",
        daily_media_dir=tmp_path / "m", owner_id="owner", owner_display_name="所有者",
        owner_timezone="Asia/Shanghai", api_host="127.0.0.1", api_port=0, worker_id="w",
        frontend_dist=tmp_path / "d", debug=False, api_token="t",
        max_upload_bytes=25 * 1024 * 1024, daily_media_max_request_bytes=40 * 1024 * 1024,
        daily_media_image_estimated_tokens=1024, reading_data_dir=tmp_path / "reading",
    )
    s.ensure_dirs()
    effective_reading_dir(s).mkdir(parents=True, exist_ok=True)
    return s


def _capture_call(fn, *args, **kwargs) -> dict[str, Any]:
    try:
        return {"ok": True, "result": fn(*args, **kwargs)}
    except Exception as exc:
        return {"ok": False, "error_type": type(exc).__name__, "error": str(exc), "detail": getattr(exc, "detail", None)}


def collect_full_persona_tool_audit(settings: Settings, space_id: str, persona_id: str, *, ok_hl_id: str, bad_hl_id: str, target_para: int) -> dict[str, Any]:
    """调用全部 8 个人格阅读工具及核心服务入口并返回完整序列化审计字典。"""
    p_reader = persona_reader(persona_id)
    calls: dict[str, Any] = {
        "tool_reading_list_books": _capture_call(reading_tools.execute_tool, settings, persona_id, "reading_list_books", {}),
        "tool_reading_get_context": _capture_call(reading_tools.execute_tool, settings, persona_id, "reading_get_context", {"space_id": space_id}),
        "tool_reading_read_range_ch0": _capture_call(reading_tools.execute_tool, settings, persona_id, "reading_read_range", {"space_id": space_id, "chapter_index": 0}),
        "tool_reading_read_range_ch1": _capture_call(reading_tools.execute_tool, settings, persona_id, "reading_read_range", {"space_id": space_id, "chapter_index": 1}),
        "tool_reading_search_safe": _capture_call(reading_tools.execute_tool, settings, persona_id, "reading_search", {"space_id": space_id, "query": "前四"}),
        "tool_reading_search_secret": _capture_call(reading_tools.execute_tool, settings, persona_id, "reading_search", {"space_id": space_id, "query": "UNREAD_PLOT_TOKEN"}),
        "tool_reading_search_ch1_title": _capture_call(reading_tools.execute_tool, settings, persona_id, "reading_search", {"space_id": space_id, "query": "SECRET_CHAPTER"}),
        "tool_reading_list_notes": _capture_call(reading_tools.execute_tool, settings, persona_id, "reading_list_notes", {"space_id": space_id}),
        "tool_reading_write_note_bad": _capture_call(reading_tools.execute_tool, settings, persona_id, "reading_write_note", {"space_id": space_id, "highlight_id": bad_hl_id, "body": "试图越界回复"}),
        "tool_reading_write_note_ok": _capture_call(reading_tools.execute_tool, settings, persona_id, "reading_write_note", {"space_id": space_id, "highlight_id": ok_hl_id, "body": "这四个字很有画面感。"}),
        "tool_reading_update_progress_bad": _capture_call(reading_tools.execute_tool, settings, persona_id, "reading_update_progress", {"space_id": space_id, "chapter_index": 0, "para_index": target_para, "char_offset": 20, "read_spans": [[target_para, 0, target_para, 20]]}),
        "tool_reading_update_progress_ok": _capture_call(reading_tools.execute_tool, settings, persona_id, "reading_update_progress", {"space_id": space_id, "chapter_index": 0, "para_index": target_para, "char_offset": 4}),
        "tool_reading_leave_bookmark_bad": _capture_call(reading_tools.execute_tool, settings, persona_id, "reading_leave_bookmark", {"space_id": space_id, "para_index": target_para, "char_offset": 12, "kind": "note", "message": "越界书签"}),
        "tool_reading_leave_bookmark_ok": _capture_call(reading_tools.execute_tool, settings, persona_id, "reading_leave_bookmark", {"space_id": space_id, "para_index": target_para, "char_offset": 2, "kind": "note", "message": "安全书签"}),
        "svc_get_toc": _capture_call(reading_reader.get_toc, settings, space_id, p_reader),
        "svc_get_chapter_1": _capture_call(reading_reader.get_chapter, settings, space_id, 1, p_reader),
        "svc_get_progress": _capture_call(reading_reader.get_progress, settings, space_id, p_reader),
        "svc_preview_partner_position": _capture_call(reading_reader.preview_partner_position, settings, space_id, p_reader),
        "svc_list_excerpts": _capture_call(reading_highlights.list_excerpts, settings, p_reader, space_id=space_id),
        "svc_list_bookmarks": _capture_call(reading_bookmarks.list_bookmarks, settings, space_id, p_reader),
        "svc_list_thread_bad": _capture_call(reading_threads.list_thread, settings, bad_hl_id, p_reader),
        "svc_list_thread_ok": _capture_call(reading_threads.list_thread, settings, ok_hl_id, p_reader),
    }
    return calls


def test_first_four_chars_zero_leak_across_all_persona_tools_and_endpoints(tmp_path: Path):
    s = _make_settings(tmp_path)
    sentinel = "UNREAD_PLOT_TOKEN_987654"
    secret_ch_title = "SECRET_CHAPTER_TITLE_XYZ"
    para_text = f"前四字符{sentinel}后续还有很多未读剧情秘密，包含人物隐藏身份与最终结局。"
    book_txt = f"第一章 夜行列车\n{para_text}\n第二章 {secret_ch_title}\n第二章内部同样包含{sentinel}。"
    imp = reading_import.import_book(s, filename="four_chars.txt", raw=book_txt.encode("utf-8"))
    book_id = imp["book"]["id"]
    sp = reading_spaces.invite_persona_space(s, book_id, "p_soren", boundary_mode="accompany")["id"]

    ch0 = reading_reader.get_chapter(s, sp, 0, owner_reader("owner"))
    p1 = ch0["paragraphs"][1]
    assert p1["text"].startswith("前四字符" + sentinel)

    # 用户只读了长段前 4 个字符；但随后把当前位置跳到了含剧透的后面（模拟搜索/跳转后恢复上下文）
    reading_permissions.record_chapter_opened(s, sp, 0, owner_reader("owner"))
    reading_reader.update_progress(
        s, sp, owner_reader("owner"),
        chapter_index=0, para_index=p1["para_index"], char_offset=4,
        read_spans=[[p1["para_index"], 0, p1["para_index"], 4]],
        mark_read=True, expected_revision=0,
    )
    reading_reader.update_progress(
        s, sp, owner_reader("owner"),
        chapter_index=0, para_index=p1["para_index"], char_offset=10,
        mark_read=False, expected_revision=1,
    )

    # 创建两条划线：ok_hl 刚好覆盖 [0, 4)（但 DB suffix_context 含剧透标识！），bad_hl 越界覆盖 [0, 28)
    ok_hl = reading_highlights.create_highlight(
        s, sp, owner_reader("owner"),
        {"start_para_index": p1["para_index"], "start_char_offset": 0, "end_para_index": p1["para_index"], "end_char_offset": 4, "is_excerpt": True},
    )
    assert sentinel in ok_hl["suffix_context"]  # 确认底层 DB 确有敏感 suffix_context，测试剥离有效性
    bad_hl = reading_highlights.create_highlight(
        s, sp, owner_reader("owner"),
        {"start_para_index": p1["para_index"], "start_char_offset": 0, "end_para_index": p1["para_index"], "end_char_offset": 28, "is_excerpt": True},
    )
    reading_threads.add_reply(
        s, bad_hl["id"], owner_reader("owner"),
        body="这里写着什么？", interaction_mode="leave_for_partner", visibility="space",
    )
    # 在第 4 字符后放置等待书签（DB quote_preview 原生从 offset=4 向后截，直接以 sentinel 开头！）
    bm = reading_bookmarks.create_bookmark(
        s, sp, owner_reader("owner"),
        para_index=p1["para_index"], char_offset=4, kind="wait", message="等我一起看后面",
    )
    assert sentinel in bm["quote_preview"]

    # ask_partner_now 对越界划线直接 Forbidden 且绝不调用模型
    model_called = {"n": 0}
    def _never_call(_profile, _msgs):
        model_called["n"] += 1
        return {"content": "should not happen"}

    with pytest.raises(Forbidden):
        reading_threads.ask_partner_now(
            s, bad_hl["id"], owner_reader("owner"),
            question="后面怎么了？", model_fn=_never_call,
        )
    assert model_called["n"] == 0

    audit = collect_full_persona_tool_audit(
        s, sp, "p_soren", ok_hl_id=ok_hl["id"], bad_hl_id=bad_hl["id"], target_para=p1["para_index"],
    )
    serialized = json.dumps(audit, ensure_ascii=False)
    assert sentinel not in serialized, f"Found unread sentinel in persona audit output: {serialized}"
    assert secret_ch_title not in serialized, f"Found unread chapter title in persona audit output: {serialized}"

    # 精确校验拒绝状态与安全返回
    assert audit["tool_reading_write_note_bad"]["ok"] is False
    assert audit["tool_reading_write_note_bad"]["error_type"] == "Forbidden"
    assert audit["tool_reading_write_note_ok"]["ok"] is True
    assert audit["tool_reading_update_progress_bad"]["ok"] is False
    assert audit["tool_reading_update_progress_bad"]["error_type"] == "Forbidden"
    assert audit["tool_reading_update_progress_ok"]["ok"] is True
    assert audit["tool_reading_leave_bookmark_bad"]["ok"] is False
    assert audit["tool_reading_leave_bookmark_bad"]["error_type"] == "Forbidden"
    assert audit["tool_reading_leave_bookmark_ok"]["ok"] is True
    assert audit["svc_list_thread_bad"]["ok"] is False
    assert audit["svc_list_thread_bad"]["error_type"] == "Forbidden"
    assert audit["svc_list_excerpts"]["result"] == [audit["svc_list_excerpts"]["result"][0]]
    assert audit["svc_list_excerpts"]["result"][0]["id"] == ok_hl["id"]
    assert audit["svc_list_excerpts"]["result"][0]["suffix_context"] == ""
    assert audit["svc_get_progress"]["result"]["partner"]["quote_preview"] == ""
    assert audit["svc_get_progress"]["result"]["partner"]["prefix_context"] == ""
    assert audit["svc_get_progress"]["result"]["partner"]["suffix_context"] == ""
    assert "pending_questions" not in audit["tool_reading_get_context"]["result"]
    assert "active_wait_bookmarks" not in audit["tool_reading_get_context"]["result"]
    assert audit["tool_reading_get_context"]["result"]["resume"]["pending_questions"] == []
    assert audit["tool_reading_get_context"]["result"]["resume"]["bookmarks"][0].get("quote_preview", "") == ""
    assert audit["tool_reading_search_secret"]["result"]["results"] == []


def test_disjoint_intra_paragraph_spans_never_leak_unread_gap(tmp_path: Path):
    s = _make_settings(tmp_path)
    part_a = "前半段已读内容。"
    gap_secret = "GAP_SECRET_TOKEN_555"
    part_b = "后半段已读内容。"
    para_text = part_a + gap_secret + part_b
    imp = reading_import.import_book(s, filename="gap.txt", raw=f"第一章 间隙\n{para_text}".encode("utf-8"))
    sp = reading_spaces.invite_persona_space(s, imp["book"]["id"], "p_soren", boundary_mode="accompany")["id"]

    p1 = reading_reader.get_chapter(s, sp, 0, owner_reader("owner"))["paragraphs"][1]
    p_idx = p1["para_index"]
    a_end = len(part_a)
    b_start = a_end + len(gap_secret)
    b_end = b_start + len(part_b)

    reading_permissions.record_chapter_opened(s, sp, 0, owner_reader("owner"))
    reading_reader.update_progress(
        s, sp, owner_reader("owner"),
        chapter_index=0, para_index=p_idx, char_offset=b_end,
        read_spans=[[p_idx, 0, p_idx, a_end], [p_idx, b_start, p_idx, b_end]],
        mark_read=True, expected_revision=0,
    )

    gap_hl = reading_highlights.create_highlight(
        s, sp, owner_reader("owner"),
        {"start_para_index": p_idx, "start_char_offset": 2, "end_para_index": p_idx, "end_char_offset": b_start + 4, "is_excerpt": True},
    )
    reading_threads.add_reply(s, gap_hl["id"], owner_reader("owner"), body="这整段什么意思？", interaction_mode="leave_for_partner", visibility="space")

    p_reader = persona_reader("p_soren")
    # 第四期按章开放：不再拦截章内空洞，整章开放且跨句划线可直接互动
    ch0 = reading_tools.execute_tool(s, "p_soren", "reading_read_range", {"space_id": sp, "chapter_index": 0})
    assert gap_secret in json.dumps(ch0, ensure_ascii=False)
    hit_b = reading_tools.execute_tool(s, "p_soren", "reading_search", {"space_id": sp, "query": "后半段"})["results"]
    assert len(hit_b) == 1 and hit_b[0]["char_offset"] == b_start

    # 等待书签放在 gap 前时，仍严格拦截 gap 与跨书签划线
    gap_start = para_text.index(gap_secret)
    reading_bookmarks.create_bookmark(s, sp, owner_reader("owner"), para_index=p_idx, char_offset=gap_start, kind="wait")
    ch0_cap = reading_tools.execute_tool(s, "p_soren", "reading_read_range", {"space_id": sp, "chapter_index": 0})
    assert gap_secret not in json.dumps(ch0_cap, ensure_ascii=False)
    assert reading_tools.execute_tool(s, "p_soren", "reading_search", {"space_id": sp, "query": gap_secret})["results"] == []
    assert reading_tools.execute_tool(s, "p_soren", "reading_list_notes", {"space_id": sp})["highlights"] == []
    with pytest.raises(Forbidden):
        reading_threads.ask_partner_now(s, gap_hl["id"], owner_reader("owner"), question="尝试问问他", model_fn=lambda *_: {"content": "x"})


def test_unread_chapter_title_hidden_in_toc_and_direct_chapter_request(tmp_path: Path):
    s = _make_settings(tmp_path)
    secret_title = "真凶竟是列车长_SPOILER_TITLE"
    imp = reading_import.import_book(
        s, filename="chapters.txt",
        raw=f"第一章 平静站台\n站台雾气很轻。\n第二章 {secret_title}\n真相揭露。".encode("utf-8"),
    )
    sp = reading_spaces.invite_persona_space(s, imp["book"]["id"], "p_soren", boundary_mode="accompany")["id"]
    ch0 = reading_reader.get_chapter(s, sp, 0, owner_reader("owner"))
    p0 = ch0["paragraphs"][0]
    reading_reader.update_progress(
        s, sp, owner_reader("owner"),
        chapter_index=0, para_index=p0["para_index"], char_offset=len(p0["text"]),
        read_spans=[[p0["para_index"], 0, p0["para_index"], len(p0["text"])]],
        mark_read=True, expected_revision=0,
    )
    # 给第 1 章人工挂一个剧透 href 确认也被清零
    with closing(connect(s.db_path)) as conn:
        conn.execute("UPDATE reading_chapters SET href = 'ch1_killer_reveal.xhtml' WHERE chapter_index = 1")
        conn.commit()

    p_reader = persona_reader("p_soren")
    toc = reading_reader.get_toc(s, sp, p_reader)
    ch1_direct = reading_reader.get_chapter(s, sp, 1, p_reader)
    ch1_tool = reading_tools.execute_tool(s, "p_soren", "reading_read_range", {"space_id": sp, "chapter_index": 1})

    for payload in (toc, ch1_direct, ch1_tool):
        raw = json.dumps(payload, ensure_ascii=False)
        assert secret_title not in raw
        assert "ch1_killer_reveal.xhtml" not in raw
    assert toc["chapters"][1]["locked"] is True
    assert toc["chapters"][1]["char_count"] == 0
    assert ch1_direct["chapter"]["locked"] is True
    assert ch1_direct["chapter"]["char_count"] == 0
    assert ch1_direct["chapter"]["paragraph_count"] == 0
    assert ch1_direct["paragraphs"] == []
    assert ch1_direct["highlights"] == []


def test_independent_allow_ahead_wait_bookmark_caps_all_persona_entries(tmp_path: Path):
    s = _make_settings(tmp_path)
    secret_after = "AFTER_WAIT_BM_SECRET_777"
    secret_ch_title = "AFTER_WAIT_CH_TITLE_888"
    txt = f"第一章 旅途起点\n安全开场白。{secret_after}后面还有更多。\n第二章 {secret_ch_title}\n第二章正文{secret_after}。"
    imp = reading_import.import_book(s, filename="ahead.txt", raw=txt.encode("utf-8"))
    sp = reading_spaces.invite_persona_space(s, imp["book"]["id"], "p_soren", boundary_mode="independent", allow_ahead=True)["id"]
    p1 = reading_reader.get_chapter(s, sp, 0, owner_reader("owner"))["paragraphs"][1]
    cut = len("安全开场白。")

    bm = reading_bookmarks.create_bookmark(
        s, sp, owner_reader("owner"), para_index=p1["para_index"], char_offset=cut, kind="wait", message="停在这里等我",
    )
    assert secret_after in bm["quote_preview"]

    hl_after = reading_highlights.create_highlight(
        s, sp, owner_reader("owner"),
        {"start_para_index": p1["para_index"], "start_char_offset": cut, "end_para_index": p1["para_index"], "end_char_offset": cut + len(secret_after), "is_excerpt": True},
    )
    reading_threads.add_reply(s, hl_after["id"], owner_reader("owner"), body="剧透提问", interaction_mode="leave_for_partner", visibility="space")

    p_reader = persona_reader("p_soren")
    entries = {
        "toc": reading_reader.get_toc(s, sp, p_reader),
        "ch0": reading_reader.get_chapter(s, sp, 0, p_reader),
        "ch1": reading_reader.get_chapter(s, sp, 1, p_reader),
        "range0": reading_tools.execute_tool(s, "p_soren", "reading_read_range", {"space_id": sp, "chapter_index": 0}),
        "range1": reading_tools.execute_tool(s, "p_soren", "reading_read_range", {"space_id": sp, "chapter_index": 1}),
        "search": reading_tools.execute_tool(s, "p_soren", "reading_search", {"space_id": sp, "query": secret_after}),
        "notes": reading_tools.execute_tool(s, "p_soren", "reading_list_notes", {"space_id": sp}),
        "excerpts": reading_highlights.list_excerpts(s, p_reader, space_id=sp),
        "context": reading_tools.execute_tool(s, "p_soren", "reading_get_context", {"space_id": sp}),
        "progress": reading_reader.get_progress(s, sp, p_reader),
        "preview": reading_reader.preview_partner_position(s, sp, p_reader),
        "bookmarks": reading_bookmarks.list_bookmarks(s, sp, p_reader),
    }
    raw = json.dumps(entries, ensure_ascii=False)
    assert secret_after not in raw
    assert secret_ch_title not in raw
    assert entries["notes"]["highlights"] == []
    assert entries["excerpts"] == []
    assert entries["context"]["resume"]["pending_questions"] == []
    assert entries["search"]["results"] == []

    with pytest.raises(Forbidden):
        reading_threads.list_thread(s, hl_after["id"], p_reader)
    with pytest.raises(Forbidden):
        reading_tools.execute_tool(s, "p_soren", "reading_write_note", {"space_id": sp, "highlight_id": hl_after["id"], "body": "no"})
    with pytest.raises(Forbidden):
        reading_tools.execute_tool(s, "p_soren", "reading_update_progress", {"space_id": sp, "chapter_index": 0, "para_index": p1["para_index"], "char_offset": cut + 5})
    with pytest.raises(Forbidden):
        reading_tools.execute_tool(s, "p_soren", "reading_leave_bookmark", {"space_id": sp, "para_index": p1["para_index"], "char_offset": cut + 5, "kind": "note"})
    with pytest.raises(Forbidden):
        reading_threads.ask_partner_now(s, hl_after["id"], owner_reader("owner"), question="剧透?", model_fn=lambda _p, _m: {"content": "no"})


@pytest.mark.parametrize("mutation", ["door_lock", "revoke_space", "switch_to_accompany", "add_wait_bm", "shrink_read_spans"])
def test_inflight_model_blocked_on_door_lock_revoke_and_boundary_tightening(tmp_path: Path, mutation: str):
    s = _make_settings(tmp_path)
    imp = reading_import.import_book(s, filename="race.txt", raw="第一章 竞态\n窗外灯光缓缓流过站台。".encode("utf-8"))
    sp = reading_spaces.invite_persona_space(s, imp["book"]["id"], "p_soren", boundary_mode="independent", allow_ahead=True)["id"]
    p1 = reading_reader.get_chapter(s, sp, 0, owner_reader("owner"))["paragraphs"][1]
    reading_reader.update_progress(
        s, sp, owner_reader("owner"),
        chapter_index=0, para_index=p1["para_index"], char_offset=len(p1["text"]),
        read_spans=[[p1["para_index"], 0, p1["para_index"], len(p1["text"])]],
        mark_read=True, expected_revision=0,
    )
    hl = reading_highlights.create_highlight(
        s, sp, owner_reader("owner"),
        {"start_para_index": p1["para_index"], "start_char_offset": 0, "end_para_index": p1["para_index"], "end_char_offset": 6},
    )

    with closing(connect(s.db_path)) as conn:
        before_ann = conn.execute("SELECT COUNT(*) FROM reading_annotations WHERE space_id = ?", (sp,)).fetchone()[0]
        before_notif = conn.execute("SELECT COUNT(*) FROM reading_notifications WHERE space_id = ?", (sp,)).fetchone()[0]

    def _mutating_model(_profile, _messages):
        if mutation == "door_lock":
            reading_door.set_manual_lock(s, reason="测试关门")
        elif mutation == "revoke_space":
            reading_spaces.update_space(s, sp, {"status": "revoked", "persona_access_allowed": False})
        elif mutation == "switch_to_accompany":
            reading_spaces.update_space(s, sp, {"boundary_mode": "accompany", "allow_ahead": False})
        elif mutation == "add_wait_bm":
            reading_bookmarks.create_bookmark(s, sp, owner_reader("owner"), para_index=p1["para_index"], char_offset=3, kind="wait")
        elif mutation == "shrink_read_spans":
            # 模拟未递增 perm_version 直接移除已开放记录与已读范围（验证 still_covers 兜底）
            with closing(connect(s.db_path)) as conn:
                conn.execute("DELETE FROM reading_opened_chapters WHERE space_id = ?", (sp,))
                conn.execute(
                    "UPDATE reading_progress SET read_spans_json = '[]', read_ranges_json = '[]' WHERE space_id = ? AND reader_kind = 'user'",
                    (sp,),
                )
                conn.commit()
        return {"content": "不应落库的在途模型回复"}

    with pytest.raises((Conflict, Forbidden)):
        reading_threads.ask_partner_now(s, hl["id"], owner_reader("owner"), question="你觉得如何？", model_fn=_mutating_model)

    with closing(connect(s.db_path)) as conn:
        after_ann = conn.execute("SELECT COUNT(*) FROM reading_annotations WHERE space_id = ?", (sp,)).fetchone()[0]
        after_notif = conn.execute("SELECT COUNT(*) FROM reading_notifications WHERE space_id = ?", (sp,)).fetchone()[0]
    assert after_ann == before_ann
    assert after_notif == before_notif


def test_reading_filter_summary_hook_filters_for_phase3(tmp_path: Path):
    s = _make_settings(tmp_path)
    secret = "SUMMARY_UNREAD_SECRET_999"
    imp = reading_import.import_book(
        s, filename="sum.txt",
        raw=f"第一章 开端\n已读开头。{secret}未读尾部。\n第二章 {secret}未读章标题\n未读章正文。".encode("utf-8"),
    )
    sp = reading_spaces.invite_persona_space(s, imp["book"]["id"], "p_soren", boundary_mode="accompany")["id"]
    ch0 = reading_reader.get_chapter(s, sp, 0, owner_reader("owner"))
    p1 = ch0["paragraphs"][1]
    cut = len("已读开头。")
    reading_permissions.record_chapter_opened(s, sp, 0, owner_reader("owner"))
    reading_reader.update_progress(
        s, sp, owner_reader("owner"),
        chapter_index=0, para_index=p1["para_index"], char_offset=cut,
        read_spans=[[p1["para_index"], 0, p1["para_index"], cut]],
        mark_read=True, expected_revision=0,
    )
    ok_hl = reading_highlights.create_highlight(
        s, sp, owner_reader("owner"),
        {"start_para_index": p1["para_index"], "start_char_offset": 0, "end_para_index": p1["para_index"], "end_char_offset": cut},
    )
    bad_hl = reading_highlights.create_highlight(
        s, sp, owner_reader("owner"),
        {"start_para_index": p1["para_index"], "start_char_offset": 0, "end_para_index": p1["para_index"], "end_char_offset": cut + len(secret)},
    )
    bid = imp["book"]["id"]
    ok_ann = {"id": "a1", "space_id": sp, "book_id": bid, "round_number": 1, "highlight_id": ok_hl["id"], "visibility": "space", "author_kind": "user", "author_id": "owner", "body": "开头真稳", "deleted_at": None}
    bad_ann = {"id": "a2", "space_id": sp, "book_id": bid, "round_number": 1, "highlight_id": bad_hl["id"], "visibility": "space", "author_kind": "user", "author_id": "owner", "body": f"提到{secret}", "deleted_at": None}
    priv_ann = {"id": "a3", "space_id": sp, "book_id": bid, "round_number": 1, "highlight_id": ok_hl["id"], "visibility": "private", "author_kind": "user", "author_id": "owner", "body": f"私密{secret}", "deleted_at": None}

    toc_owner = reading_reader.get_toc(s, sp, owner_reader("owner"))["chapters"]
    with closing(connect(s.db_path)) as conn:
        flt = ReadableMaterialFilter.for_persona(conn, sp, "p_soren")
    summary_in = flt.filter_summary_inputs(
        chapters=toc_owner,
        paragraphs=ch0["paragraphs"],
        highlights=[ok_hl, bad_hl],
        annotations=[ok_ann, bad_ann, priv_ann],
    )
    # 第四期按章开放：已开放第 0 章全文可用，未开放第 1 章仍脱敏锁定，私人批注仍被拦截
    assert [h["id"] for h in summary_in["highlights"]] == [ok_hl["id"], bad_hl["id"]]
    assert [a["id"] for a in summary_in["annotations"]] == ["a1", "a2"]
    assert summary_in["chapters"][1]["locked"] is True
    assert secret not in summary_in["chapters"][1]["title"]

def _ensure_second_persona(settings: Settings, persona_id: str = "p_other", label: str = "星见") -> None:
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO daily_personas (id, label, ai_persona, created_at, updated_at) "
            "VALUES (?, ?, '另一位共读伙伴', ?, ?)",
            (persona_id, label, now, now),
        )
        conn.commit()


def test_r2_06_summary_inputs_privacy_isolation(tmp_path: Path):
    """R2-06 回归 1：同一已读范围内混入共享/用户私人/他人格私人/本人私人/已删除划线，摘要只保留合法材料。"""
    s = _make_settings(tmp_path)
    _ensure_second_persona(s, "p_other")
    imp = reading_import.import_book(s, filename="priv.txt", raw="第一章 隐私\n列车停靠在暮色站台，灯影安静。".encode("utf-8"))
    book_id = imp["book"]["id"]
    sp_a = reading_spaces.invite_persona_space(s, book_id, "p_soren", boundary_mode="accompany")["id"]
    sp_b = reading_spaces.invite_persona_space(s, book_id, "p_other", boundary_mode="accompany")["id"]
    p1 = reading_reader.get_chapter(s, sp_a, 0, owner_reader("owner"))["paragraphs"][1]
    full_len = len(p1["text"])
    for sid in (sp_a, sp_b):
        reading_permissions.record_chapter_opened(s, sid, 0, owner_reader("owner"))
        reading_reader.update_progress(
            s, sid, owner_reader("owner"),
            chapter_index=0, para_index=p1["para_index"], char_offset=full_len,
            read_spans=[[p1["para_index"], 0, p1["para_index"], full_len]],
            mark_read=True, expected_revision=0,
        )

    shared_hl = reading_highlights.create_highlight(
        s, sp_a, owner_reader("owner"),
        {"start_para_index": p1["para_index"], "start_char_offset": 0, "end_para_index": p1["para_index"], "end_char_offset": 6, "visibility": "space", "note_text": "SHARED_NOTE_OK"},
    )
    user_priv_hl = reading_highlights.create_highlight(
        s, sp_a, owner_reader("owner"),
        {"start_para_index": p1["para_index"], "start_char_offset": 0, "end_para_index": p1["para_index"], "end_char_offset": 6, "visibility": "private", "note_text": "USER_PRIVATE_SECRET_111"},
    )
    soren_priv_hl = reading_highlights.create_highlight(
        s, sp_a, persona_reader("p_soren"),
        {"start_para_index": p1["para_index"], "start_char_offset": 0, "end_para_index": p1["para_index"], "end_char_offset": 6, "visibility": "private", "note_text": "SOREN_SELF_PRIVATE_OK"},
    )
    other_priv_hl = dict(soren_priv_hl)
    other_priv_hl["id"] = "rhl_other_priv"
    other_priv_hl["author_id"] = "p_other"
    other_priv_hl["note_text"] = "OTHER_PERSONA_PRIVATE_222"

    deleted_hl = reading_highlights.create_highlight(
        s, sp_a, owner_reader("owner"),
        {"start_para_index": p1["para_index"], "start_char_offset": 0, "end_para_index": p1["para_index"], "end_char_offset": 6, "visibility": "space", "note_text": "DELETED_SECRET_333"},
    )
    reading_highlights.delete_highlight(s, deleted_hl["id"], owner_reader("owner"))
    deleted_hl["deleted_at"] = utcnow_iso()

    anns = [
        {"id": "ann_shared_ok", "space_id": sp_a, "book_id": book_id, "round_number": 1, "highlight_id": shared_hl["id"], "visibility": "space", "author_kind": "user", "author_id": "owner", "body": "SHARED_ANN_OK", "deleted_at": None},
        {"id": "ann_shared_user_priv", "space_id": sp_a, "book_id": book_id, "round_number": 1, "highlight_id": shared_hl["id"], "visibility": "private", "author_kind": "user", "author_id": "owner", "body": "USER_PRIV_ANN_SECRET_444", "deleted_at": None},
        {"id": "ann_on_user_priv_hl", "space_id": sp_a, "book_id": book_id, "round_number": 1, "highlight_id": user_priv_hl["id"], "visibility": "space", "author_kind": "user", "author_id": "owner", "body": "ATTACHED_TO_USER_PRIV_555", "deleted_at": None},
        {"id": "ann_on_other_priv_hl", "space_id": sp_a, "book_id": book_id, "round_number": 1, "highlight_id": other_priv_hl["id"], "visibility": "space", "author_kind": "persona", "author_id": "p_other", "body": "ATTACHED_TO_OTHER_PRIV_666", "deleted_at": None},
        {"id": "ann_on_deleted_hl", "space_id": sp_a, "book_id": book_id, "round_number": 1, "highlight_id": deleted_hl["id"], "visibility": "space", "author_kind": "user", "author_id": "owner", "body": "ATTACHED_TO_DELETED_777", "deleted_at": None},
    ]

    with closing(connect(s.db_path)) as conn:
        flt_a = ReadableMaterialFilter.for_persona(conn, sp_a, "p_soren")
        flt_b = ReadableMaterialFilter.for_persona(conn, sp_b, "p_other")

    out_a = flt_a.filter_summary_inputs(
        highlights=[shared_hl, user_priv_hl, soren_priv_hl, other_priv_hl, deleted_hl],
        annotations=anns,
    )
    raw_a = json.dumps(out_a, ensure_ascii=False)
    assert {h["id"] for h in out_a["highlights"]} == {shared_hl["id"], soren_priv_hl["id"]}
    assert [a["id"] for a in out_a["annotations"]] == ["ann_shared_ok"]
    for forbidden in (
        "USER_PRIVATE_SECRET_111",
        "OTHER_PERSONA_PRIVATE_222",
        "DELETED_SECRET_333",
        "USER_PRIV_ANN_SECRET_444",
        "ATTACHED_TO_USER_PRIV_555",
        "ATTACHED_TO_OTHER_PRIV_666",
        "ATTACHED_TO_DELETED_777",
    ):
        assert forbidden not in raw_a, f"Leaked {forbidden} into p_soren summary inputs"

    # p_other 独立空间不得看到 sp_a 的任何划线（包括 p_soren 私人划线）
    out_b = flt_b.filter_summary_inputs(highlights=[shared_hl, soren_priv_hl, user_priv_hl], annotations=anns)
    assert out_b["highlights"] == []
    assert out_b["annotations"] == []
    assert "SOREN_SELF_PRIVATE_OK" not in json.dumps(out_b, ensure_ascii=False)


def test_r2_06_summary_inputs_cross_space_version_round_isolation(tmp_path: Path):
    """R2-06 回归 2：跨共读空间、跨书籍版本、跨轮次及缺失作用域字段材料混入时，fail-closed 过滤。"""
    s = _make_settings(tmp_path)
    _ensure_second_persona(s, "p_other")
    imp = reading_import.import_book(s, filename="scope.txt", raw="第一章 边界\n一段用于校验作用域的文本。".encode("utf-8"))
    book_id = imp["book"]["id"]
    sp_a = reading_spaces.invite_persona_space(s, book_id, "p_soren", boundary_mode="accompany")["id"]
    sp_b = reading_spaces.invite_persona_space(s, book_id, "p_other", boundary_mode="accompany")["id"]

    # 将 sp_a 的 current_round 设为 2
    with closing(connect(s.db_path)) as conn:
        conn.execute("UPDATE reading_spaces SET current_round = 2 WHERE id = ?", (sp_a,))
        cur_ver = conn.execute("SELECT current_version_id FROM reading_books WHERE id = ?", (book_id,)).fetchone()[0]
        conn.commit()

    ch0 = reading_reader.get_chapter(s, sp_a, 0, owner_reader("owner"))
    p1 = ch0["paragraphs"][1]
    reading_permissions.record_chapter_opened(s, sp_a, 0, owner_reader("owner"))
    reading_reader.update_progress(
        s, sp_a, owner_reader("owner"),
        chapter_index=0, para_index=p1["para_index"], char_offset=len(p1["text"]),
        read_spans=[[p1["para_index"], 0, p1["para_index"], len(p1["text"])]],
        mark_read=True, expected_revision=0,
    )

    def _mk_hl(hid: str, **over):
        base = {
            "id": hid, "space_id": sp_a, "book_id": book_id, "version_id": cur_ver, "round_number": 2,
            "visibility": "space", "author_kind": "user", "author_id": "owner", "deleted_at": None,
            "start_para_index": p1["para_index"], "start_char_offset": 0,
            "end_para_index": p1["para_index"], "end_char_offset": 5, "note_text": hid,
        }
        base.update(over)
        return base

    hl_ok = _mk_hl("HL_OK")
    hl_other_space = _mk_hl("HL_OTHER_SPACE", space_id=sp_b)
    hl_old_ver = _mk_hl("HL_OLD_VER", version_id="ver_legacy_0")
    hl_old_round = _mk_hl("HL_OLD_ROUND", round_number=1)
    hl_future_round = _mk_hl("HL_FUTURE_ROUND", round_number=3)
    hl_other_book = _mk_hl("HL_OTHER_BOOK", book_id="bk_other")
    hl_missing_ver = _mk_hl("HL_MISSING_VER")
    hl_missing_ver.pop("version_id")
    hl_missing_round = _mk_hl("HL_MISSING_ROUND")
    hl_missing_round.pop("round_number")
    hl_missing_space = _mk_hl("HL_MISSING_SPACE")
    hl_missing_space.pop("space_id")

    ann_ok = {"id": "ANN_OK", "space_id": sp_a, "book_id": book_id, "round_number": 2, "highlight_id": "HL_OK", "visibility": "space", "author_kind": "user", "author_id": "owner", "body": "ok", "deleted_at": None}
    ann_other_space = {**ann_ok, "id": "ANN_OTHER_SPACE", "space_id": sp_b}
    ann_old_round = {**ann_ok, "id": "ANN_OLD_ROUND", "round_number": 1}
    ann_missing_round = {k: v for k, v in ann_ok.items() if k != "round_number"} | {"id": "ANN_MISSING_ROUND"}

    ch_ok = {**reading_reader.get_toc(s, sp_a, owner_reader("owner"))["chapters"][0], "version_id": cur_ver, "book_id": book_id}
    ch_foreign_ver = {**ch_ok, "title": "FOREIGN_VER_CH_TITLE", "version_id": "ver_legacy_0"}
    para_ok = {**p1, "version_id": cur_ver, "book_id": book_id}
    para_foreign_ver = {**p1, "text": "FOREIGN_VER_PARA_TEXT", "version_id": "ver_legacy_0"}
    para_foreign_book = {**p1, "text": "FOREIGN_BOOK_PARA_TEXT", "book_id": "bk_other"}

    with closing(connect(s.db_path)) as conn:
        flt = ReadableMaterialFilter.for_persona(conn, sp_a, "p_soren")

    res = flt.filter_summary_inputs(
        chapters=[ch_ok, ch_foreign_ver],
        paragraphs=[para_ok, para_foreign_ver, para_foreign_book],
        highlights=[hl_ok, hl_other_space, hl_old_ver, hl_old_round, hl_future_round, hl_other_book, hl_missing_ver, hl_missing_round, hl_missing_space],
        annotations=[ann_ok, ann_other_space, ann_old_round, ann_missing_round],
    )
    raw = json.dumps(res, ensure_ascii=False)
    assert [h["id"] for h in res["highlights"]] == ["HL_OK"]
    assert [a["id"] for a in res["annotations"]] == ["ANN_OK"]
    assert len(res["chapters"]) == 1 and res["chapters"][0]["title"] == ch_ok["title"]
    assert len(res["paragraphs"]) == 1
    for leaked in ("FOREIGN_VER_CH_TITLE", "FOREIGN_VER_PARA_TEXT", "FOREIGN_BOOK_PARA_TEXT", "HL_OTHER_SPACE", "HL_OLD_VER", "HL_OLD_ROUND", "HL_FUTURE_ROUND", "HL_OTHER_BOOK", "HL_MISSING_VER", "HL_MISSING_ROUND", "HL_MISSING_SPACE", "ANN_OTHER_SPACE", "ANN_OLD_ROUND", "ANN_MISSING_ROUND"):
        assert leaked not in raw, f"Scope leak detected: {leaked}"


def test_r2_07_v149_upgrade_legacy_paragraph_progress_never_leaks_long_para_tail(tmp_path: Path):
    """R2-07 回归 3：真实 v149→v150 升级后，只有段落级 read_ranges_json 时不得泄露长段未读尾部。"""
    import importlib.util
    repo_root = Path(__file__).resolve().parents[2]
    schema_v149 = (repo_root / "scripts/migrations/schema_v149.sql").read_text(encoding="utf-8")
    spec = importlib.util.spec_from_file_location("upgrade_v150", repo_root / "scripts/upgrade_v150.py")
    assert spec and spec.loader
    upg = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(upg)

    db_file = tmp_path / "legacy_v149.db"
    tail_secret = "LEGACY_TAIL_SECRET_888"
    ch1_secret = "LEGACY_CH1_SECRET_TITLE"
    long_para = f"前半段安全文本。{tail_secret}这里是尚未确认读过的超长段落尾部结局。"
    now = utcnow_iso()

    with closing(connect(db_file)) as conn:
        conn.executescript(schema_v149)
        conn.execute("INSERT OR REPLACE INTO meta (key, value, updated_at) VALUES ('schema_version', '149', ?)", (now,))
        conn.execute("INSERT INTO daily_personas (id, label, ai_persona, created_at, updated_at) VALUES ('p_soren', '鸯青', '共读伙伴', ?, ?)", (now, now))
        conn.execute(
            "INSERT INTO reading_books (id, title, format, source_sha256, current_version_id, import_status, visibility, created_at, updated_at) "
            "VALUES ('bk_leg', '旧版书', 'txt', 'sha_leg', 'ver_leg', 'ready', 'shared', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO reading_book_versions (id, book_id, version_number, source_sha256, chapter_count, paragraph_count, total_chars, created_at) "
            "VALUES ('ver_leg', 'bk_leg', 1, 'sha_leg', 2, 3, ?, ?)",
            (len(long_para) + 12, now),
        )
        conn.execute(
            "INSERT INTO reading_chapters (id, version_id, book_id, chapter_index, title, paragraph_start, paragraph_count, char_count) "
            "VALUES ('ch_0', 'ver_leg', 'bk_leg', 0, '第一章 起程', 0, 2, ?), "
            "       ('ch_1', 'ver_leg', 'bk_leg', 1, ?, 2, 1, 8)",
            (len(long_para) + 6, f"第二章 {ch1_secret}"),
        )
        conn.execute(
            "INSERT INTO reading_paragraphs (id, version_id, book_id, chapter_id, chapter_index, para_index, chapter_para_index, block_type, text, char_count) "
            "VALUES ('p_0', 'ver_leg', 'bk_leg', 'ch_0', 0, 0, 0, 'h1', '第一章 起程', 6), "
            "       ('p_1', 'ver_leg', 'bk_leg', 'ch_0', 0, 1, 1, 'p', ?, ?), "
            "       ('p_2', 'ver_leg', 'bk_leg', 'ch_1', 1, 2, 0, 'p', ?, 10)",
            (long_para, len(long_para), f"尾章包含{tail_secret}"),
        )
        conn.execute(
            "INSERT INTO reading_spaces (id, book_id, space_kind, persona_id, status, persona_access_allowed, boundary_mode, allow_ahead, current_round, perm_version, created_at, updated_at) "
            "VALUES ('sp_leg', 'bk_leg', 'coread', 'p_soren', 'active', 1, 'accompany', 0, 1, 1, ?, ?)",
            (now, now),
        )
        # v149 仅有段落级 read_ranges_json=[[0, 1]]，用户实际游标只在前半段 char_offset=8
        conn.execute(
            "INSERT INTO reading_progress (id, space_id, book_id, version_id, reader_kind, reader_id, chapter_index, para_index, char_offset, quote_preview, prefix_context, suffix_context, read_ranges_json, anchor_status, revision, updated_at) "
            "VALUES ('pr_leg', 'sp_leg', 'bk_leg', 'ver_leg', 'user', 'owner', 0, 1, 8, ?, '', ?, '[[0, 1]]', 'exact', 1, ?)",
            (tail_secret, tail_secret, now),
        )
        conn.execute(
            "INSERT INTO reading_highlights (id, space_id, book_id, version_id, round_number, author_kind, author_id, style, color_key, is_excerpt, visibility, chapter_index, start_para_index, start_char_offset, end_para_index, end_char_offset, quote_text, quote_sha256, prefix_context, suffix_context, note_text, anchor_status, created_at, updated_at) "
            "VALUES ('hl_leg', 'sp_leg', 'bk_leg', 'ver_leg', 1, 'user', 'owner', 'highlight', 'brass', 1, 'space', 0, 1, 0, 1, 20, ?, 'h', '', '', '', 'exact', ?, ?)",
            (long_para[:20], now, now),
        )
        conn.commit()

    # 执行真实 v149 → v150 升级
    upg.upgrade(db_file)
    spec151 = importlib.util.spec_from_file_location("upgrade_v151", repo_root / "scripts/upgrade_v151.py")
    assert spec151 and spec151.loader
    upg151 = importlib.util.module_from_spec(spec151)
    spec151.loader.exec_module(upg151)
    assert upg151.upgrade(db_file) == "upgraded"
    spec152 = importlib.util.spec_from_file_location("upgrade_v152", repo_root / "scripts/upgrade_v152.py")
    assert spec152 and spec152.loader
    upg152 = importlib.util.module_from_spec(spec152)
    spec152.loader.exec_module(upg152)
    assert upg152.upgrade(db_file) == "upgraded"
    spec153 = importlib.util.spec_from_file_location("upgrade_v153", repo_root / "scripts/upgrade_v153.py")
    assert spec153 and spec153.loader
    upg153 = importlib.util.module_from_spec(spec153)
    spec153.loader.exec_module(upg153)
    assert upg153.upgrade(db_file) == "upgraded"
    spec154 = importlib.util.spec_from_file_location("upgrade_v154", repo_root / "scripts/upgrade_v154.py")
    assert spec154 and spec154.loader
    upg154 = importlib.util.module_from_spec(spec154)
    spec154.loader.exec_module(upg154)
    assert upg154.upgrade(db_file) == "upgraded"
    spec155 = importlib.util.spec_from_file_location("upgrade_v155", repo_root / "scripts/upgrade_v155.py")
    assert spec155 and spec155.loader
    upg155 = importlib.util.module_from_spec(spec155)
    spec155.loader.exec_module(upg155)
    assert upg155.upgrade(db_file) == "upgraded"
    spec156 = importlib.util.spec_from_file_location("upgrade_v156", repo_root / "scripts/upgrade_v156.py")
    assert spec156 and spec156.loader
    upg156 = importlib.util.module_from_spec(spec156)
    spec156.loader.exec_module(upg156)
    assert upg156.upgrade(db_file) == "upgraded"
    from migration_fixtures import load_upgrade
    assert load_upgrade(157).upgrade(db_file) == "upgraded"
    assert load_upgrade(158).upgrade(db_file) == "upgraded"

    with closing(connect(db_file)) as conn:
        flt_legacy = ReadableMaterialFilter.for_persona(conn, "sp_leg", "p_soren")
        # 第四期：可信旧版 read_ranges_json=[[0,1]] 恢复第 0 章，绝不扩到未读第 1 章
        assert flt_legacy.opened_chapters == frozenset({0})

    s = Settings(
        root=tmp_path, db_path=db_file, projects_dir=tmp_path / "p", artifacts_dir=tmp_path / "a",
        daily_media_dir=tmp_path / "m", owner_id="owner", owner_display_name="所有者",
        owner_timezone="Asia/Shanghai", api_host="127.0.0.1", api_port=0, worker_id="w",
        frontend_dist=tmp_path / "d", debug=False, api_token="t",
        max_upload_bytes=25 * 1024 * 1024, daily_media_max_request_bytes=40 * 1024 * 1024,
        daily_media_image_estimated_tokens=1024, reading_data_dir=tmp_path / "reading",
    )
    p_reader = persona_reader("p_soren")
    entries = {
        "toc": reading_reader.get_toc(s, "sp_leg", p_reader),
        "ch0": reading_reader.get_chapter(s, "sp_leg", 0, p_reader),
        "ch1": reading_reader.get_chapter(s, "sp_leg", 1, p_reader),
        "range0": reading_tools.execute_tool(s, "p_soren", "reading_read_range", {"space_id": "sp_leg", "chapter_index": 0}),
        "range1": reading_tools.execute_tool(s, "p_soren", "reading_read_range", {"space_id": "sp_leg", "chapter_index": 1}),
        "search": reading_tools.execute_tool(s, "p_soren", "reading_search", {"space_id": "sp_leg", "query": tail_secret}),
        "notes": reading_tools.execute_tool(s, "p_soren", "reading_list_notes", {"space_id": "sp_leg"}),
        "excerpts": reading_highlights.list_excerpts(s, p_reader, space_id="sp_leg"),
        "context": reading_tools.execute_tool(s, "p_soren", "reading_get_context", {"space_id": "sp_leg"}),
        "progress": reading_reader.get_progress(s, "sp_leg", p_reader),
        "preview": reading_reader.preview_partner_position(s, "sp_leg", p_reader),
        "summary": flt_legacy.filter_summary_inputs(
            paragraphs=[{"para_index": 1, "text": long_para, "version_id": "ver_leg", "book_id": "bk_leg"}],
            highlights=[{"id": "hl_leg", "space_id": "sp_leg", "book_id": "bk_leg", "version_id": "ver_leg", "round_number": 1, "visibility": "space", "author_kind": "user", "author_id": "owner", "deleted_at": None, "start_para_index": 1, "start_char_offset": 0, "end_para_index": 1, "end_char_offset": 20, "note_text": tail_secret}],
        ),
    }
    assert entries["ch1"]["chapter"]["locked"] is True
    assert ch1_secret not in json.dumps(entries["toc"], ensure_ascii=False)
    assert ch1_secret not in json.dumps(entries["ch1"], ensure_ascii=False)
    assert ch1_secret not in json.dumps(entries["range1"], ensure_ascii=False)

    # 补齐真实字符级 read_spans=[[1, 0, 1, 8]] 后，只开放前半段安全文本，尾部仍严防剧透
    reading_reader.update_progress(
        s, "sp_leg", owner_reader("owner"),
        chapter_index=0, para_index=1, char_offset=8,
        read_spans=[[1, 0, 1, 8]], mark_read=True, expected_revision=1,
    )
    ch0_after = reading_reader.get_chapter(s, "sp_leg", 0, p_reader)
    assert [p["text"] for p in ch0_after["paragraphs"]] == ["第一章 起程", long_para]
    ch1_after = reading_reader.get_chapter(s, "sp_leg", 1, p_reader)
    assert ch1_after["chapter"]["locked"] is True
    assert ch1_secret not in json.dumps(ch1_after, ensure_ascii=False)
    assert tail_secret not in json.dumps(ch1_after, ensure_ascii=False)


def test_r2_07_non_regression_char_spans_wait_bookmark_and_independent_ahead(tmp_path: Path):
    """R2-07 回归 4：正常字符级进度、等待书签上限与 independent+allow_ahead=1 行为不回归。"""
    s = _make_settings(tmp_path)
    imp = reading_import.import_book(
        s, filename="nr.txt", raw="第一章 起点\n已读片段。书签后秘密。".encode("utf-8"),
    )
    sp = reading_spaces.invite_persona_space(s, imp["book"]["id"], "p_soren", boundary_mode="accompany")["id"]
    p1 = reading_reader.get_chapter(s, sp, 0, owner_reader("owner"))["paragraphs"][1]
    cut = len("已读片段。")
    reading_permissions.record_chapter_opened(s, sp, 0, owner_reader("owner"))
    reading_reader.update_progress(
        s, sp, owner_reader("owner"),
        chapter_index=0, para_index=p1["para_index"], char_offset=cut,
        read_spans=[[p1["para_index"], 0, p1["para_index"], cut]],
        mark_read=True, expected_revision=0,
    )
    with closing(connect(s.db_path)) as conn:
        flt = ReadableMaterialFilter.for_persona(conn, sp, "p_soren")
    assert 0 in flt.opened_chapters

    reading_spaces.update_space(s, sp, {"boundary_mode": "independent", "allow_ahead": True})
    reading_bookmarks.create_bookmark(s, sp, owner_reader("owner"), para_index=p1["para_index"], char_offset=cut, kind="wait")
    ch0_ahead = reading_reader.get_chapter(s, sp, 0, persona_reader("p_soren"))
    assert "书签后秘密" not in json.dumps(ch0_ahead, ensure_ascii=False)
    assert any(p["text"] == "已读片段。" for p in ch0_ahead["paragraphs"])
