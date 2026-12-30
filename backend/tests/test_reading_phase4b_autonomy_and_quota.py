"""列车读书室第四期 B 验收与收尾：P4A-05、P4B-01..05、自然唤醒体验与消费额度一致性。"""

from __future__ import annotations

import json
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from app.clock import utcnow_iso
from app.config import Settings, effective_reading_dir
from app.db import connect, init_db
from app.errors import Forbidden
from app.services import (
    daily_autonomy_wake,
    daily_builtin_tools,
    daily_tool_dispatch,
    reading_autonomy_policy,
    reading_autonomy_wake,
    reading_auto_organize,
    reading_door,
    reading_highlights,
    reading_import,
    reading_journal,
    reading_organize_worker,
    reading_organizer,
    reading_permissions,
    reading_reader,
    reading_spaces,
    reading_threads,
    reading_tools,
)
from app.services.reading_permissions import owner_reader, persona_reader


def _make_settings(tmp_path: Path) -> Settings:
    db_file = tmp_path / "p4b.db"
    init_db(db_file)
    now = utcnow_iso()
    with closing(connect(db_file)) as conn:
        conn.execute(
            "INSERT INTO daily_personas (id, label, ai_persona, created_at, updated_at) "
            "VALUES ('p_soren', '鸯青', '温柔共读伙伴', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO daily_conversations (id, persona_id, title, created_at, updated_at) "
            "VALUES ('conv_1', 'p_soren', '日常会话', ?, ?)",
            (now, now),
        )
        conn.commit()
    (tmp_path / "model_profiles.json").write_text(json.dumps({
        "reading_processing": {
            "base_url": "http://127.0.0.1:9/v1", "model": "mock-org", "api_key": "sk-mock",
            "context_window": 128000, "max_input_tokens": 64000, "hard_input_tokens": 80000,
            "soft_trigger_tokens": 32000, "block_tokens": 60000,
        },
    }), encoding="utf-8")
    s = Settings(
        root=tmp_path, db_path=db_file, projects_dir=tmp_path / "p", artifacts_dir=tmp_path / "a",
        daily_media_dir=tmp_path / "m", owner_id="owner", owner_display_name="Owner",
        owner_timezone="Asia/Shanghai", api_host="127.0.0.1", api_port=0, worker_id="w-p4b",
        frontend_dist=tmp_path / "d", debug=False, api_token="t",
        max_upload_bytes=25 * 1024 * 1024, daily_media_max_request_bytes=40 * 1024 * 1024,
        daily_media_image_estimated_tokens=1024, reading_data_dir=tmp_path / "reading",
    )
    s.ensure_dirs()
    effective_reading_dir(s).mkdir(parents=True, exist_ok=True)
    return s


def _import_book(s: Settings, name: str, chapters: list[tuple[str, str]]) -> dict[str, Any]:
    raw = "\n".join(f"{h}\n{b}" for h, b in chapters).encode("utf-8")
    return reading_import.import_book(s, filename=f"{name}.txt", raw=raw)


def _auto_ctx(session_key: str = "turn:t_1", source: str = "natural") -> dict[str, Any]:
    return {"is_autonomous_wake": True, "source": source, "session_key": session_key}


def test_p4a_05_previously_shared_unanchored_journal_stays_visible_after_mode_switch(tmp_path: Path):
    s = _make_settings(tmp_path)
    book = _import_book(s, "p4a05", [("第一章 相遇", "车灯很暖。")])
    sp = reading_spaces.invite_persona_space(s, book["book"]["id"], "p_soren", boundary_mode="accompany")["id"]
    reading_permissions.record_chapter_opened(s, sp, 0, owner_reader("owner"))

    j_old = reading_tools.execute_tool(s, "p_soren", "reading_write_journal", {
        "space_id": sp, "title": "共读感想", "body": "一起读真好",
    })["journal"]
    assert j_old["visibility"] == "space"

    reading_spaces.update_space(s, sp, {"boundary_mode": "independent", "allow_ahead": True})
    user_list = reading_journal.list_journals(s, sp, owner_reader("owner"))
    assert any(j["body"] == "一起读真好" for j in user_list)

    j_new = reading_tools.execute_tool(s, "p_soren", "reading_write_journal", {
        "space_id": sp, "title": "超前随感", "body": "NEW_AHEAD_UNANCHORED_PRIVATE",
    })["journal"]
    assert j_new["visibility"] == "private"
    assert all("NEW_AHEAD_UNANCHORED_PRIVATE" not in j["body"] for j in reading_journal.list_journals(s, sp, owner_reader("owner")))


