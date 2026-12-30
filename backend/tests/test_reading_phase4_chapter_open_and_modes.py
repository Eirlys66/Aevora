"""列车读书室第四期开篇验收：按章开放权限简化与三种阅读模式（陪我读/各自读/自由阅读）。"""

from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from app.clock import utcnow_iso
from app.config import Settings, effective_reading_dir
from app.db import connect, init_db
from app.errors import Conflict, Forbidden, NotFound
from app.services import (
    reading_auto_organize,
    reading_bookmarks,
    reading_door,
    reading_facts,
    reading_highlights,
    reading_import,
    reading_journal,
    reading_library,
    reading_organizer,
    reading_permissions,
    reading_reader,
    reading_resume,
    reading_spaces,
    reading_summaries,
    reading_threads,
    reading_tools,
)
from app.services.reading_permissions import owner_reader, persona_reader


def _make_settings(tmp_path: Path) -> Settings:
    db_file = tmp_path / "p4_open.db"
    init_db(db_file)
    now = utcnow_iso()
    with closing(connect(db_file)) as conn:
        conn.execute(
            "INSERT INTO daily_personas (id, label, ai_persona, created_at, updated_at) "
            "VALUES ('p_soren', '鸯青', '温柔共读伙伴', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO daily_personas (id, label, ai_persona, created_at, updated_at) "
            "VALUES ('p_other', '星见', '另一位伙伴', ?, ?)",
            (now, now),
        )
        conn.commit()
    s = Settings(
        root=tmp_path, db_path=db_file, projects_dir=tmp_path / "p", artifacts_dir=tmp_path / "a",
        daily_media_dir=tmp_path / "m", owner_id="owner", owner_display_name="Owner",
        owner_timezone="Asia/Shanghai", api_host="127.0.0.1", api_port=0, worker_id="w-p4",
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


def test_first_screen_open_enables_ask_leave_and_full_chapter_without_progress_mutation(tmp_path: Path):
    s = _make_settings(tmp_path)
    book = _import_book(s, "ch0", [
        ("第一章 站台", "第一行开头。\n中间过渡句。\nCH0_TAIL_MARKER 末尾揭晓。"),
        ("第二章 秘境", "CH1_UNOPENED_SECRET 未打开章节。"),
    ])
    sp = reading_spaces.invite_persona_space(s, book["book"]["id"], "p_soren")["id"]
    (tmp_path / "model_profiles.json").write_text(json.dumps({
        "reading_processing": {
            "base_url": "http://127.0.0.1:9/v1", "model": "mock-org", "api_key": "sk-mock",
            "context_window": 128000, "max_input_tokens": 64000, "hard_input_tokens": 80000,
            "soft_trigger_tokens": 32000, "block_tokens": 60000,
        },
    }), encoding="utf-8")
    reading_organizer.acknowledge_organizer_disclosure(s, sp, owner_reader("owner"))
    reading_auto_organize.set_auto_organize_enabled(s, sp, owner_reader("owner"), True)

    # 1. 打开第 0 章，零滚动、零翻页、零 read_spans
    reading_permissions.record_chapter_opened(s, sp, 0, owner_reader("owner"))

    # 不伪造阅读进度、完读率、deep_read 或自动整理入队
    prog = reading_reader.get_progress(s, sp, owner_reader("owner"))["self"]
    assert prog is None or (prog["progress_ratio"] == 0.0 and prog["read_spans"] == [])
    assert reading_auto_organize.get_auto_organize_state(s, sp, owner_reader("owner"))["counts"]["queued"] == 0
    with closing(connect(s.db_path)) as conn:
        deep_cnt = conn.execute("SELECT COUNT(*) FROM reading_processing_records WHERE space_id=? AND engagement_kind='deep_read'", (sp,)).fetchone()[0]
    assert deep_cnt == 0

    # 2. 首屏立即划线「问问他」与「留给他看」均可正常使用
    ch0 = reading_reader.get_chapter(s, sp, 0, owner_reader("owner"))
    p1 = ch0["paragraphs"][1]
    hl = reading_highlights.create_highlight(
        s, sp, owner_reader("owner"),
        {"start_para_index": p1["para_index"], "start_char_offset": 0, "end_para_index": p1["para_index"], "end_char_offset": 4},
    )
    lv = reading_threads.add_reply(s, hl["id"], owner_reader("owner"), body="先留给你看", interaction_mode="leave_for_partner")
    assert lv["reply_state"] == "pending_partner"
    ask = reading_threads.ask_partner_now(
        s, hl["id"], owner_reader("owner"), question="开头什么意思？",
        model_fn=lambda *_: {"content": "我也觉得这开头很有意思。"},
    )
    assert ask["reply"]["body"]

    # 3. 人格可读第 0 章末尾，但第 1 章仍完全锁定
    p_ch0 = reading_reader.get_chapter(s, sp, 0, persona_reader("p_soren"))
    assert "CH0_TAIL_MARKER" in json.dumps(p_ch0, ensure_ascii=False)
    p_toc = reading_reader.get_toc(s, sp, persona_reader("p_soren"))
    assert p_toc["chapters"][1]["locked"] is True
    assert "秘境" not in p_toc["chapters"][1]["title"]
    assert reading_reader.search_space(s, sp, "CH1_UNOPENED_SECRET", persona_reader("p_soren")) == []


def test_jump_open_backflip_multidevice_union_and_non_open_actions(tmp_path: Path):
    s = _make_settings(tmp_path)
    book = _import_book(s, "five", [(f"第{i+1}章 秘{i+1}", f"SEC_CH_{i+1} 第{i+1}章正文。") for i in range(5)])
    sp = reading_spaces.invite_persona_space(s, book["book"]["id"], "p_soren")["id"]

    # 目录、搜索、刷新取章、失败取章、人格读取都不算打开
    reading_reader.get_toc(s, sp, owner_reader("owner"))
    reading_reader.search_space(s, sp, "SEC_CH_2", owner_reader("owner"))
    reading_reader.get_chapter(s, sp, 2, owner_reader("owner"))
    with pytest.raises(NotFound):
        reading_permissions.record_chapter_opened(s, sp, 99, owner_reader("owner"))
    with closing(connect(s.db_path)) as conn:
        assert reading_permissions.list_opened_chapters_conn(conn, sp, book["book"]["current_version_id"], 1) == []

    # 跳读打开第 1、5 章（index 0, 4）-> 第 2~4 章仍锁定；回翻第 1 章不撤销第 5 章
    reading_permissions.record_chapter_opened(s, sp, 0, owner_reader("owner"))
    reading_permissions.record_chapter_opened(s, sp, 4, owner_reader("owner"))
    reading_permissions.record_chapter_opened(s, sp, 0, owner_reader("owner"))
    with closing(connect(s.db_path)) as conn:
        assert reading_permissions.list_opened_chapters_conn(conn, sp, book["book"]["current_version_id"], 1) == [0, 4]
    toc_p = reading_reader.get_toc(s, sp, persona_reader("p_soren"))
    assert [c["locked"] for c in toc_p["chapters"]] == [False, True, True, True, False]
    for hidden in ("SEC_CH_2", "SEC_CH_3", "SEC_CH_4"):
        assert reading_reader.search_space(s, sp, hidden, persona_reader("p_soren")) == []


def test_independent_ahead_separates_personal_and_shared_and_free_reading_never_expands(tmp_path: Path):
    s = _make_settings(tmp_path)
    book = _import_book(s, "modes", [
        ("第一章 相遇", "CH0_SHARED_TEXT 站台初见。"),
        ("第二章 真相", "CH1_AHEAD_SECRET 总设计师的秘密。"),
    ])
    other_book = _import_book(s, "priv", [("第一章 私书", "OTHER_PRIV_SECRET")])
    with closing(connect(s.db_path)) as conn:
        other_solo_sp = conn.execute(
            "SELECT id FROM reading_spaces WHERE book_id=? AND space_kind='solo'",
            (other_book["book"]["id"],),
        ).fetchone()[0]
    sp = reading_spaces.invite_persona_space(s, book["book"]["id"], "p_soren", boundary_mode="independent", allow_ahead=False, free_reading_enabled=True)["id"]
    reading_permissions.record_chapter_opened(s, sp, 0, owner_reader("owner"))

    # 各自读未开启 allow_ahead + 自由阅读=True：不得扩大到第 2 章或未授权私书
    toc_no_ahead = reading_reader.get_toc(s, sp, persona_reader("p_soren"))
    assert toc_no_ahead["chapters"][1]["locked"] is True
    assert reading_reader.search_space(s, sp, "CH1_AHEAD_SECRET", persona_reader("p_soren")) == []
    with pytest.raises(Forbidden):
        reading_reader.get_chapter(s, other_solo_sp, 0, persona_reader("p_soren"))

    # 开启 allow_ahead=True：个人取材可见第 2 章并写私密手记；面向用户的提问、共享回复和共享手记仍只用已开放第 1 章
    reading_spaces.update_space(s, sp, {"boundary_mode": "independent", "allow_ahead": True, "free_reading_enabled": True})
    assert "CH1_AHEAD_SECRET" in json.dumps(reading_reader.get_chapter(s, sp, 1, persona_reader("p_soren")), ensure_ascii=False)

    priv_j = reading_journal.generate_persona_journal(
        s, sp, owner_reader("owner"), visibility="private",
        model_fn=lambda _p, msgs: {"model": "main", "content": "个人超前手记"},
    )
    assert priv_j["visibility"] == "private"

    shared_prompts: list[str] = []
    reading_journal.generate_persona_journal(
        s, sp, owner_reader("owner"), visibility="space",
        model_fn=lambda _p, msgs: (shared_prompts.append(json.dumps(msgs, ensure_ascii=False)), {"model": "main", "content": "共享手记"})[1],
    )
    assert "CH1_AHEAD_SECRET" not in shared_prompts[-1]
    assert "CH0_SHARED_TEXT" in shared_prompts[-1]

    ch0 = reading_reader.get_chapter(s, sp, 0, owner_reader("owner"))
    p1 = ch0["paragraphs"][1]
    hl0 = reading_highlights.create_highlight(
        s, sp, owner_reader("owner"),
        {"start_para_index": p1["para_index"], "start_char_offset": 0, "end_para_index": p1["para_index"], "end_char_offset": 5},
    )
    ask_prompts: list[str] = []
    reading_threads.ask_partner_now(
        s, hl0["id"], owner_reader("owner"), question="后面怎么样？",
        model_fn=lambda _p, msgs: (ask_prompts.append(json.dumps(msgs, ensure_ascii=False)), {"content": "先聊眼前的站台吧。"})[1],
    )
    assert "CH1_AHEAD_SECRET" not in ask_prompts[-1]

    # 对未开放章划线，人格不可写 space 公开回复
    ch1 = reading_reader.get_chapter(s, sp, 1, owner_reader("owner"))
    p_ch1 = ch1["paragraphs"][1]
    hl1 = reading_highlights.create_highlight(
        s, sp, owner_reader("owner"),
        {"start_para_index": p_ch1["para_index"], "start_char_offset": 0, "end_para_index": p_ch1["para_index"], "end_char_offset": 5},
    )
    with pytest.raises(Forbidden):
        reading_threads.add_reply(s, hl1["id"], persona_reader("p_soren"), body="剧透！", visibility="space")


def test_wait_bookmark_release_multichapter_summary_reread_and_legacy_furthest(tmp_path: Path):
    s = _make_settings(tmp_path)
    book = _import_book(s, "full", [
        ("第一章 初见", "SAFE_OPEN。WAIT_AFTER_SECRET 末尾内容。"),
        ("第二章 未开", "CH1_NEVER_LEAK"),
    ])
    sp = reading_spaces.invite_persona_space(s, book["book"]["id"], "p_soren")["id"]
    reading_permissions.record_chapter_opened(s, sp, 0, owner_reader("owner"))
    ch0 = reading_reader.get_chapter(s, sp, 0, owner_reader("owner"))
    p1 = ch0["paragraphs"][1]
    cut = p1["text"].index("WAIT_AFTER_SECRET")

    # 等待书签优先于整章开放；解除后恢复整章可见
    bm = reading_bookmarks.create_bookmark(s, sp, owner_reader("owner"), para_index=p1["para_index"], char_offset=cut, kind="wait")
    assert "WAIT_AFTER_SECRET" not in json.dumps(reading_reader.get_chapter(s, sp, 0, persona_reader("p_soren")), ensure_ascii=False)
    reading_bookmarks.release_bookmark(s, bm["id"], owner_reader("owner"))
    assert "WAIT_AFTER_SECRET" in json.dumps(reading_reader.get_chapter(s, sp, 0, persona_reader("p_soren")), ensure_ascii=False)

    # 私人划线隔离 + 跨章阶段摘要不泄露未开放章
    reading_highlights.create_highlight(
        s, sp, owner_reader("owner"),
        {"start_para_index": p1["para_index"], "start_char_offset": 0, "end_para_index": p1["para_index"], "end_char_offset": 5, "visibility": "private", "note_text": "PRIV_ONLY_4"},
    )
    assert "PRIV_ONLY_4" not in json.dumps(reading_tools.execute_tool(s, "p_soren", "reading_list_notes", {"space_id": sp}), ensure_ascii=False)

    reading_organizer.acknowledge_organizer_disclosure(s, sp, owner_reader("owner"))
    reading_summaries.generate_chapter_summary(s, sp, 0, owner_reader("owner"), model_fn=lambda *_: {"model": "org", "content": json.dumps({"summary": "单章安全摘要"}, ensure_ascii=False)})
    reading_summaries.generate_stage_summary(s, sp, 0, 1, owner_reader("owner"), model_fn=lambda *_: {"model": "org", "content": json.dumps({"summary": "含未开章阶段摘要CH1_NEVER_LEAK"}, ensure_ascii=False)})
    res = reading_resume.build_resume_context(s, sp, persona_reader("p_soren"))
    assert "CH1_NEVER_LEAK" not in json.dumps(res, ensure_ascii=False)
    assert "单章安全摘要" in json.dumps(res, ensure_ascii=False)

    # 重读开启 Round 2 -> 清空已开放章集合
    reading_journal.start_reread_round(s, sp, owner_reader("owner"), confirm=True)
    with closing(connect(s.db_path)) as conn:
        assert reading_permissions.list_opened_chapters_conn(conn, sp, book["book"]["current_version_id"], 2) == []

    # 旧进度 furthest_chapter_index 绝不扩大开放章
    with closing(connect(s.db_path)) as conn:
        conn.execute(
            "UPDATE reading_progress SET version_id=?, furthest_chapter_index=1, furthest_para_index=3, read_ranges_json='[]', read_spans_json='[]', anchor_status='exact' WHERE space_id=? AND reader_kind='user'",
            (book["book"]["current_version_id"], sp),
        )
        conn.commit()
        assert reading_permissions.list_opened_chapters_conn(conn, sp, book["book"]["current_version_id"], 2) == []


def test_p4a_01_ahead_bookmark_and_journal_shared_isolation(tmp_path: Path):
    """P4A-01: 各自读允许超前时，共享书签/手记只认用户已开放章，私人/无锚点手记不进共享提示词。"""
    s = _make_settings(tmp_path)
    book = _import_book(s, "p4a01", [
        ("第一章 站台", "CH0_SHARED_OPEN 安全内容。"),
        ("第二章 终局", "CH1_AHEAD_SECRET 终局秘密。"),
    ])
    sp = reading_spaces.invite_persona_space(
        s, book["book"]["id"], "p_soren",
        boundary_mode="independent", allow_ahead=True, free_reading_enabled=True,
    )["id"]
    reading_permissions.record_chapter_opened(s, sp, 0, owner_reader("owner"))

    # 1. 人格可读第 2 章（个人超前视角），但不能在第 2 章留共享 note 书签
    p_ch1 = reading_reader.get_chapter(s, sp, 1, persona_reader("p_soren"))
    assert "CH1_AHEAD_SECRET" in json.dumps(p_ch1, ensure_ascii=False)
    ch1_para = p_ch1["paragraphs"][1]["para_index"]
    with pytest.raises(Forbidden):
        reading_tools.execute_tool(s, "p_soren", "reading_leave_bookmark", {
            "space_id": sp, "para_index": ch1_para, "char_offset": 0,
            "kind": "note", "message": "CH1_BM_SPOILER",
        })
    assert reading_bookmarks.list_bookmarks(s, sp, owner_reader("owner")) == []

    # 2. 纵深防御：即使历史 DB 中残留人格在未开放第 2 章的书签，用户列表亦隐藏
    with closing(connect(s.db_path)) as conn:
        conn.execute(
            """
            INSERT INTO reading_bookmarks
                (id, space_id, book_id, version_id, round_number, kind, proposer_kind, proposer_id,
                 waiting_for_kind, chapter_index, para_index, char_offset, quote_preview, message, status, created_at, updated_at)
            VALUES ('bm_legacy_sp', ?, ?, ?, 1, 'note', 'persona', 'p_soren', 'user', 1, ?, 0, '', 'CH1_LEGACY_BM', 'active', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')
            """,
            (sp, book["book"]["id"], book["book"]["current_version_id"], ch1_para),
        )
        conn.commit()
    assert "CH1_LEGACY_BM" not in json.dumps(reading_bookmarks.list_bookmarks(s, sp, owner_reader("owner")), ensure_ascii=False)

    # 3. 人格仅提供第 2 章章号写手记：显式 space 拒绝；省略 visibility 默认 private 且用户不可见
    with pytest.raises(Forbidden):
        reading_tools.execute_tool(s, "p_soren", "reading_write_journal", {
            "space_id": sp, "title": "超前共享", "body": "CH1_JNL_EXPLICIT_SPOILER",
            "anchor_chapter_index": 1, "visibility": "space",
        })
    j_auto = reading_tools.execute_tool(s, "p_soren", "reading_write_journal", {
        "space_id": sp, "title": "超前手记", "body": "CH1_JNL_DEFAULT_PRIVATE",
        "anchor_chapter_index": 1,
    })["journal"]
    assert j_auto["visibility"] == "private"
    assert "CH1_JNL_DEFAULT_PRIVATE" not in json.dumps(reading_journal.list_journals(s, sp, owner_reader("owner")), ensure_ascii=False)
    assert "CH1_JNL_DEFAULT_PRIVATE" in json.dumps(reading_journal.list_journals(s, sp, persona_reader("p_soren")), ensure_ascii=False)

    # 4. 禁止将未开放第 2 章私密手记改写为 space
    with pytest.raises(Forbidden):
        reading_journal.update_journal(s, j_auto["id"], persona_reader("p_soren"), {"visibility": "space"})

    # 5. 无锚点私人手记绝不能进入生成 space 共享手记的模型提示词，也不可默认共享
    j_unanchored = reading_tools.execute_tool(s, "p_soren", "reading_write_journal", {
        "space_id": sp, "title": "无锚点私密", "body": "UNANCHORED_PRIV_SENTINEL_777",
        "visibility": "private",
    })["journal"]
    assert j_unanchored["visibility"] == "private"
    j_unanchored_def = reading_tools.execute_tool(s, "p_soren", "reading_write_journal", {
        "space_id": sp, "title": "无锚点默认", "body": "UNANCHORED_DEF_PRIV_888",
    })["journal"]
    assert j_unanchored_def["visibility"] == "private"

    captured: list[str] = []
    reading_journal.generate_persona_journal(
        s, sp, owner_reader("owner"), visibility="space",
        model_fn=lambda _p, msgs: (captured.append(json.dumps(msgs, ensure_ascii=False)), {"model": "main", "content": "安全共享手记"})[1],
    )
    assert "UNANCHORED_PRIV_SENTINEL_777" not in captured[-1]
    assert "UNANCHORED_DEF_PRIV_888" not in captured[-1]
    assert "CH1_JNL_DEFAULT_PRIVATE" not in captured[-1]
    assert "CH1_AHEAD_SECRET" not in captured[-1]
    assert "CH0_SHARED_OPEN" in captured[-1]


def test_p4a_02_reparse_new_version_does_not_inherit_opened_and_rejects_stale_open(tmp_path: Path):
    """P4A-02: 换版保留阅读位置但新版本不自动开放章节；过期 version_id/round_number 的 open 请求被拒绝。"""
    s = _make_settings(tmp_path)
    book = _import_book(s, "verbook", [("第一章 启程", "旧版开头段落。") ])
    book_id = book["book"]["id"]
    old_ver = book["book"]["current_version_id"]
    sp = reading_spaces.invite_persona_space(s, book_id, "p_soren")["id"]

    # 用户打开旧版第 0 章并读了 3 个字
    reading_permissions.record_chapter_opened(s, sp, 0, owner_reader("owner"), version_id=old_ver, round_number=1)
    reading_reader.update_progress(
        s, sp, owner_reader("owner"),
        chapter_index=0, para_index=1, char_offset=3,
        read_spans=[[1, 0, 1, 3]], mark_read=True, expected_revision=0,
    )
    assert "旧版开头段落" in json.dumps(reading_reader.get_chapter(s, sp, 0, persona_reader("p_soren")), ensure_ascii=False)

    # 导入新版：保留原段，并新增 NEW_VER_PLOT_SECRET 段落；重新解析/更新版本
    new_raw = "第一章 启程\n旧版开头段落。\nNEW_VER_PLOT_SECRET 新版新增剧情。".encode("utf-8")
    src_path = effective_reading_dir(s) / book["book"]["source_relpath"] if book["book"].get("source_relpath") else None
    if src_path and src_path.exists():
        src_path.write_bytes(new_raw)
    else:
        with closing(connect(s.db_path)) as conn:
            rel = conn.execute("SELECT source_file_relpath FROM reading_books WHERE id=?", (book_id,)).fetchone()[0]
        (effective_reading_dir(s) / rel).write_bytes(new_raw)
    reparsed = reading_import.retry_or_reparse_book(s, book_id)
    new_ver = reparsed["book"]["current_version_id"]
    assert new_ver != old_ver

    # 1. 阅读位置迁移保留，但新版未打开前 reading_opened_chapters 为空，人格不可读新增剧情
    prog = reading_reader.get_progress(s, sp, owner_reader("owner"))["self"]
    assert prog["version_id"] == new_ver
    assert prog["char_offset"] == 3
    with closing(connect(s.db_path)) as conn:
        assert reading_permissions.list_opened_chapters_conn(conn, sp, new_ver, 1) == []
    p_ch0_locked = reading_reader.get_chapter(s, sp, 0, persona_reader("p_soren"))
    assert p_ch0_locked["chapter"]["locked"] is True
    assert "NEW_VER_PLOT_SECRET" not in json.dumps(p_ch0_locked, ensure_ascii=False)

    # 2. 携带旧 version_id 的迟到 open 请求必须抛 Conflict 且不污染新版
    with pytest.raises(Conflict):
        reading_permissions.record_chapter_opened(s, sp, 0, owner_reader("owner"), version_id=old_ver, round_number=1)
    with closing(connect(s.db_path)) as conn:
        assert reading_permissions.list_opened_chapters_conn(conn, sp, new_ver, 1) == []

    # 3. 真正打开新版第 0 章后正常开放
    reading_permissions.record_chapter_opened(s, sp, 0, owner_reader("owner"), version_id=new_ver, round_number=1)
    assert "NEW_VER_PLOT_SECRET" in json.dumps(reading_reader.get_chapter(s, sp, 0, persona_reader("p_soren")), ensure_ascii=False)

    # 4. 开启 Round 2 后，携带 Round 1 的迟到 open 请求必须抛 Conflict 且不污染 Round 2
    reading_journal.start_reread_round(s, sp, owner_reader("owner"), confirm=True)
    with pytest.raises(Conflict):
        reading_permissions.record_chapter_opened(s, sp, 0, owner_reader("owner"), version_id=new_ver, round_number=1)
    with closing(connect(s.db_path)) as conn:
        assert reading_permissions.list_opened_chapters_conn(conn, sp, new_ver, 2) == []


def test_p4a_03_list_books_exposes_free_reading_enabled(tmp_path: Path):
    """P4A-03: 书架列表返回共读空间的 free_reading_enabled 以供邀请弹窗回显。"""
    s = _make_settings(tmp_path)
    book = _import_book(s, "echo", [("第一章", "正文。")])
    reading_spaces.invite_persona_space(
        s, book["book"]["id"], "p_soren",
        boundary_mode="independent", allow_ahead=True, free_reading_enabled=True,
    )
    items = reading_library.list_books(s)
    cs = [sp for sp in items[0]["spaces"] if sp["space_kind"] == "coread"][0]
    assert cs["boundary_mode"] == "independent"
    assert cs["allow_ahead"] is True
    assert cs["free_reading_enabled"] is True
