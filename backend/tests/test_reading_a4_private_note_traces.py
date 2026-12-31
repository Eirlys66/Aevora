"""列车读书室 A4（他的私人批注存在感与章节统计）综合测试。"""

from __future__ import annotations

import json
from contextlib import closing

from app.db import connect, tx
from app.services import (
    reading_highlights,
    reading_import,
    reading_journal,
    reading_memorial,
    reading_memory_view,
    reading_permissions,
    reading_reader,
    reading_spaces,
    reading_stats,
    reading_threads,
    reading_tools,
)

USER = reading_permissions.owner_reader("owner")
SOREN = reading_permissions.persona_reader("p_soren")
ASTAR = reading_permissions.persona_reader("p_astar")


def _seed_personas(settings) -> None:
    with closing(connect(settings.db_path)) as conn, tx(conn):
        conn.execute(
            "INSERT OR IGNORE INTO daily_personas (id, label, ai_persona, created_at, updated_at) "
            "VALUES ('p_soren', '索伦', '细腻温柔的共读旅伴', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')"
        )
        conn.execute(
            "INSERT OR IGNORE INTO daily_personas (id, label, ai_persona, created_at, updated_at) "
            "VALUES ('p_astar', '阿斯塔', '冷静理性的共读旅伴', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')"
        )


def _import_and_invite(settings, title: str, text: str, persona_id: str = "p_soren", *, allow_ahead: bool = True) -> tuple[str, str]:
    _seed_personas(settings)
    book = reading_import.import_book(settings, filename=f"{title}.txt", raw=text.encode("utf-8"), title=title, author="沈行")["book"]
    sp = reading_spaces.invite_persona_space(
        settings, book["id"], persona_id,
        boundary_mode=("independent" if allow_ahead else "accompany"),
        allow_ahead=allow_ahead,
        free_reading_enabled=True,
    )["id"]
    return book["id"], sp