def test_p4b_01_cross_space_write_note_blocked(tmp_path: Path):
    """P4B-01: 传入甲空间 ID 与乙书划线 ID 时必须拦截，不落库、不记甲书消费；正常回复甲书可用。"""
    s = _make_settings(tmp_path)
    book_a = _import_book(s, "book_a", [("第一章 甲", "甲书正文内容。")])
    book_b = _import_book(s, "book_b", [("第一章 乙", "乙书正文内容。")])
    sp_a = reading_spaces.invite_persona_space(s, book_a["book"]["id"], "p_soren", free_reading_enabled=True)["id"]
    sp_b = reading_spaces.invite_persona_space(s, book_b["book"]["id"], "p_soren", free_reading_enabled=False)["id"]
    reading_spaces.update_space(s, sp_a, {"allow_auto_reply": True})
    reading_spaces.update_space(s, sp_b, {"allow_auto_reply": False})
    reading_permissions.record_chapter_opened(s, sp_a, 0, owner_reader("owner"))
    reading_permissions.record_chapter_opened(s, sp_b, 0, owner_reader("owner"))
    hl_a = reading_highlights.create_highlight(s, sp_a, owner_reader("owner"), {"start_para_index": 1, "start_char_offset": 0, "end_para_index": 1, "end_char_offset": 4})
    hl_b = reading_highlights.create_highlight(s, sp_b, owner_reader("owner"), {"start_para_index": 1, "start_char_offset": 0, "end_para_index": 1, "end_char_offset": 4})

    reading_autonomy_policy.update_policy(s, "p_soren", {"enabled": True, "quiet_hours_respect": False, "allow_auto_reply": True})
    with pytest.raises(Forbidden, match="不属于"):
        reading_tools.execute_tool(
            s, "p_soren", "reading_write_note",
            {"space_id": sp_a, "highlight_id": hl_b["id"], "body": "越权回复乙书"},
            autonomy_ctx=_auto_ctx("turn:p4b01"),
        )
    with closing(connect(s.db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM reading_annotations WHERE space_id = ?", (sp_b,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM reading_autonomy_usage WHERE session_key = 'turn:p4b01'").fetchone()[0] == 0

    # 正常回复甲书仍然可用
    ok = reading_tools.execute_tool(
        s, "p_soren", "reading_write_note",
        {"space_id": sp_a, "highlight_id": hl_a["id"], "body": "甲书正常回复"},
        autonomy_ctx=_auto_ctx("turn:p4b01_ok"),
    )
    assert ok["reply"]["space_id"] == sp_a and ok["reply"]["body"] == "甲书正常回复"


def test_p4b_02_long_chapter_continuation_exact_offsets_and_backflip(tmp_path: Path):
    """P4B-02: 单次 30 字、每日 60 字；章名 6 字 + 长正文 137 字，跨次自动续读不重复且返回真实末端偏移。"""
    s = _make_settings(tmp_path)
    heading = "第一章 长夜"  # 6 chars
    body = "".join(f"{chr(65 + (i % 26))}" for i in range(137))
    assert len(heading) == 6 and len(body) == 137
    book = _import_book(s, "longch", [(heading, body)])
    sp = reading_spaces.invite_persona_space(s, book["book"]["id"], "p_soren", free_reading_enabled=True)["id"]
    reading_permissions.record_chapter_opened(s, sp, 0, owner_reader("owner"))

    reading_autonomy_policy.update_policy(s, "p_soren", {
        "enabled": True, "quiet_hours_respect": False,
        "daily_session_limit": 4, "per_session_char_limit": 30, "daily_char_limit": 60,
    })

    # 第 1 次读取：章名 6 + 正文前 24 字，返回真实 slice_end_cp=24 与 next_cursor=(1, 24)
    r1 = reading_tools.execute_tool(s, "p_soren", "reading_read_range", {"space_id": sp, "chapter_index": 0}, autonomy_ctx=_auto_ctx("turn:c1"))
    assert r1["budget_truncated"] is True and r1["has_more_in_chapter"] is True
    assert r1["paragraphs"][0]["text"] == heading
    assert r1["paragraphs"][1]["text"] == body[:24]
    assert r1["paragraphs"][1]["slice_start_cp"] == 0 and r1["paragraphs"][1]["slice_end_cp"] == 24
    assert r1["paragraphs"][1]["char_count"] == 24 and r1["paragraphs"][1]["truncated"] is True
    assert r1["read_end"] == {"para_index": 1, "char_offset": 24}
    assert r1["next_cursor"] == {"para_index": 1, "char_offset": 24}

    # 保存真实位置 (0, 1, 24)
    reading_tools.execute_tool(
        s, "p_soren", "reading_update_progress",
        {"space_id": sp, "chapter_index": 0, "para_index": 1, "char_offset": 24},
        autonomy_ctx=_auto_ctx("turn:c1"),
    )

    # 第 2 次读取：自动从 (1, 24) 续读正文 [24:54]，零重叠
    r2 = reading_tools.execute_tool(s, "p_soren", "reading_read_range", {"space_id": sp, "chapter_index": 0}, autonomy_ctx=_auto_ctx("turn:c2"))
    assert r2["resumed_from_saved_progress"] is True
    assert r2["paragraphs"][0]["para_index"] == 1
    assert r2["paragraphs"][0]["text"] == body[24:54]
    assert r2["paragraphs"][0]["slice_start_cp"] == 24 and r2["paragraphs"][0]["slice_end_cp"] == 54
    assert r2["read_end"] == {"para_index": 1, "char_offset": 54}

    st = reading_autonomy_policy.get_quota_status(s, "p_soren")
    assert st["usage_today"]["chars_used"] == 60
    assert st["block_reason"] == "daily_char_limit_reached"

    # 放宽额度后验证主动回翻（from_saved_progress=False）仍可读回开头
    reading_autonomy_policy.update_policy(s, "p_soren", {"daily_char_limit": 200})
    r3 = reading_tools.execute_tool(s, "p_soren", "reading_read_range", {"space_id": sp, "chapter_index": 0, "from_saved_progress": False}, autonomy_ctx=_auto_ctx("turn:c3"))
    assert r3["paragraphs"][0]["text"] == heading


def test_p4b_03_body_quota_separation_mention_flag_and_wake_ux(tmp_path: Path):
    """P4B-03 + 体验优化：正文额度用尽后写 11 字手记仍可用且显示 60/60 而非 71/60；金额上限暂未启用；mention 开关与搁置降噪。"""
    s = _make_settings(tmp_path)
    book = _import_book(s, "p4b03", [("第一章 车站", "列车慢慢驶入夜色站台。" * 8)])
    book_shelved = _import_book(s, "shelved", [("第一章 搁置", "静置书目。")])
    sp = reading_spaces.invite_persona_space(s, book["book"]["id"], "p_soren", free_reading_enabled=True)["id"]
    sp_sh = reading_spaces.invite_persona_space(s, book_shelved["book"]["id"], "p_soren", free_reading_enabled=True)["id"]
    reading_permissions.record_chapter_opened(s, sp, 0, owner_reader("owner"))
    reading_permissions.record_chapter_opened(s, sp_sh, 0, owner_reader("owner"))
    reading_autonomy_wake.set_persona_willingness(s, sp_sh, "p_soren", "shelved_by_persona")

    reading_autonomy_policy.update_policy(s, "p_soren", {
        "enabled": True, "quiet_hours_respect": False,
        "daily_session_limit": 5, "per_session_char_limit": 60, "daily_char_limit": 60,
        "allow_daily_mention": False,
    })

    # 先耗尽 60 字正文额度
    r = reading_tools.execute_tool(s, "p_soren", "reading_read_range", {"space_id": sp, "chapter_index": 0}, autonomy_ctx=_auto_ctx("turn:b1"))
    assert sum(len(p["text"]) for p in r["paragraphs"]) == 60
    with pytest.raises(Forbidden, match="上限"):
        reading_tools.execute_tool(s, "p_soren", "reading_read_range", {"space_id": sp, "chapter_index": 0}, autonomy_ctx=_auto_ctx("turn:b1"))

    # 正文用尽后仍允许写 11 字手记，且正文额度保持 60/60 而非 71/60
    j = reading_tools.execute_tool(s, "p_soren", "reading_write_journal", {"space_id": sp, "body": "写下十一个字的真实感想"}, autonomy_ctx=_auto_ctx("turn:b1"))
    assert j["journal"]["id"]
    st = reading_autonomy_policy.get_quota_status(s, "p_soren")
    assert st["usage_today"]["chars_used"] == 60
    assert st["usage_today"]["cost_limit_active"] is False

    # 额度充足时自然唤醒不重复罗列具体数字；allow_daily_mention=False 明确告知不主动提及；已搁置书不重复点名书名
    reading_autonomy_policy.update_policy(s, "p_soren", {"daily_char_limit": 30000, "daily_session_limit": 5, "allow_daily_mention": False})
    w_no_mention = reading_autonomy_wake.build_reading_wake_context(s, "p_soren")
    assert "30000" not in w_no_mention and "$" not in w_no_mention
    assert "不要主动在日常对话里提起" in w_no_mention
    assert book_shelved["book"]["title"] not in w_no_mention and "1 本你已搁置的书" in w_no_mention

    # 切换为 allow_daily_mention=True 后提示自然分享；接近上限时给出轻提示
    reading_autonomy_policy.update_policy(s, "p_soren", {"allow_daily_mention": True, "daily_char_limit": 1000})
    w_mention = reading_autonomy_wake.build_reading_wake_context(s, "p_soren")
    assert "自然地在日常对话里提起" in w_mention
    assert "接近上限" in w_mention


def test_p4b_05_organize_loop_auto_consumes_only_when_enabled(tmp_path: Path):
    """P4B-05: ReadingOrganizeLoop 接入后台调度，默认关闭 0 调用；开启后自动消费并隔离于自主阅读。"""
    s = _make_settings(tmp_path)
    book = _import_book(s, "loopb", [("第一章 整理", "段落一内容。")])
    sp = reading_spaces.invite_persona_space(s, book["book"]["id"], "p_soren")["id"]
    reading_organizer.acknowledge_organizer_disclosure(s, sp, owner_reader("owner"))
    reading_auto_organize.set_auto_organize_enabled(s, sp, owner_reader("owner"), True)
    ch0 = reading_reader.get_chapter(s, sp, 0, owner_reader("owner"))
    p0_end = ch0["paragraphs"][-1]
    reading_permissions.record_chapter_opened(s, sp, 0, owner_reader("owner"))
    reading_reader.update_progress(
        s, sp, owner_reader("owner"),
        chapter_index=0, para_index=p0_end["para_index"], char_offset=len(p0_end["text"]),
        read_spans=[[ch0["paragraphs"][0]["para_index"], 0, p0_end["para_index"], len(p0_end["text"])]],
        mark_read=True, expected_revision=0,
    )

    calls = 0
    def mock_org(_p, _m):
        nonlocal calls
        calls += 1
        return {"model": "org", "content": json.dumps({"summary": "循环自动整理完成"}, ensure_ascii=False)}

    loop = reading_organize_worker.ReadingOrganizeLoop(s, interval=0.05, model_fn=mock_org)
    loop.start()
    try:
        time.sleep(0.18)
        assert calls == 0
        reading_organize_worker.set_worker_enabled(s, True)
        deadline = time.time() + 2.5
        while time.time() < deadline and calls == 0:
            time.sleep(0.05)
        time.sleep(0.1)
    finally:
        loop.stop()

    assert calls == 1
    with closing(connect(s.db_path)) as conn:
        st = conn.execute("SELECT status FROM reading_organize_jobs WHERE space_id = ?", (sp,)).fetchone()[0]
        assert st == "succeeded"
        assert conn.execute("SELECT COUNT(*) FROM reading_autonomy_usage").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM reading_progress WHERE reader_kind='persona'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM daily_thoughts").fetchone()[0] == 0


def test_natural_wake_integration_dispatch_and_tool_invariants(tmp_path: Path):
    s = _make_settings(tmp_path)
    assert all(k not in n for n in reading_tools.TOOL_NAMES for k in ("open_door", "unlock", "quota", "policy", "autonomy"))
    assert "reading_set_willingness" in daily_builtin_tools.GROUPS["reading"][1]

    book_free = _import_book(s, "free", [("第一章 车站", "站台灯光温暖。") ])
    sp_free = reading_spaces.invite_persona_space(s, book_free["book"]["id"], "p_soren", free_reading_enabled=True)["id"]
    reading_permissions.record_chapter_opened(s, sp_free, 0, owner_reader("owner"))

    assert reading_autonomy_wake.build_reading_wake_context(s, "p_soren") == ""
    with closing(connect(s.db_path)) as conn:
        now_s = utcnow_iso()
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute(
            "INSERT INTO daily_turns (id, conversation_id, seq, status, turn_kind, idempotency_key, request_digest, user_message_id, wake_meta_json, created_at, updated_at) "
            "VALUES ('turn_wake_real', 'conv_1', 1, 'pending', 'autonomous_wake', 'wk_real_1', 'digest_wk_1', 'src_wk_1', ?, ?, ?)",
            (json.dumps({"source": "natural"}), now_s, now_s),
        )
        conn.commit()
    state = daily_tool_dispatch.ToolContext(
        settings=s, persona_id="p_soren", turn_id="turn_wake_real", tool_sequence=1,
        read_grants=set(), emotion_read_budget={"used": 0}, self_awareness_read_budget={"used": 0},
        core_memory_read_budget={"used": 0}, memory_source_read_budget={"used": 0},
        topic_read_grants=set(), conversation_id="conv_1", worldbook_snapshot=None,
    )
    with pytest.raises(Forbidden, match="尚未开启自主阅读许可"):
        daily_tool_dispatch._handle_reading_tool(state, "reading_read_range", {"space_id": sp_free, "chapter_index": 0})
    reading_autonomy_policy.update_policy(s, "p_soren", {"enabled": True, "quiet_hours_respect": False})
    assert "【列车读书室（完全可选）】" in daily_autonomy_wake.build_wake_prompt_context(s, "p_soren", source="natural")
    reading_door.set_manual_lock(s, reason="今晚休息")
    assert "关门暂停" in reading_autonomy_wake.build_reading_wake_context(s, "p_soren")


def test_wake_selects_after_filtering_shelved_and_preserves_new_notes(tmp_path):
    from app.services import reading_threads

    s = _make_settings(tmp_path)
    reading_autonomy_policy.update_policy(s, "p_soren", {"enabled": True, "quiet_hours_respect": False})
    spaces = []
    for i in range(7):
        book = _import_book(s, f"候选{i}", [(f"第一章 站台{i}", f"第{i}本书的正文。")])
        sp = reading_spaces.invite_persona_space(s, book["book"]["id"], "p_soren", free_reading_enabled=True)["id"]
        spaces.append(sp)
        if i < 6:
            reading_autonomy_wake.set_persona_willingness(s, sp, "p_soren", "shelved_by_persona")
    reading_permissions.record_chapter_opened(s, spaces[5], 0, owner_reader())
    hl = reading_highlights.create_highlight(
        s, spaces[5], owner_reader(),
        {"start_para_index": 1, "start_char_offset": 0, "end_para_index": 1, "end_char_offset": 4},
    )
    reading_threads.add_reply(s, hl["id"], owner_reader(), body="读读这句", interaction_mode="leave_for_partner")
    with closing(connect(s.db_path)) as conn:
        for i, space in enumerate(spaces):
            conn.execute("UPDATE reading_spaces SET updated_at=? WHERE id=?", (f"2026-12-01T10:00:{10-i:02d}Z", space))
    result = reading_autonomy_wake.build_reading_wake_context(s, "p_soren")
    assert "5 本你已搁置" in result and "1 条待看留言" in result
    assert spaces[5] in result and spaces[6] in result
    assert not any(space in result for space in spaces[:5])
