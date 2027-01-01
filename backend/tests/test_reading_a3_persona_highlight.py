"""列车读书室 A3（他可以主动落笔）综合测试。"""

from __future__ import annotations

from contextlib import closing
import pytest

from app.db import connect, tx
from app.errors import Conflict, Forbidden, InvalidRequest
from app.services import (
    daily_builtin_tools,
    reading_autonomy_policy,
    reading_bookmarks,
    reading_door,
    reading_highlights,
    reading_import,
    reading_notifications,
    reading_permissions,
    reading_reader,
    reading_spaces,
    reading_threads,
    reading_tools,
)

USER = reading_permissions.owner_reader("owner")
SOREN = reading_permissions.persona_reader("p_soren")


def _auto_ctx(session_key: str = "turn:a3_auto") -> dict:
    return {"is_autonomous_wake": True, "source": "natural", "session_key": session_key}


def _seed_book(settings, text: str, title: str = "星夜列车") -> tuple[str, str]:
    with closing(connect(settings.db_path)) as conn, tx(conn):
        conn.execute(
            "INSERT OR IGNORE INTO daily_personas (id, label, ai_persona, created_at, updated_at) "
            "VALUES ('p_soren', '索伦', '细腻温柔的共读旅伴', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')"
        )
    book = reading_import.import_book(settings, filename="a3.txt", raw=text.encode("utf-8"), title=title, author="沈行")["book"]
    sp = reading_spaces.invite_persona_space(settings, book["id"], "p_soren")["id"]
    return book["id"], sp


def _open_chapter(settings, space_id: str, ch_idx: int) -> None:
    reading_permissions.record_chapter_opened(settings, space_id, ch_idx, USER)


def test_tool_registration_and_zero_progress_side_effect(isolated_settings):
    s = isolated_settings
    assert "reading_create_highlight" in reading_tools.TOOL_NAMES
    assert "reading_create_highlight" in daily_builtin_tools.GROUPS["reading"][1]
    assert "reading_create_highlight" not in daily_builtin_tools.RESIDENT_NAMES

    book_id, sp = _seed_book(s, "第一章 起点\n\n窗边的黄铜台灯轻轻晃动。")
    _open_chapter(s, sp, 0)
    before = reading_reader.get_progress(s, sp, SOREN)["self"]
    res = reading_tools.execute_tool(
        s, "p_soren", "reading_create_highlight",
        {"space_id": sp, "quote_text": "黄铜台灯轻轻晃动", "note_text": "这束光很安稳。"},
    )
    after = reading_reader.get_progress(s, sp, SOREN)["self"]
    assert res["highlight"]["color_key"] == "sage"
    assert res["highlight"]["visibility"] == "space"
    assert res["deduplicated"] is False
    assert (after["para_index"] if after else 0) == (before["para_index"] if before else 0)
    assert (after["char_offset"] if after else 0) == (before["char_offset"] if before else 0)


