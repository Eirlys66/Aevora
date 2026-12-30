"""二期专项测试：字符级已读边界、共同书签硬截断、关门锁与在途竞态。"""
from __future__ import annotations

import io
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.clock import iso_utc, utcnow_iso
from app.config import Settings, effective_reading_dir
from app.db import connect, init_db
from app.errors import Conflict, Forbidden
from app.services import (
    reading_anchors,
    reading_bookmarks,
    reading_door,
    reading_highlights,
    reading_import,
    reading_library,
    reading_notifications,
    reading_reader,
    reading_spaces,
    reading_threads,
)
from app.services import reading_permissions
from app.services.reading_permissions import owner_reader, persona_reader


def _make_settings(tmp_path: Path) -> Settings:
    db_file = tmp_path / "p2.db"
    init_db(db_file)
    now = utcnow_iso()
    with closing(connect(db_file)) as conn:
        conn.execute("INSERT INTO daily_personas (id, label, created_at, updated_at) VALUES ('p_soren', '鸯青', ?, ?)", (now, now))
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


def test_char_level_spans_clip_long_paragraph_and_prevent_spoiler(tmp_path: Path):
    s = _make_settings(tmp_path)
    txt = (
        "第一章 车站长夜\n"
        "前半段是安全可读的站台描写🚂，微风吹动旧灯影。这里是分界线。后半段是未读剧透：幕后真凶其实是老站长本人！\n"
        "第二章 终局揭晓\n"
        "这里是尚未阅读的第二章秘密结局。"
    )
    imp = reading_import.import_book(s, filename="long.txt", raw=txt.encode("utf-8"))
    book_id = imp["book"]["id"]
    sp = reading_spaces.invite_persona_space(s, book_id, "p_soren", boundary_mode="accompany")["id"]

    ch0_owner = reading_reader.get_chapter(s, sp, 0, owner_reader("owner"))
    p1 = ch0_owner["paragraphs"][1]
    cut_cp = p1["text"].index("这里是分界线。") + len("这里是分界线。")

    # 用户滚动只读到长段前半段 cut_cp，后半段剧透未读
    reading_permissions.record_chapter_opened(s, sp, 0, owner_reader("owner"))
    reading_reader.update_progress(
        s, sp, owner_reader("owner"),
        chapter_index=0, para_index=p1["para_index"], char_offset=cut_cp,
        read_spans=[[0, 0, p1["para_index"], cut_cp]], mark_read=True, expected_revision=0,
    )

    # 第四期按章开放：第 0 章已开放，本章全文可读；第 1 章未开放仍严格锁定与脱敏
    ch0_persona = reading_reader.get_chapter(s, sp, 0, persona_reader("p_soren"))
    joined = "\n".join(p["text"] for p in ch0_persona["paragraphs"])
    assert "安全可读的站台描写🚂" in joined
    assert "幕后真凶" in joined

    toc_p = reading_reader.get_toc(s, sp, persona_reader("p_soren"))
    assert "终局揭晓" not in toc_p["chapters"][1]["title"]
    assert toc_p["chapters"][1]["locked"] is True
    assert reading_reader.search_space(s, sp, "终局揭晓", persona_reader("p_soren")) == []
    assert len(reading_reader.search_space(s, sp, "站台描写", persona_reader("p_soren"))) == 1

    # 等待书签仍作为精确句级硬上限，优先于整章开放
    reading_bookmarks.create_bookmark(s, sp, owner_reader("owner"), para_index=p1["para_index"], char_offset=cut_cp, kind="wait")
    ch0_capped = reading_reader.get_chapter(s, sp, 0, persona_reader("p_soren"))
    capped_joined = "\n".join(p["text"] for p in ch0_capped["paragraphs"])
    assert "幕后真凶" not in capped_joined
    assert "老站长" not in capped_joined
    assert reading_reader.search_space(s, sp, "幕后真凶", persona_reader("p_soren")) == []