def test_counts_chapter_distribution_updates_and_zero_leak(isolated_settings):
    s = isolated_settings
    secret_note_1 = "A4_PRIVATE_SECRET_NOTE_CH0"
    secret_note_2 = "A4_PRIVATE_SECRET_NOTE_CH2_AHEAD"
    secret_quote_2 = "第二章里只有他看见的秘密句子"
    text = (
        "第一章 雨夜\n\n"
        "共享划线纯文字一句。\n\n共享批注带想法一句。\n\n私人纯划线无文字一句。\n\n私人批注第一条原句。\n\n"
        "第二章 离开\n\n"
        "这一章只有共享讨论和回复，没有私人批注。\n\n"
        "第三章 未寄出的信\n\n"
        f"{secret_quote_2}。另一条私人批注准备删除。"
    )
    book_id, sp = _import_and_invite(s, "雨夜行车", text, "p_soren", allow_ahead=True)
    # 用户仅打开第一章（第 3 章为超前阅读）
    reading_permissions.record_chapter_opened(s, sp, 0, USER)

    # 共享纯划线（+1 highlight, 0 shared_note, 0 excerpt）
    reading_tools.execute_tool(s, "p_soren", "reading_create_highlight", {
        "space_id": sp, "chapter_index": 0, "quote_text": "共享划线纯文字一句",
    })
    # 共享批注 + 摘抄（+1 highlight, +1 shared_note, +1 excerpt）
    shared_hl = reading_tools.execute_tool(s, "p_soren", "reading_create_highlight", {
        "space_id": sp, "chapter_index": 0, "quote_text": "共享批注带想法一句",
        "note_text": "雨声很适合读书", "is_excerpt": True,
    })["highlight"]
    # 私人纯划线（无文字！不计入私人批注，也不计入共享划线/摘抄）
    reading_tools.execute_tool(s, "p_soren", "reading_create_highlight", {
        "space_id": sp, "chapter_index": 0, "quote_text": "私人纯划线无文字一句",
        "visibility": "private", "is_excerpt": True,
    })
    # 第 1 章私人文字批注（+1 private_note）
    priv_ch0 = reading_tools.execute_tool(s, "p_soren", "reading_create_highlight", {
        "space_id": sp, "chapter_index": 0, "quote_text": "私人批注第一条原句",
        "note_text": secret_note_1, "visibility": "private",
    })["highlight"]
    # 第 1 章共享回复 & 阅读手记（均不得计入私人批注）
    reading_threads.add_reply(s, shared_hl["id"], SOREN, body="这是一条讨论回复", visibility="space")
    reading_journal.create_journal(s, sp, SOREN, {"title": "私密手记", "body": "手记不计入私人批注", "visibility": "private"})
    # 第 2 章仅共享讨论（无私人批注 -> 无锁标记）
    reading_permissions.record_chapter_opened(s, sp, 1, USER)
    reading_tools.execute_tool(s, "p_soren", "reading_create_highlight", {
        "space_id": sp, "chapter_index": 1, "quote_text": "这一章只有共享讨论和回复",
        "note_text": "这里很安静",
    })
    # 第 3 章（用户尚未打开！超前）留下 2 条私人文字批注
    reading_tools.execute_tool(s, "p_soren", "reading_create_highlight", {
        "space_id": sp, "chapter_index": 2, "quote_text": secret_quote_2,
        "note_text": secret_note_2, "visibility": "private",
    })
    priv_del = reading_tools.execute_tool(s, "p_soren", "reading_create_highlight", {
        "space_id": sp, "chapter_index": 2, "quote_text": "另一条私人批注准备删除",
        "note_text": "即将删除的私人批注", "visibility": "private",
    })["highlight"]

    # 1. 核对统计口径与章节分布（含超前章仅返回章节与数量）
    stats = reading_stats.get_reading_stats(s, space_id=sp, viewer_reader=USER)
    tr = stats["partner_traces"]
    assert tr["highlight_count"] == 3
    assert tr["shared_note_count"] == 2
    assert tr["private_note_count"] == 3
    assert tr["excerpt_count"] == 1
    assert tr["private_note_chapters"] == [
        {"chapter_index": 0, "chapter_title": "第一章 雨夜", "count": 1},
        {"chapter_index": 2, "chapter_title": "第三章 未寄出的信", "count": 2},
    ]

    # 2. 核对目录与章末计数
    toc = reading_reader.get_toc(s, sp, USER)
    by_ch = {c["chapter_index"]: c for c in toc["chapters"]}
    assert by_ch[0]["discussion_count"] == 1 and by_ch[0]["partner_private_note_count"] == 1
    assert by_ch[1]["discussion_count"] == 1 and by_ch[1]["partner_private_note_count"] == 0
    assert by_ch[2]["discussion_count"] == 0 and by_ch[2]["partner_private_note_count"] == 2
    assert reading_reader.get_chapter(s, sp, 0, USER)["chapter"]["partner_private_note_count"] == 1
    assert reading_reader.get_chapter(s, sp, 1, USER)["chapter"]["partner_private_note_count"] == 0

    # 3. 核对全链路用户侧输出绝对不含私人批注正文、原句、精确位置
    memorial = reading_memorial.get_memorial_page(s, sp, USER)
    assert memorial["partner_traces"]["private_note_count"] == 3
    persona_stats = reading_stats.get_reading_stats(s, persona_id="p_soren", viewer_reader=USER)
    assert len(persona_stats["book_traces"]) == 1
    user_hls = reading_highlights.list_highlights(s, sp, USER)
    user_excs = reading_highlights.list_excerpts(s, USER, space_id=sp)
    mem_view = reading_memory_view.inspect_memory(s, sp)
    blob = json.dumps([stats, persona_stats, toc, memorial, user_hls, user_excs, mem_view], ensure_ascii=False)
    for forbidden in (secret_note_1, secret_note_2, secret_quote_2, "即将删除的私人批注", "私人纯划线无文字一句", priv_ch0["id"], priv_del["id"]):
        assert forbidden not in blob, f"Private content leaked to user-side payload: {forbidden}"

    # 4. 验证人格生成「共享」手记时输入材料不含自己的私人批注；而人格本人仍可读自己的私人批注
    seen_prompt = {}
    def fake_model(_prof, msgs):
        seen_prompt["text"] = "\n".join(str(m.get("content") or "") for m in msgs)
        return {"content": "共享手记内容"}
    reading_journal.generate_persona_journal(s, sp, USER, visibility="space", model_fn=fake_model)
    assert secret_note_1 not in seen_prompt["text"]
    assert secret_note_2 not in seen_prompt["text"]
    assert any(h["id"] == priv_ch0["id"] for h in reading_highlights.list_highlights(s, sp, SOREN))

    # 5. 验证删除一条私人批注后统计实时更新
    reading_highlights.delete_highlight(s, priv_del["id"], SOREN)
    tr_after_del = reading_stats.get_reading_stats(s, space_id=sp, viewer_reader=USER)["partner_traces"]
    assert tr_after_del["private_note_count"] == 2
    assert tr_after_del["private_note_chapters"][1]["count"] == 1
    assert reading_reader.get_toc(s, sp, USER)["chapters"][2]["partner_private_note_count"] == 1

    # 6. 验证私人批注改为共享后，私人数量减 1、共享数量与划线数量各加 1
    reading_highlights.update_highlight(s, priv_ch0["id"], SOREN, {"visibility": "space"})
    tr_after_share = reading_stats.get_reading_stats(s, space_id=sp, viewer_reader=USER)["partner_traces"]
    assert tr_after_share["private_note_count"] == 1
    assert tr_after_share["shared_note_count"] == 3
    assert tr_after_share["highlight_count"] == 4
    assert [c["chapter_index"] for c in tr_after_share["private_note_chapters"]] == [2]
    assert reading_reader.get_chapter(s, sp, 0, USER)["chapter"]["partner_private_note_count"] == 0