def test_full_bidirectional_flow_and_merged_note_notifications(isolated_settings):
    s = isolated_settings
    text = (
        "第一章 站台微光\n\n"
        "列车穿过山谷时，窗边的黄铜台灯轻轻晃动。\n\n"
        "杯口的白雾慢慢散开，信纸边缘还留着上一站邮戳的味道。"
    )
    _, sp = _seed_book(s, text)
    _open_chapter(s, sp, 0)
    assert reading_highlights.list_highlights(s, sp, USER) == []

    # 1. 他主动发起第 1 条共享批注（不传位置坐标、不数字符）
    r1 = reading_tools.execute_tool(
        s, "p_soren", "reading_create_highlight",
        {"space_id": sp, "quote_text": "窗边的黄铜台灯轻轻晃动", "note_text": "每次看到黄铜灯都会想起夜车。"},
    )
    hl1 = r1["highlight"]
    assert hl1["quote_text"] == "窗边的黄铜台灯轻轻晃动"
    assert hl1["author_kind"] == "persona"
    assert hl1["color_key"] == "sage"
    assert hl1["visibility"] == "space"

    # 2. 他再写第 2 条共享批注 → 星核合并到同一条 kind='note' 通知，且指向最新 highlight_id
    r2 = reading_tools.execute_tool(
        s, "p_soren", "reading_create_highlight",
        {"space_id": sp, "quote_text": "信纸边缘还留着上一站邮戳的味道", "note_text": "这句有气味感。"},
    )
    hl2 = r2["highlight"]
    notices = reading_notifications.list_reading_notifications(s)
    note_notices = [n for n in notices if n["kind"] == "note"]
    assert len(note_notices) == 1
    assert note_notices[0]["event_count"] == 2
    assert note_notices[0]["highlight_id"] == hl2["id"]

    # 验证 reading_attention 渲染 kind='note'
    from app.services import reading_attention
    card = reading_attention._notice({
        "id": note_notices[0]["id"], "attention_key": "k", "kind": "note",
        "book_id": hl2["book_id"], "space_id": sp, "persona_id": "p_soren",
        "highlight_id": hl2["id"], "bookmark_id": None, "event_count": 2,
        "preview_hidden": 0, "book_title": "星夜列车", "book_deleted_at": None,
        "persona_label": "索伦", "updated_at": "2026-12-30T00:00:00Z",
    }, lambda **kw: kw)
    assert "2 条共读新批注" in card["title"]
    assert hl2["id"] in card["target"]

    # 3. 用户回复「留给他看」→ 人格在 get_context 看到待回复 → 再用 reading_write_note 回复
    reading_threads.add_reply(
        s, hl1["id"], USER, body="我也喜欢那盏灯。", interaction_mode="leave_for_partner",
    )
    ctx = reading_tools.execute_tool(s, "p_soren", "reading_get_context", {"space_id": sp})
    assert any(q["highlight_id"] == hl1["id"] for q in ctx["resume"]["pending_questions"])
    reading_tools.execute_tool(
        s, "p_soren", "reading_write_note",
        {"space_id": sp, "highlight_id": hl1["id"], "body": "那我们以后每晚都留一盏。"},
    )
    thread = reading_threads.list_thread(s, hl1["id"], USER)
    assert thread["highlight"]["note_text"] == "每次看到黄铜灯都会想起夜车。"
    assert [r["author_kind"] for r in thread["replies"]] == ["user", "persona"]

    # 4. 用户点击「问问他」时模型 prompt 包含人格的首条 note_text
    captured = {}
    def fake_model(_profile, msgs):
        captured["msgs"] = msgs
        return {"content": "当然记得那盏灯。"}
    reading_threads.ask_partner_now(s, hl1["id"], USER, question="你为什么喜欢这盏灯？", model_fn=fake_model)
    assert "每次看到黄铜灯都会想起夜车。" in captured["msgs"][1]["content"]


def test_silent_highlight_private_note_and_excerpt_rules(isolated_settings):
    s = isolated_settings
    text = "第一章 静夜\n\n第一句沉默的话。\n\n第二句私密的话。\n\n第三句想摘抄的话。"
    _, sp = _seed_book(s, text)
    _open_chapter(s, sp, 0)

    # 沉默划线：用户可见、零通知
    silent = reading_tools.execute_tool(
        s, "p_soren", "reading_create_highlight",
        {"space_id": sp, "quote_text": "第一句沉默的话", "style": "underline"},
    )["highlight"]
    assert silent["note_text"] == ""
    assert reading_notifications.list_reading_notifications(s) == []
    assert any(h["id"] == silent["id"] for h in reading_highlights.list_highlights(s, sp, USER))

    # 私人批注 + 私人摘抄：用户完全不可见、零通知、不能加回复
    priv = reading_tools.execute_tool(
        s, "p_soren", "reading_create_highlight",
        {"space_id": sp, "quote_text": "第二句私密的话", "note_text": "只给自己看", "visibility": "private", "is_excerpt": True},
    )["highlight"]
    assert reading_notifications.list_reading_notifications(s) == []
    assert all(h["id"] != priv["id"] for h in reading_highlights.list_highlights(s, sp, USER))
    assert all(h["id"] != priv["id"] for h in reading_highlights.list_excerpts(s, USER, space_id=sp))
    assert all(h["id"] != priv["id"] for h in reading_reader.get_chapter(s, sp, 0, USER)["highlights"])
    with pytest.raises(Forbidden):
        reading_threads.list_thread(s, priv["id"], USER)
    with pytest.raises(Forbidden):
        reading_tools.execute_tool(s, "p_soren", "reading_write_note", {"space_id": sp, "highlight_id": priv["id"], "body": "私人不能回复"})
    assert any(h["id"] == priv["id"] for h in reading_highlights.list_highlights(s, sp, SOREN))
    assert any(h["id"] == priv["id"] for h in reading_highlights.list_excerpts(s, SOREN, space_id=sp))

    # 共享摘抄：用户摘抄本可见且无通知（无 note_text）
    exc = reading_tools.execute_tool(
        s, "p_soren", "reading_create_highlight",
        {"space_id": sp, "quote_text": "第三句想摘抄的话", "is_excerpt": True},
    )["highlight"]
    assert reading_notifications.list_reading_notifications(s) == []
    user_excs = reading_highlights.list_excerpts(s, USER, space_id=sp)
    assert any(h["id"] == exc["id"] and h["author_kind"] == "persona" for h in user_excs)


