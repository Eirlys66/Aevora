"""先期验证：跨页中文+表情+组合字符锚点定位与多空间权限隔离。"""
from __future__ import annotations

from contextlib import closing
from pathlib import Path

import pytest

from app.clock import utcnow_iso
from app.db import connect, init_db
from app.errors import Forbidden, InvalidRequest
from app.services import reading_anchors as anchors, reading_spans as spans_mod
from app.services import reading_permissions as perms


def _sample_paragraphs() -> list[dict]:
    return [
        {"para_index": 0, "chapter_index": 0, "text": "窗外的列车🚂缓缓驶过暮色，e\u0301 带着旧纸与松针的味道。"},
        {"para_index": 1, "chapter_index": 0, "text": "他是不是还在等她？站台灯影拉得很长。"},
        {"para_index": 2, "chapter_index": 0, "text": "第十页的结尾没有句号，只留下一枚黄铜书签。"},
    ]


def test_cross_paragraph_unicode_quote_and_relocation():
    paras = _sample_paragraphs()
    p0 = paras[0]["text"]
    start_off = p0.index("列车")
    end_off = paras[1]["text"].index("？") + 1
    quote, pre, suf, digest = anchors.extract_quote(paras, 0, start_off, 1, end_off)
    assert quote == "列车🚂缓缓驶过暮色，e\u0301 带着旧纸与松针的味道。\n他是不是还在等她？"
    assert pre == "窗外的"
    assert suf == "站台灯影拉得很长。"
    assert len(digest) == 64

    anchor = {
        "chapter_index": 0,
        "start_para_index": 0,
        "start_char_offset": start_off,
        "end_para_index": 1,
        "end_char_offset": end_off,
        "quote_text": quote,
        "prefix_context": pre,
        "suffix_context": suf,
    }
    assert anchors.verify_or_relocate_anchor(paras, anchor)["status"] == "exact"

    shifted = [
        {"para_index": 0, "chapter_index": 0, "text": "序言：这是修订后新增的一段。"},
        *[{**p, "para_index": p["para_index"] + 1} for p in paras],
    ]
    res_reloc = anchors.verify_or_relocate_anchor(shifted, anchor)
    assert res_reloc["status"] == "relocated"
    assert res_reloc["start_para_index"] == 1
    assert res_reloc["end_para_index"] == 2
    q2, _, _, _ = anchors.extract_quote(
        shifted,
        res_reloc["start_para_index"],
        res_reloc["start_char_offset"],
        res_reloc["end_para_index"],
        res_reloc["end_char_offset"],
    )
    assert q2 == quote

    rewritten = [{"para_index": 0, "chapter_index": 0, "text": "完全不同的另一本书正文。"}]
    assert anchors.verify_or_relocate_anchor(rewritten, anchor)["status"] == "unmatched"

    with pytest.raises(InvalidRequest):
        anchors.extract_quote(paras, 1, 5, 1, 2)


def test_jump_chapter_does_not_fill_unread_middle():
    ranges = spans_mod.merge_read_ranges([], 0, 2)
    ranges = spans_mod.merge_read_ranges(ranges, 8, 9)
    assert ranges == [[0, 2], [8, 9]]
    assert spans_mod.compute_read_ratio(ranges, 10) == pytest.approx(0.5)