def test_isolation_across_books_personas_and_rounds(isolated_settings):
    s = isolated_settings
    b1, sp_soren_b1 = _import_and_invite(s, "甲书", "第一章 甲\n\n甲书第一句。\n\n第二章 甲二\n\n甲书第二句。", "p_soren")
    sp_astar_b1 = reading_spaces.invite_persona_space(s, b1, "p_astar", boundary_mode="independent", allow_ahead=True)["id"]
    _b2, sp_soren_b2 = _import_and_invite(s, "乙书", "第一章 乙\n\n乙书第一句。", "p_soren")

    reading_permissions.record_chapter_opened(s, sp_soren_b1, 0, USER)
    reading_permissions.record_chapter_opened(s, sp_astar_b1, 0, USER)
    reading_permissions.record_chapter_opened(s, sp_soren_b2, 0, USER)

    reading_tools.execute_tool(s, "p_soren", "reading_create_highlight", {
        "space_id": sp_soren_b1, "chapter_index": 0, "quote_text": "甲书第一句", "note_text": "索伦甲书私批", "visibility": "private",
    })
    reading_tools.execute_tool(s, "p_soren", "reading_create_highlight", {
        "space_id": sp_soren_b2, "chapter_index": 0, "quote_text": "乙书第一句", "note_text": "索伦乙书私批", "visibility": "private",
    })
    reading_tools.execute_tool(s, "p_astar", "reading_create_highlight", {
        "space_id": sp_astar_b1, "chapter_index": 0, "quote_text": "甲书第一句", "note_text": "阿斯塔甲书私批", "visibility": "private",
    })

    # 书籍与人格严格隔离
    assert reading_stats.get_reading_stats(s, space_id=sp_soren_b1, viewer_reader=USER)["partner_traces"]["private_note_count"] == 1
    assert reading_stats.get_reading_stats(s, space_id=sp_astar_b1, viewer_reader=USER)["partner_traces"]["private_note_count"] == 1
    assert reading_stats.get_reading_stats(s, space_id=sp_soren_b2, viewer_reader=USER)["partner_traces"]["private_note_count"] == 1
    soren_all = reading_stats.get_reading_stats(s, persona_id="p_soren", viewer_reader=USER)["book_traces"]
    astar_all = reading_stats.get_reading_stats(s, persona_id="p_astar", viewer_reader=USER)["book_traces"]
    assert {t["book_title"] for t in soren_all} == {"甲书", "乙书"}
    assert {t["book_title"] for t in astar_all} == {"甲书"}

    # 新阅读轮次独立统计（沿用项目现有阅读轮次口径）
    with closing(connect(s.db_path)) as conn, tx(conn):
        conn.execute("UPDATE reading_spaces SET current_round = 2 WHERE id = ?", (sp_soren_b1,))
    r2_tr = reading_stats.get_reading_stats(s, space_id=sp_soren_b1, viewer_reader=USER)["partner_traces"]
    assert r2_tr["round_number"] == 2
    assert r2_tr["private_note_count"] == 0
    assert r2_tr["private_note_chapters"] == []

    # 人格视角不返回用户侧汇总字段（也不允许跨人格查询）
    p_stats = reading_stats.get_reading_stats(s, space_id=sp_soren_b1, viewer_reader=SOREN)
    assert "partner_traces" not in p_stats and "book_traces" not in p_stats
    p_toc = reading_reader.get_toc(s, sp_soren_b1, SOREN)
    assert all("partner_private_note_count" not in c for c in p_toc["chapters"])