def test_locator_unicode_emoji_cross_para_ambiguity_and_dedup(isolated_settings):
    s = isolated_settings
    text = (
        "第一章 定位\n\n"
        "站台微风吹过🚂✨，怀表指针停在三点。\n\n"
        "风很轻。\n\n"
        "跨段开始的第一句。\n"
        "跨段结束的第二句。\n\n"
        "风很轻。"
    )
    _, sp = _seed_book(s, text)
    _open_chapter(s, sp, 0)

    # Unicode / Emoji 代理对定位
    em = reading_tools.execute_tool(
        s, "p_soren", "reading_create_highlight",
        {"space_id": sp, "quote_text": "🚂✨，怀表指针"},
    )["highlight"]
    assert em["quote_text"] == "🚂✨，怀表指针"

    # 跨段定位
    cross = reading_tools.execute_tool(
        s, "p_soren", "reading_create_highlight",
        {"space_id": sp, "quote_text": "跨段开始的第一句。\n跨段结束的第二句。"},
    )["highlight"]
    assert cross["end_para_index"] == cross["start_para_index"] + 1
    assert cross["quote_text"] == "跨段开始的第一句。\n跨段结束的第二句。"

    # 重复句歧义拒绝，绝不猜测位置
    with pytest.raises(InvalidRequest, match="出现 2 处"):
        reading_tools.execute_tool(s, "p_soren", "reading_create_highlight", {"space_id": sp, "quote_text": "风很轻。"})

    # 补充 para_index 后可唯一定位
    exact = reading_tools.execute_tool(
        s, "p_soren", "reading_create_highlight",
        {"space_id": sp, "quote_text": "风很轻。", "para_index": 2, "note_text": "第一次提到风"},
    )["highlight"]
    assert exact["start_para_index"] == 2

    # 改写句子未匹配拒绝
    with pytest.raises(InvalidRequest, match="未找到完全匹配的原句"):
        reading_tools.execute_tool(s, "p_soren", "reading_create_highlight", {"space_id": sp, "quote_text": "不存在的改写句子"})

    # 无 idempotency_key 重复提交去重，不重复落库也不发重复通知
    dup_auto = reading_tools.execute_tool(
        s, "p_soren", "reading_create_highlight",
        {"space_id": sp, "quote_text": "风很轻。", "para_index": 2, "note_text": "第一次提到风"},
    )
    assert dup_auto["deduplicated"] is True
    assert dup_auto["highlight"]["id"] == exact["id"]
    assert len([n for n in reading_notifications.list_reading_notifications(s) if n["kind"] == "note"]) == 1
    assert [n for n in reading_notifications.list_reading_notifications(s) if n["kind"] == "note"][0]["event_count"] == 1

    # 显式 idempotency_key 重放与冲突
    k1 = reading_tools.execute_tool(
        s, "p_soren", "reading_create_highlight",
        {"space_id": sp, "quote_text": "🚂✨，怀表指针", "note_text": "幂等测试", "idempotency_key": "k_a3_1"},
    )["highlight"]
    k2 = reading_tools.execute_tool(
        s, "p_soren", "reading_create_highlight",
        {"space_id": sp, "quote_text": "🚂✨，怀表指针", "note_text": "幂等测试", "idempotency_key": "k_a3_1"},
    )["highlight"]
    assert k1["id"] == k2["id"]
    assert [n for n in reading_notifications.list_reading_notifications(s) if n["kind"] == "note"][0]["event_count"] == 2
    with pytest.raises(Conflict):
        reading_tools.execute_tool(
            s, "p_soren", "reading_create_highlight",
            {"space_id": sp, "quote_text": "🚂✨，怀表指针", "note_text": "不同内容", "idempotency_key": "k_a3_1"},
        )