def test_space_isolation_private_drafts_revoke_and_recommendation(tmp_path: Path):
    db_file = tmp_path / "reading_iso.db"
    init_db(db_file)
    now = utcnow_iso()
    with closing(connect(db_file)) as conn:
        conn.execute("INSERT INTO daily_personas (id, label, created_at, updated_at) VALUES ('p_a', '鸯青', ?, ?)", (now, now))
        conn.execute("INSERT INTO daily_personas (id, label, created_at, updated_at) VALUES ('p_b', '溯光', ?, ?)", (now, now))
        conn.execute(
            "INSERT INTO reading_books (id, title, format, source_sha256, current_version_id, import_status, visibility, created_at, updated_at) "
            "VALUES ('bk_priv', '私密日记', 'txt', 'sha1', 'v_priv', 'ready', 'private', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO reading_spaces (id, book_id, space_kind, persona_id, status, persona_access_allowed, created_at, updated_at) "
            "VALUES ('sp_solo', 'bk_priv', 'solo', NULL, 'active', 0, ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO reading_recommendations (id, book_id, title, from_kind, from_id, to_kind, to_id, status, created_at, updated_at) "
            "VALUES ('rec_1', 'bk_priv', '私密日记', 'user', 'owner', 'persona', 'p_a', 'pending', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO reading_books (id, title, format, source_sha256, current_version_id, import_status, visibility, created_at, updated_at) "
            "VALUES ('bk_pub', '雪国', 'txt', 'sha2', 'v_pub', 'ready', 'shared', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO reading_spaces (id, book_id, space_kind, persona_id, status, persona_access_allowed, created_at, updated_at) "
            "VALUES ('sp_a', 'bk_pub', 'coread', 'p_a', 'active', 1, ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO reading_spaces (id, book_id, space_kind, persona_id, status, persona_access_allowed, created_at, updated_at) "
            "VALUES ('sp_b', 'bk_pub', 'coread', 'p_b', 'active', 1, ?, ?)",
            (now, now),
        )
        conn.commit()

        with pytest.raises(Forbidden):
            perms.assert_book_access_for_persona(conn, "bk_priv", "p_a")
        with pytest.raises(Forbidden):
            perms.assert_space_access(conn, "sp_solo", perms.persona_reader("p_a"))

        assert perms.assert_space_access(conn, "sp_a", perms.persona_reader("p_a"))["space_id"] == "sp_a"
        with pytest.raises(Forbidden):
            perms.assert_space_access(conn, "sp_b", perms.persona_reader("p_a"))
        with pytest.raises(Forbidden):
            perms.assert_space_access(conn, "sp_a", perms.persona_reader("p_b"))

        private_hl = {"deleted_at": None, "visibility": "private", "author_kind": "user", "author_id": "owner"}
        space_hl = {"deleted_at": None, "visibility": "space", "author_kind": "user", "author_id": "owner"}
        assert perms.can_view_highlight(private_hl, perms.owner_reader("owner")) is True
        assert perms.can_view_highlight(private_hl, perms.persona_reader("p_a")) is False
        assert perms.can_view_highlight(space_hl, perms.persona_reader("p_a")) is True

        conn.execute("UPDATE reading_spaces SET status='revoked', persona_access_allowed=0 WHERE id='sp_a'")
        conn.commit()
        with pytest.raises(Forbidden):
            perms.assert_space_access(conn, "sp_a", perms.persona_reader("p_a"))

        conn.execute("UPDATE reading_books SET deleted_at=? WHERE id='bk_pub'", (now,))
        conn.commit()
        with pytest.raises(Forbidden):
            perms.assert_space_access(conn, "sp_b", perms.persona_reader("p_b"))
        with pytest.raises(Forbidden):
            perms.assert_space_access(conn, "sp_b", perms.owner_reader("owner"))
        assert perms.assert_space_access(conn, "sp_b", perms.owner_reader("owner"), allow_trashed_owner=True)["book_id"] == "bk_pub"