def test_wait_bookmark_hard_caps_independent_mode_and_notifies_once(tmp_path: Path):
    s = _make_settings(tmp_path)
    txt = "第一章\n第一段安全。\n第二段是等待点，之后藏着剧透内容。\n第三段彻底未开放。"
    imp = reading_import.import_book(s, filename="bm.txt", raw=txt.encode("utf-8"))
    book_id = imp["book"]["id"]
    # 即使在 independent + allow_ahead=1 模式下，等待书签仍然硬截断！
    sp = reading_spaces.invite_persona_space(s, book_id, "p_soren", boundary_mode="independent", allow_ahead=True)["id"]
    bm = reading_bookmarks.create_bookmark(s, sp, owner_reader("owner"), para_index=2, char_offset=6, kind="wait", message="等我")

    ch = reading_reader.get_chapter(s, sp, 0, persona_reader("p_soren"))
    joined = "\n".join(p["text"] for p in ch["paragraphs"])
    assert "第一段安全" in joined
    assert "剧透内容" not in joined
    assert "第三段彻底未开放" not in joined

    # 人格尝试越过等待书签更新进度 -> 被拦截并只发一次到达通知
    with pytest.raises(Forbidden, match="等待书签"):
        reading_reader.update_progress(s, sp, persona_reader("p_soren"), chapter_index=0, para_index=3, char_offset=0)
    with pytest.raises(Forbidden, match="等待书签"):
        reading_reader.update_progress(s, sp, persona_reader("p_soren"), chapter_index=0, para_index=3, char_offset=0)
    notifs = reading_notifications.list_reading_notifications(s)
    assert len(notifs) == 1 and notifs[0]["event_count"] == 1

    # 人格无权解除用户书签
    with pytest.raises(Forbidden):
        reading_bookmarks.release_bookmark(s, bm["id"], persona_reader("p_soren"))

    # 用户解除后才可继续阅读第 3 段
    reading_bookmarks.release_bookmark(s, bm["id"], owner_reader("owner"))
    ch_after = reading_reader.get_chapter(s, sp, 0, persona_reader("p_soren"))
    assert "第三段彻底未开放" in "\n".join(p["text"] for p in ch_after["paragraphs"])


def test_door_lock_scheduled_pause_and_inflight_race_discard(tmp_path: Path):
    s = _make_settings(tmp_path)
    txt = "第一章\n窗外夜色很静。"
    imp = reading_import.import_book(s, filename="door.txt", raw=txt.encode("utf-8"))
    book_id = imp["book"]["id"]
    sp = reading_spaces.invite_persona_space(s, book_id, "p_soren")["id"]
    reading_permissions.record_chapter_opened(s, sp, 0, owner_reader("owner"))
    reading_reader.update_progress(s, sp, owner_reader("owner"), chapter_index=0, para_index=1, char_offset=6, read_spans=[[0, 0, 1, 6]], mark_read=True)
    hl = reading_highlights.create_highlight(s, sp, owner_reader("owner"), {"style": "highlight", "start_para_index": 1, "start_char_offset": 0, "end_para_index": 1, "end_char_offset": 4})

    # 定时暂停设置后，手动关门不会被过期逻辑覆盖
    future = iso_utc(datetime.now(timezone.utc) + timedelta(hours=2))
    p_state = reading_door.set_scheduled_pause(s, resume_at=future)
    assert p_state["is_locked"] is True and p_state["lock_kind"] == "scheduled_pause"
    m_state = reading_door.set_manual_lock(s, reason="先闭门")
    assert m_state["is_locked"] is True and m_state["lock_kind"] == "manual"
    # 用户仍可读，人格被阻断
    assert len(reading_reader.get_chapter(s, sp, 0, owner_reader("owner"))["paragraphs"]) >= 1
    with pytest.raises(Forbidden, match="关门"):
        reading_reader.get_chapter(s, sp, 0, persona_reader("p_soren"))
    reading_door.open_door(s)

    # 在途竞态：mock 模型阻塞期间用户关门 -> 迟到回复被丢弃，不落库、不发通知
    entered = threading.Event()
    proceed = threading.Event()
    err_holder: list[Exception] = []

    def slow_model(_cfg, _msgs):
        entered.set()
        proceed.wait(timeout=3)
        return {"content": "迟到的回复不应落库"}

    def run_ask():
        try:
            reading_threads.ask_partner_now(s, hl["id"], owner_reader("owner"), question="你在吗？", model_fn=slow_model)
        except Exception as exc:
            err_holder.append(exc)

    th = threading.Thread(target=run_ask)
    th.start()
    assert entered.wait(timeout=2)
    reading_door.set_manual_lock(s, reason="中途关门")
    proceed.set()
    th.join(timeout=3)

    assert len(err_holder) == 1 and isinstance(err_holder[0], (Forbidden, Conflict))
    assert reading_threads.list_thread(s, hl["id"], owner_reader("owner"))["replies"] == []
    assert reading_notifications.list_reading_notifications(s) == []
