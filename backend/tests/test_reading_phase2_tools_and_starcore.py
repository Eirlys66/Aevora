"""二期专项测试：按需阅读工具组、三种互动、星核合并通知与失效隐藏。"""
from __future__ import annotations

from contextlib import closing
from pathlib import Path

import pytest

from app.clock import utcnow_iso
from app.config import Settings, effective_reading_dir
from app.db import connect, init_db
from app.services import (
    daily_builtin_tools,
    notification_attention,
    reading_highlights,
    reading_import,
    reading_library,
    reading_notifications,
    reading_reader,
    reading_spaces,
    reading_threads,
    reading_tools,
)
from app.services import reading_permissions
from app.services.reading_permissions import owner_reader, persona_reader


def _make_settings(tmp_path: Path) -> Settings:
    db_file = tmp_path / "p2_tools.db"
    init_db(db_file)
    now = utcnow_iso()
    with closing(connect(db_file)) as conn:
        conn.execute("INSERT INTO daily_personas (id, label, ai_persona, created_at, updated_at) VALUES ('p_soren', '鸯青', '温柔慢热', ?, ?)", (now, now))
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


def test_reading_tools_deferred_and_three_interactions_and_starcore_merge(tmp_path: Path):
    s = _make_settings(tmp_path)
    # 1. 阅读工具必须位于按需分组，绝不进入常驻工具集，且不包含任何开门/改额度工具
    assert "reading" in daily_builtin_tools.GROUPS
    assert not (reading_tools.TOOL_NAMES & daily_builtin_tools.RESIDENT_NAMES)
    assert all("open" not in n and "unlock" not in n and "quota" not in n for n in reading_tools.TOOL_NAMES)

    txt = "第一章 初遇\n他在站台边等了很久，手里攥着一枚旧车票。绝密后文：其实是妹妹寄来的。"
    imp = reading_import.import_book(s, filename="ticket.txt", raw=txt.encode("utf-8"))
    book_id = imp["book"]["id"]
    sp = reading_spaces.invite_persona_space(s, book_id, "p_soren")["id"]

    # 用户读到「旧车票。」之前，未读后文剧透隔离
    ch = reading_reader.get_chapter(s, sp, 0, owner_reader("owner"))
    p1 = ch["paragraphs"][1]
    cut = p1["text"].index("旧车票。") + len("旧车票。")
    reading_permissions.record_chapter_opened(s, sp, 0, owner_reader("owner"))
    reading_reader.update_progress(s, sp, owner_reader("owner"), chapter_index=0, para_index=1, char_offset=cut, read_spans=[[0, 0, 1, cut]], mark_read=True)

    hl = reading_highlights.create_highlight(
        s, sp, owner_reader("owner"),
        {"style": "wavy", "start_para_index": 1, "start_char_offset": 0, "end_para_index": 1, "end_char_offset": 12, "note_text": "私密感触"},
    )

    # 2. 互动1：留给他看 -> 待读队列，零模型调用，不发通知干扰用户
    r_leave = reading_threads.add_reply(s, hl["id"], owner_reader("owner"), body="你觉得他在等谁？", interaction_mode="leave_for_partner")
    assert r_leave["reply_state"] == "pending_partner"
    assert reading_notifications.list_reading_notifications(s) == []

    # 3. 人格通过工具读取上下文与搜索（无法搜到未读剧透）并回复两次 -> 星核按线程合并为 1 条
    assert reading_tools.execute_tool(s, "p_soren", "reading_list_books", {})["books"][0]["space_id"] == sp
    ctx = reading_tools.execute_tool(s, "p_soren", "reading_get_context", {"space_id": sp})
    assert len(ctx["resume"]["pending_questions"]) == 1
    # 第四期按章开放：第 0 章已开放，可检索本章；未开放章节仍不可检索
    assert len(reading_tools.execute_tool(s, "p_soren", "reading_search", {"space_id": sp, "query": "妹妹寄来的"})["results"]) >= 1
    reading_tools.execute_tool(s, "p_soren", "reading_write_note", {"space_id": sp, "highlight_id": hl["id"], "body": "我觉得他在等一个承诺。"})
    reading_tools.execute_tool(s, "p_soren", "reading_write_note", {"space_id": sp, "highlight_id": hl["id"], "body": "秘密私语不应泄露在星核标题里。"})

    notifs = reading_notifications.list_reading_notifications(s, only_unread=True)
    assert len(notifs) == 1 and notifs[0]["event_count"] == 2
    att = notification_attention.collect_attention(s)
    reading_att = [it for it in att["items"] if it["source_type"] == "reading_coread"]
    assert len(reading_att) == 1
    assert "2 条共读新回复" in reading_att[0]["title"]
    assert "秘密私语" not in reading_att[0]["title"] and "秘密私语" not in reading_att[0]["what_failed"]

    old_key = reading_att[0]["id"]
    notification_attention.mark_attention_read(s, [old_key])
    # 实际打开通知才标记 seen
    opened = reading_notifications.open_reading_notification(s, notifs[0]["id"])
    assert opened["valid"] is True and opened["status"] == "seen" and opened["para_index"] == 1
    assert reading_notifications.list_reading_notifications(s, only_unread=True) == []

    # 4. 互动2：问问他（传入只含允许阅读的原文）
    seen_prompts: list[str] = []
    def mock_model(_cfg, msgs):
        seen_prompts.append(msgs[-1]["content"])
        return {"content": "也许只是一段没说完的话。"}
    ask_res = reading_threads.ask_partner_now(s, hl["id"], owner_reader("owner"), question="你猜下一段是什么？", model_fn=mock_model)
    # 第四期按章开放：第 0 章已开放，问问他可见本章上下文
    assert "旧车票" in seen_prompts[0]
    assert ask_res["reply"]["body"] == "也许只是一段没说完的话。"

    # 新事件不能被旧界面迟到的回执吃掉。
    notification_attention.mark_attention_read(s, [old_key])
    fresh = next(i for i in notification_attention.collect_attention(s)["items"] if i["source_type"] == "reading_coread")
    assert fresh["id"] != old_key and not fresh["read_at"]

    # 5. 互动3：带到聊天里预览与确认
    prev = reading_threads.preview_send_to_chat(s, hl["id"], owner_reader("owner"), note="聊聊这一句")
    assert "虚构阅读语境" in prev["preview_text"] and "#/reading?" in prev["return_link"]
    sent = reading_threads.confirm_send_to_chat(s, hl["id"], owner_reader("owner"), persona_id="p_soren", note="聊聊这一句")
    assert sent["sent"] is True and sent["chat_route"].startswith("#/daily/p_soren")

    # 6. 移入回收站后，通知隐藏预览并返回明确失效原因
    n2 = reading_notifications.list_reading_notifications(s, only_unread=True)[0]
    reading_library.trash_book(s, book_id)
    bad_open = reading_notifications.open_reading_notification(s, n2["id"])
    assert bad_open["valid"] is False and bad_open["reason"] == "book_trashed"