def test_relocate_progress_for_new_version_and_conservative_drop():
    old_paras = [
        {"para_index": 0, "chapter_index": 0, "text": "旧序言：将被删掉的独有段落。"},
        {"para_index": 1, "chapter_index": 0, "text": "第一章开头：夜雾沿铁轨铺开。"},
        {"para_index": 2, "chapter_index": 1, "text": "第二章正文：列车🚂准点停在站台旁，黄铜灯影摇晃。"},
        {"para_index": 3, "chapter_index": 1, "text": "未读段：后面藏着关键谜底。"},
    ]
    new_paras = [
        {"para_index": 0, "chapter_index": 0, "text": "新增导读 A。"},
        {"para_index": 1, "chapter_index": 0, "text": "新增导读 B。"},
        {"para_index": 2, "chapter_index": 1, "text": "第一章开头：夜雾沿铁轨铺开。"},
        {"para_index": 3, "chapter_index": 2, "text": "第二章正文：列车🚂准点停在站台旁，黄铜灯影摇晃。"},
        {"para_index": 4, "chapter_index": 2, "text": "未读段：后面藏着关键谜底。"},
    ]
    prog = {
        "chapter_index": 1,
        "para_index": 2,
        "char_offset": 6,
        "quote_preview": "列车🚂准点停在站台旁，黄铜灯影摇晃。",
        "prefix_context": "第二章正文：",
        "suffix_context": "",
        "read_ranges_json": "[[0, 1], [2, 2]]",
    }
    res = anchors.relocate_progress_for_new_version(old_paras, new_paras, prog)
    assert res["status"] == "relocated"
    assert res["chapter_index"] == 2
    assert res["para_index"] == 3
    assert res["char_offset"] == 6
    # 旧段 0 被删除，保守丢弃；旧段 1->2，旧段 2->3；绝不补入未读段 4
    assert res["read_ranges"] == [[2, 3]]
    assert res["dropped_read_paras"] == 1
    assert res["furthest_para_index"] == 3

    # 无法匹配当前位置 -> unmatched，保留原 quote_preview
    unmatched = anchors.relocate_progress_for_new_version(
        old_paras,
        [{"para_index": 0, "chapter_index": 0, "text": "完全重写的新文本。"}],
        prog,
    )
    assert unmatched["status"] == "unmatched"
    assert unmatched["quote_preview"].startswith("列车🚂")
    assert unmatched["read_ranges"] == []


def test_compute_persona_readable_boundary(tmp_path: Path):
    db_file = tmp_path / "boundary.db"
    init_db(db_file)
    now = utcnow_iso()
    with closing(connect(db_file)) as conn:
        conn.execute("INSERT INTO daily_personas (id, label, created_at, updated_at) VALUES ('p_a', '鸯青', ?, ?)", (now, now))
        conn.execute(
            "INSERT INTO reading_books (id, title, format, source_sha256, current_version_id, import_status, visibility, created_at, updated_at) "
            "VALUES ('bk_1', '测试书', 'txt', 's', 'v_1', 'ready', 'shared', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO reading_spaces (id, book_id, space_kind, persona_id, status, persona_access_allowed, boundary_mode, allow_ahead, created_at, updated_at) "
            "VALUES ('sp_1', 'bk_1', 'coread', 'p_a', 'active', 1, 'accompany', 0, ?, ?)",
            (now, now),
        )
        conn.execute("INSERT INTO reading_book_versions (id, book_id, version_number, source_sha256, created_at) VALUES ('v_1', 'bk_1', 1, 's', ?)", (now,))
        conn.commit()

        # 尚无已读记录 -> 空边界
        b0 = perms.compute_persona_readable_boundary(conn, "sp_1", "p_a")
        assert b0["unrestricted"] is False
        assert b0["allowed_ranges"] == []

        # 用户跳到第 10 段但只实际读过 [0, 2]
        conn.execute(
            "INSERT INTO reading_progress (id, space_id, book_id, version_id, reader_kind, reader_id, chapter_index, para_index, read_ranges_json, read_spans_json, anchor_status, revision, updated_at) "
            "VALUES ('pr_1', 'sp_1', 'bk_1', 'v_1', 'user', 'owner', 3, 10, '[[0, 2]]', '[[0, 0, 2, 10]]', 'exact', 1, ?)",
            (now,),
        )
        conn.commit()
        b1 = perms.compute_persona_readable_boundary(conn, "sp_1", "p_a")
        assert b1["allowed_ranges"] == [[0, 2]]

        # 重解析后进度 unmatched -> 保守空边界，防泄密
        conn.execute("UPDATE reading_progress SET anchor_status='unmatched' WHERE id='pr_1'")
        conn.commit()
        b2 = perms.compute_persona_readable_boundary(conn, "sp_1", "p_a")
        assert b2["opened_chapters"] == []
        assert b2["allowed_spans"] == []