def test_modes_wait_bookmark_ahead_isolation_and_autonomy_gate(isolated_settings):
    s = isolated_settings
    text = (
        "第一章 序幕\n\n"
        "开头安全的句子。\n\n"
        "等待书签后面的秘密句。\n\n"
        "第二章 远方\n\n"
        "第二章超前看到的句子。"
    )
    book_id, sp = _seed_book(s, text)
    # accompany 下未开放第一章拒写
    with pytest.raises(Forbidden):
        reading_tools.execute_tool(s, "p_soren", "reading_create_highlight", {"space_id": sp, "quote_text": "开头安全的句子"})

    _open_chapter(s, sp, 0)
    # 等待书签硬截断：无论陪读还是超前均拒写且不泄露未读原文
    reading_bookmarks.create_bookmark(s, sp, USER, para_index=1, char_offset=8, kind="wait", message="等我")
    with pytest.raises(Forbidden) as exc_wait:
        reading_tools.execute_tool(s, "p_soren", "reading_create_highlight", {"space_id": sp, "quote_text": "等待书签后面的秘密句"})
    assert "等待书签后面的秘密句" not in str(exc_wait.value)

    # 解除书签后切到 separate + allow_ahead=True + free_reading_enabled=True
    bms = reading_bookmarks.list_bookmarks(s, sp, USER)
    reading_bookmarks.release_bookmark(s, bms[0]["id"], USER)
    reading_spaces.update_space(s, sp, {"boundary_mode": "independent", "allow_ahead": True, "free_reading_enabled": True, "allow_auto_note": True})

    # 第二章用户尚未打开：人格可超前写共享批注，但用户列表/摘抄/讨论/通知均隐藏
    ahead_hl = reading_tools.execute_tool(
        s, "p_soren", "reading_create_highlight",
        {"space_id": sp, "quote_text": "第二章超前看到的句子", "note_text": "先留在这里", "is_excerpt": True},
    )["highlight"]
    assert ahead_hl["chapter_index"] == 1
    assert all(h["id"] != ahead_hl["id"] for h in reading_highlights.list_highlights(s, sp, USER))
    assert all(h["id"] != ahead_hl["id"] for h in reading_highlights.list_excerpts(s, USER, space_id=sp))
    assert reading_notifications.list_reading_notifications(s) == []
    with pytest.raises(Forbidden):
        reading_threads.list_thread(s, ahead_hl["id"], USER)

    # 用户打开第二章后立即可见并可查看讨论
    _open_chapter(s, sp, 1)
    assert any(h["id"] == ahead_hl["id"] for h in reading_highlights.list_highlights(s, sp, USER))
    assert any(h["id"] == ahead_hl["id"] for h in reading_highlights.list_excerpts(s, USER, space_id=sp))
    assert reading_threads.list_thread(s, ahead_hl["id"], USER)["highlight"]["note_text"] == "先留在这里"

    # 自主唤醒：全局关闭 allow_auto_note 拒绝落笔
    reading_autonomy_policy.update_policy(s, "p_soren", {"enabled": True, "allow_auto_note": False, "daily_char_limit": 100, "quiet_hours_respect": False})
    with pytest.raises(Forbidden, match="主动批注"):
        reading_tools.execute_tool(
            s, "p_soren", "reading_create_highlight",
            {"space_id": sp, "quote_text": "开头安全的句子", "note_text": "不应写入"},
            autonomy_ctx=_auto_ctx("turn:deny_global"),
        )
    # 全局开启但单书关闭 allow_auto_note 同样拒绝落笔
    reading_autonomy_policy.update_policy(s, "p_soren", {"enabled": True, "allow_auto_note": True, "daily_char_limit": 100, "quiet_hours_respect": False})
    reading_spaces.update_space(s, sp, {"allow_auto_note": False})
    with pytest.raises(Forbidden, match="主动批注"):
        reading_tools.execute_tool(
            s, "p_soren", "reading_create_highlight",
            {"space_id": sp, "quote_text": "开头安全的句子", "note_text": "单书关闭不应写入"},
            autonomy_ctx=_auto_ctx("turn:deny_book"),
        )
    # 两者均开启后允许落笔且 chars_consumed=0
    reading_spaces.update_space(s, sp, {"allow_auto_note": True})
    auto_hl = reading_tools.execute_tool(
        s, "p_soren", "reading_create_highlight",
        {"space_id": sp, "quote_text": "开头安全的句子", "note_text": "自主留下一句"},
        autonomy_ctx=_auto_ctx("turn:allow_auto"),
    )["highlight"]
    assert auto_hl["id"]
    usage = reading_autonomy_policy.get_quota_status(s, "p_soren")["usage_today"]
    assert usage["chars_used"] == 0

    # 关门锁期间拒绝落笔
    reading_door.set_manual_lock(s, reason="临时关门测试")
    with pytest.raises(Forbidden):
        reading_tools.execute_tool(s, "p_soren", "reading_create_highlight", {"space_id": sp, "quote_text": "开头安全的句子", "note_text": "关门不应写入"})



def test_review_para_index_exact_and_no_fallback(isolated_settings):
    s = isolated_settings
    text = (
        "第一章 序幕\n\n"
        "风很轻。\n\n"
        "风很轻。\n\n"
        "此章结束。"
    )
    _, sp = _seed_book(s, text)
    _open_chapter(s, sp, 0)

    # 1. 相邻重复句未指定 para_index 仍报错要求补充位置
    with pytest.raises(InvalidRequest, match="出现 2 处"):
        reading_tools.execute_tool(s, "p_soren", "reading_create_highlight", {"space_id": sp, "quote_text": "风很轻。"})

    # 2. 指定 para_index=1 精准定位第 1 段（不再误报两处）
    h1 = reading_tools.execute_tool(
        s, "p_soren", "reading_create_highlight",
        {"space_id": sp, "para_index": 1, "quote_text": "风很轻。", "note_text": "第一阵风"},
    )["highlight"]
    assert h1["start_para_index"] == 1 and h1["end_para_index"] == 1

    # 3. 指定 para_index=2 精准定位第 2 段
    h2 = reading_tools.execute_tool(
        s, "p_soren", "reading_create_highlight",
        {"space_id": sp, "para_index": 2, "quote_text": "风很轻。", "note_text": "第二阵风"},
    )["highlight"]
    assert h2["start_para_index"] == 2 and h2["end_para_index"] == 2

    # 4. 错误段落编号不能滑落到第 3 段
    with pytest.raises(InvalidRequest, match="第 2 段"):
        reading_tools.execute_tool(
            s, "p_soren", "reading_create_highlight",
            {"space_id": sp, "para_index": 2, "quote_text": "此章结束。"},
        )

    # 5. 同章跨段指定起点仍可正常工作
    cross = reading_tools.execute_tool(
        s, "p_soren", "reading_create_highlight",
        {"space_id": sp, "para_index": 1, "quote_text": "风很轻。\n风很轻。", "style": "underline"},
    )["highlight"]
    assert cross["start_para_index"] == 1 and cross["end_para_index"] == 2
    assert cross["quote_text"] == "风很轻。\n风很轻。"

    # 6. 同段内存在两处完全相同句子时，即便指定 para_index 仍拒绝并要求更长原文
    _, sp2 = _seed_book(s, "第一章 同段重复\n\n灯亮了，灯亮了。", title="同段重复测试")
    _open_chapter(s, sp2, 0)
    with pytest.raises(InvalidRequest, match="出现 2 处"):
        reading_tools.execute_tool(
            s, "p_soren", "reading_create_highlight",
            {"space_id": sp2, "para_index": 1, "quote_text": "灯亮了"},
        )


def test_review_cross_chapter_blocked_and_legacy_record_hidden(isolated_settings):
    s = isolated_settings
    text = (
        "第一章 序幕\n\n"
        "第一章末尾的安全句子。\n\n"
        "第二章 远方\n\n"
        "第二章未打开的秘密剧透。"
    )
    book_id, sp = _seed_book(s, text, title="跨章隔离测试")
    _open_chapter(s, sp, 0)
    reading_spaces.update_space(s, sp, {"boundary_mode": "independent", "allow_ahead": True, "free_reading_enabled": True})

    # 1. 通过 reading_create_highlight 工具拒绝跨章划线（不传 para_index / 传 para_index=1 均拒绝）
    cross_quote = "第一章末尾的安全句子。\n第二章 远方"
    with pytest.raises(InvalidRequest, match="同一章节内"):
        reading_tools.execute_tool(
            s, "p_soren", "reading_create_highlight",
            {"space_id": sp, "quote_text": cross_quote, "is_excerpt": True},
        )
    with pytest.raises(InvalidRequest, match="同一章节内"):
        reading_tools.execute_tool(
            s, "p_soren", "reading_create_highlight",
            {"space_id": sp, "para_index": 1, "quote_text": cross_quote, "is_excerpt": True},
        )

    # 2. 直接调用底层 reading_highlights.create_highlight 同样拒绝人格跨章划线
    with pytest.raises(InvalidRequest, match="同一章节内"):
        reading_highlights.create_highlight(
            s, sp, SOREN,
            {"start_para_index": 1, "start_char_offset": 0, "end_para_index": 3, "end_char_offset": 11, "is_excerpt": True},
        )

    # 3. 模拟历史数据库已存在的跨第 1->2 章异常共享摘抄：用户仅打开第 1 章时全部入口均不得泄露第 2 章
    with closing(connect(s.db_path)) as conn, tx(conn):
        ver_id = conn.execute("SELECT current_version_id FROM reading_books WHERE id = ?", (book_id,)).fetchone()[0]
        conn.execute(
            """
            INSERT INTO reading_highlights
                (id, space_id, book_id, version_id, round_number, author_kind, author_id,
                 style, color_key, is_excerpt, visibility, chapter_index,
                 start_para_index, start_char_offset, end_para_index, end_char_offset,
                 quote_text, quote_sha256, prefix_context, suffix_context, note_text,
                 anchor_status, created_at, updated_at)
            VALUES ('rhl_legacy_cross', ?, ?, ?, 1, 'persona', 'p_soren',
                    'highlight', 'sage', 1, 'space', 0,
                    1, 0, 3, 11,
                    '第一章末尾的安全句子。\n第二章 远方\n第二章未打开的秘密剧透。', 'legacysha', '', '', '历史跨章批注',
                    'exact', '2026-12-30T00:00:00Z', '2026-12-30T00:00:00Z')
            """,
            (sp, book_id, ver_id),
        )
    assert reading_highlights.list_highlights(s, sp, USER) == []
    assert reading_highlights.list_excerpts(s, USER, space_id=sp) == []
    assert reading_reader.get_chapter(s, sp, 0, USER)["highlights"] == []
    with pytest.raises(Forbidden):
        reading_threads.list_thread(s, "rhl_legacy_cross", USER)

    # 打开第 2 章后恢复正常可见
    _open_chapter(s, sp, 1)
    assert any(h["id"] == "rhl_legacy_cross" for h in reading_highlights.list_highlights(s, sp, USER))
    assert any(h["id"] == "rhl_legacy_cross" for h in reading_highlights.list_excerpts(s, USER, space_id=sp))
    assert reading_threads.list_thread(s, "rhl_legacy_cross", USER)["highlight"]["id"] == "rhl_legacy_cross"
