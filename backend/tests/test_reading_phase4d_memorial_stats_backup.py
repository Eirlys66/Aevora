"""列车读书室第四期 D 定向测试：统计分离、共同完成记录、纪念页隔离与来源校验、导出隐私、.zip 备份/冲突预览/恢复校验。"""

from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path

import pytest

from app.config import Settings
from app.db import connect, init_db, tx
from app.errors import Forbidden, InvalidRequest
from app.services import (
    reading_door,
    reading_export_backup,
    reading_highlights,
    reading_import,
    reading_invitations,
    reading_journal,
    reading_memorial,
    reading_organizer,
    reading_permissions,
    reading_reader,
    reading_spaces,
    reading_stats,
    reading_threads,
    reading_tools,
)


def _settings(tmp_path: Path, db_name: str = "app.db") -> Settings:
    db_path = tmp_path / db_name
    s = Settings(
        root=tmp_path,
        db_path=db_path,
        projects_dir=tmp_path / "projects",
        artifacts_dir=tmp_path / "artifacts",
        daily_media_dir=tmp_path / "media",
        owner_id="owner",
        owner_display_name="旅人",
        owner_timezone="Asia/Shanghai",
        api_host="127.0.0.1",
        api_port=0,
        worker_id="w-4d",
        frontend_dist=tmp_path / "dist",
        debug=False,
        api_token="tok-4d",
        max_upload_bytes=25 * 1024 * 1024,
        daily_media_max_request_bytes=40 * 1024 * 1024,
        daily_media_image_estimated_tokens=1024,
        reading_data_dir=tmp_path / ("reading_" + db_name.replace(".", "_")),
    )
    init_db(db_path)
    with closing(connect(db_path)) as conn, tx(conn):
        for pid, label in [("p_soren", "鸯青"), ("p_lin", "林野")]:
            conn.execute(
                "INSERT INTO daily_personas (id, label, ai_persona, created_at, updated_at) "
                "VALUES (?, ?, 'test', '2026-12-27T00:00:00Z', '2026-12-27T00:00:00Z')",
                (pid, label),
            )
    return s


def _import_book(s: Settings, title: str, text: str, author: str = "旅途作者") -> str:
    res = reading_import.import_book(s, filename=f"{title}.txt", raw=text.encode("utf-8"), title=title, author=author)
    return str(res["book"]["id"] if "book" in res else res["id"])


def test_stats_separate_human_persona_and_background_organize(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    book_id = _import_book(s, "统计验证书", "第一章 夜车\n\n窗外有远山的剪影与星光。")
    sp_id = reading_spaces.invite_persona_space(s, book_id, "p_soren")["id"]
    owner = reading_permissions.owner_reader("owner")
    persona = reading_permissions.persona_reader("p_soren")
    reading_permissions.record_chapter_opened(s, sp_id, 0, owner)

    # 人类阅读时长
    reading_stats.record_reading_activity(
        s, sp_id, actor_kind="user", actor_id="owner",
        engagement_kind="deep_read", active_seconds=420, chapter_index=0,
    )
    # 人格调用 reading_get_context (skimmed) 与 reading_read_range (deep_read)
    reading_tools.execute_tool(s, "p_soren", "reading_get_context", {"space_id": sp_id})
    reading_tools.execute_tool(s, "p_soren", "reading_read_range", {"space_id": sp_id, "chapter_index": 0})

    # 后台整理记录 (organized) —— 绝不计入共同阅读
    with closing(connect(s.db_path)) as conn, tx(conn):
        vr = conn.execute("SELECT current_version_id FROM reading_books WHERE id = ?", (book_id,)).fetchone()[0]
        reading_organizer.record_engagement(
            conn, space_id=sp_id, book_id=book_id, version_id=vr, round_number=1,
            actor_kind="system", actor_id="organizer", engagement_kind="organized",
            chapter_index=0, target_kind="chapter_summary", target_id="sum_1",
        )

    stats = reading_tools.execute_tool(s, "p_soren", "reading_get_stats", {"space_id": sp_id})
    assert stats["human"]["active_seconds_total"] == 420
    assert stats["human"]["deep_read_chapters"] == 1
    assert stats["persona"]["skimmed_count"] == 1
    assert stats["persona"]["deep_read_sessions"] == 1
    assert stats["persona"]["deep_read_chars"] > 0
    assert stats["background_organize"]["organized_records_count"] == 1
    assert stats["background_organize"]["counted_as_joint_reading"] is False
    assert len(stats["calendar_days"]) == 1
    assert stats["calendar_days"][0]["is_joint_day"] is True

    # 跨人格与关门锁校验
    with pytest.raises(Forbidden):
        reading_stats.get_reading_stats(s, persona_id="p_lin", viewer_reader=persona)
    reading_door.set_manual_lock(s, reason="测试关门")
    with pytest.raises(Forbidden):
        reading_tools.execute_tool(s, "p_soren", "reading_get_stats", {})


def test_joint_completion_and_memorial_page_lifecycle(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    b1 = _import_book(s, "第一本共读书", "第一章 相逢\n\n第一句在站台响起。")
    b2 = _import_book(s, "第二本共读书", "第一章 远行\n\n铁轨向海边延伸。")
    sp1 = reading_spaces.invite_persona_space(s, b1, "p_soren")["id"]
    sp2 = reading_spaces.invite_persona_space(s, b2, "p_soren")["id"]
    owner = reading_permissions.owner_reader("owner")
    persona = reading_permissions.persona_reader("p_soren")

    # 仅用户完成第一本，不算共同读完
    c1_u = reading_stats.mark_reader_completed(s, sp1, owner, evidence_note="我先合上书了")
    assert c1_u["joint_completed"] is False
    assert reading_memorial.list_books_we_read(s, persona_id="p_soren", viewer_reader=owner)["joint_completed_count"] == 0

    # 双方完成第一本后才计入共同读完与「第一本共同读完的书」
    c1_p = reading_stats.mark_reader_completed(s, sp1, persona, evidence_note="我也读完啦")
    assert c1_p["joint_completed"] is True
    assert c1_p["joint_completed_at"]

    # 第二本也共同读完，验证第一本标记准确
    reading_stats.mark_reader_completed(s, sp2, owner)
    reading_stats.mark_reader_completed(s, sp2, persona)
    listed = reading_memorial.list_books_we_read(s, persona_id="p_soren", viewer_reader=owner)
    assert listed["joint_completed_count"] == 2
    by_sp = {b["space_id"]: b for b in listed["books"]}
    assert by_sp[sp1]["is_first_joint_book"] is True
    assert by_sp[sp2]["is_first_joint_book"] is False

    # 添加纪念条目（关联划线来源），然后隐藏、恢复、删除来源后验证降级提示
    reading_permissions.record_chapter_opened(s, sp1, 0, owner)
    ch = reading_reader.get_chapter(s, sp1, 0, owner)
    p0 = ch["paragraphs"][0]
    hl = reading_highlights.create_highlight(
        s, sp1, owner, {
            "start_para_index": p0["para_index"], "start_char_offset": 0,
            "end_para_index": p0["para_index"], "end_char_offset": min(4, len(p0["text"])),
            "visibility": "space", "note_text": "喜欢这句",
        },
    )
    item = reading_memorial.add_memorial_item(s, sp1, owner, {
        "kind": "favorite_quote", "title": "开篇", "body": "第一句很温柔",
        "source_kind": "highlight", "source_id": hl["id"], "anchor_para_index": p0["para_index"],
    })
    assert item["source_valid"] is True

    reading_memorial.set_memorial_item_hidden(s, item["id"], True)
    assert reading_memorial.get_memorial_page(s, sp1, owner, include_hidden=False)["items"] == []
    assert len(reading_memorial.get_memorial_page(s, sp1, owner, include_hidden=True)["items"]) == 1

    reading_highlights.delete_highlight(s, hl["id"], owner)
    page_after_del = reading_memorial.get_memorial_page(s, sp1, owner, include_hidden=True)
    assert page_after_del["items"][0]["source_valid"] is False
    assert "删除" in page_after_del["items"][0]["source_unavailable_reason"]

    # 跨人格访问纪念页拒绝
    with pytest.raises(Forbidden):
        reading_memorial.get_memorial_page(s, sp1, reading_permissions.persona_reader("p_lin"))


def test_export_privacy_and_portable_backup_restore_roundtrip(tmp_path: Path) -> None:
    s1 = _settings(tmp_path, "src.db")
    b_id = _import_book(s1, "备份旅程书", "第一章 车票\n\n这句在备份恢复后必须依然能精准定位。", author="沈行")
    sp_id = reading_spaces.invite_persona_space(s1, b_id, "p_soren")["id"]
    owner = reading_permissions.owner_reader("owner")
    persona = reading_permissions.persona_reader("p_soren")
    reading_permissions.record_chapter_opened(s1, sp_id, 0, owner)
    ch = reading_reader.get_chapter(s1, sp_id, 0, owner)
    p0 = ch["paragraphs"][0]

    # 共享划线 + 用户私人划线 + 人格私人划线
    reading_highlights.create_highlight(
        s1, sp_id, owner, {
            "start_para_index": p0["para_index"], "start_char_offset": 0,
            "end_para_index": p0["para_index"], "end_char_offset": 6,
            "visibility": "space", "note_text": "共享批注_SHARED",
        },
    )
    reading_highlights.create_highlight(
        s1, sp_id, owner, {
            "start_para_index": p0["para_index"], "start_char_offset": 0,
            "end_para_index": p0["para_index"], "end_char_offset": 4,
            "visibility": "private", "note_text": "用户私密_USERPRIV",
        },
    )
    reading_highlights.create_highlight(
        s1, sp_id, persona, {
            "start_para_index": p0["para_index"], "start_char_offset": 0,
            "end_para_index": p0["para_index"], "end_char_offset": 4,
            "visibility": "private", "note_text": "人格私密_PERSONAPRIV",
        },
    )
    reading_journal.create_journal(s1, sp_id, owner, {"title": "公开手记", "body": "共享内容", "visibility": "space"})

    # 同书两轮双向邀请历史
    inv1 = reading_invitations.send_invitation(
        s1, book_id=b_id, persona_id="p_soren", sender_kind="user", sender_id="owner",
        invitation_text="第一封邀请", post_to_chat=False,
    )
    reading_invitations.respond_invitation(s1, inv1["id"], actor_kind="persona", actor_id="p_soren", action="later", note="改天读")
    inv2 = reading_invitations.send_invitation(
        s1, book_id=b_id, persona_id="p_soren", sender_kind="persona", sender_id="p_soren",
        invitation_text="第二封反邀", post_to_chat=False,
    )
    reading_invitations.respond_invitation(s1, inv2["id"], actor_kind="user", actor_id="owner", action="accepted", note="好呀")
    reading_memorial.add_memorial_item(s1, sp_id, owner, {"kind": "one_liner", "body": "留作纪念"})

    # 1. 默认导出不含私密划线；显式 include_private=True 仅含用户本人私密划线，绝不含人格私密划线
    exp_pub = reading_export_backup.export_reading_data(s1, space_id=sp_id, fmt="json", include_private=False)
    pub_dump = json.dumps(exp_pub["data"], ensure_ascii=False)
    assert "共享批注_SHARED" in pub_dump
    assert "用户私密_USERPRIV" not in pub_dump
    assert "人格私密_PERSONAPRIV" not in pub_dump

    exp_priv = reading_export_backup.export_reading_data(s1, space_id=sp_id, fmt="markdown", include_private=True)
    assert "共享批注_SHARED" in exp_priv["content"]
    assert "用户私密_USERPRIV" in exp_priv["content"]
    assert "人格私密_PERSONAPRIV" not in exp_priv["content"]

    # 2. 创建便携 .zip 备份并恢复到全新隔离库
    bundle, manifest = reading_export_backup.create_reading_backup_bundle(s1)
    assert manifest["table_counts"]["reading_invitations"] == 2
    assert len(manifest["files"]) >= 1

    s2 = _settings(tmp_path, "dst.db")
    preview = reading_export_backup.preview_reading_backup_restore(s2, bundle)
    assert preview["valid"] is True
    assert preview["modified_database"] is False
    assert preview["conflicts"]["existing_books"] == []

    # 未 confirm 必须拒绝
    with pytest.raises(InvalidRequest):
        reading_export_backup.restore_reading_backup_bundle(s2, bundle, confirm=False)

    restored = reading_export_backup.restore_reading_backup_bundle(s2, bundle, confirm=True)
    assert restored["restored"] is True
    assert restored["restored_files"] >= 1
    assert restored["anchor_check"]["highlights_total"] == 3
    assert restored["anchor_check"]["highlights_verified"] == 3

    # 恢复后再次预览能准确识别冲突
    preview2 = reading_export_backup.preview_reading_backup_restore(s2, bundle)
    assert b_id in preview2["conflicts"]["existing_books"]

    # 恢复后的两轮双向邀请依然独立完好
    det = reading_invitations.get_invitation_detail(s2, inv2["id"], persona_id="p_soren")
    assert len(det["book_history"]) == 2
    assert {h["id"] for h in det["book_history"]} == {inv1["id"], inv2["id"]}


def test_p4d01_export_filters_private_replies_and_renders_full_markdown(tmp_path: Path) -> None:
    s = _settings(tmp_path, "p4d01.db")
    b_id = _import_book(s, "导出完整书", "第一章 车窗\n\n雨点敲在玻璃上，灯光轻轻晃动。")
    sp_id = reading_spaces.invite_persona_space(s, b_id, "p_soren")["id"]
    owner = reading_permissions.owner_reader("owner")
    persona = reading_permissions.persona_reader("p_soren")
    reading_permissions.record_chapter_opened(s, sp_id, 0, owner)
    ch = reading_reader.get_chapter(s, sp_id, 0, owner)
    p0 = ch["paragraphs"][0]

    hl = reading_highlights.create_highlight(
        s, sp_id, owner, {
            "start_para_index": p0["para_index"], "start_char_offset": 0,
            "end_para_index": p0["para_index"], "end_char_offset": 6,
            "visibility": "space", "note_text": "开篇划线",
        },
    )
    # 公开回复 + 用户私密回复（底层预留）+ 人格私密回复（底层预留）
    with closing(connect(s.db_path)) as conn, tx(conn):
        for aid, ak, aid_v, body, vis in [
            ("ann_pub", "persona", "p_soren", "REPLY_PUBLIC_OK", "space"),
            ("ann_upriv", "user", "owner", "REPLY_USER_PRIVATE", "private"),
            ("ann_ppriv", "persona", "p_soren", "REPLY_PERSONA_SECRET", "private"),
        ]:
            conn.execute(
                "INSERT INTO reading_annotations "
                "(id, highlight_id, space_id, book_id, round_number, author_kind, author_id, body, "
                " interaction_mode, visibility, reply_state, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 1, ?, ?, ?, 'note', ?, 'none', '2026-12-27T01:00:00Z', '2026-12-27T01:00:00Z')",
                (aid, hl["id"], sp_id, b_id, ak, aid_v, body, vis),
            )

    inv = reading_invitations.send_invitation(
        s, book_id=b_id, persona_id="p_soren", sender_kind="user", sender_id="owner",
        invitation_text="今晚一起看第一章", post_to_chat=False,
    )
    reading_invitations.respond_invitation(
        s, inv["id"], actor_kind="persona", actor_id="p_soren", action="later", note="稍后车厢安静了来读",
    )
    reading_stats.record_reading_activity(
        s, sp_id, actor_kind="user", actor_id="owner", engagement_kind="deep_read", active_seconds=180, chapter_index=0,
    )

    exp_default = reading_export_backup.export_reading_data(s, space_id=sp_id, persona_id="p_soren", fmt="markdown", include_private=False)
    md_default = exp_default["content"]
    assert "REPLY_PUBLIC_OK" in md_default
    assert "REPLY_USER_PRIVATE" not in md_default
    assert "REPLY_PERSONA_SECRET" not in md_default
    assert "稍后车厢安静了来读" in md_default
    assert "## 阅读记录与统计" in md_default
    assert "180 秒" in md_default

    exp_priv = reading_export_backup.export_reading_data(s, space_id=sp_id, persona_id="p_soren", fmt="markdown", include_private=True)
    md_priv = exp_priv["content"]
    assert "REPLY_PUBLIC_OK" in md_priv
    assert "REPLY_USER_PRIVATE" in md_priv
    assert "REPLY_PERSONA_SECRET" not in md_priv


def test_p4d03_persona_tool_completion_and_reread_preserves_first_joint_book(tmp_path: Path) -> None:
    s = _settings(tmp_path, "p4d03.db")
    b1 = _import_book(s, "重读第一本", "第一章 起程\n\n第一本书的最后一页。")
    b2 = _import_book(s, "后来第二本", "第一章 驿站\n\n第二本书也很安静。")
    sp1 = reading_spaces.invite_persona_space(s, b1, "p_soren")["id"]
    sp2 = reading_spaces.invite_persona_space(s, b2, "p_soren")["id"]
    owner = reading_permissions.owner_reader("owner")
    reading_permissions.record_chapter_opened(s, sp1, 0, owner)
    reading_permissions.record_chapter_opened(s, sp2, 0, owner)

    inv1 = reading_invitations.send_invitation(
        s, book_id=b1, persona_id="p_soren", sender_kind="user", sender_id="owner",
        invitation_text="先读这本", post_to_chat=False,
    )
    with closing(connect(s.db_path)) as conn, tx(conn):
        conn.execute("UPDATE reading_invitations SET space_id = ? WHERE id = ?", (sp1, inv1["id"]))

    # 人格通过现有 reading_update_progress 工具自主确认读完（非直接预填完成记录）
    prog_res = reading_tools.execute_tool(
        s, "p_soren", "reading_update_progress",
        {
            "space_id": sp1, "chapter_index": 0, "para_index": 0,
            "mark_round_completed": True, "completion_note": "这一轮读完了",
        },
    )
    assert prog_res["completion"]["persona_completed_at"]
    assert prog_res["completion"]["joint_completed"] is False

    reading_stats.mark_reader_completed(s, sp1, owner, evidence_note="我也读完第一轮")
    # 第二本稍后双方共同读完
    reading_tools.execute_tool(
        s, "p_soren", "reading_update_progress",
        {"space_id": sp2, "chapter_index": 0, "para_index": 0, "mark_round_completed": True},
    )
    reading_stats.mark_reader_completed(s, sp2, owner)

    # 第一本开启第 2 轮重读：绝不能抹去历史首次共同完成事实或让第二本抢占「第一本」
    reading_journal.start_reread_round(s, sp1, owner, confirm=True)

    stats = reading_stats.get_reading_stats(s, persona_id="p_soren", viewer_reader=owner)
    with closing(connect(s.db_path)) as conn:
        queries: list[str] = []
        conn.set_trace_callback(queries.append)
        batch = reading_stats.reading_stats_conn(conn, persona_id="p_soren", viewer_reader=owner)
    assert batch["completed_books"] == stats["completed_books"]
    assert sum("reading_completion_records" in query for query in queries) == 1
    by_sp_stats = {b["space_id"]: b for b in stats["completed_books"]}
    assert sp1 in by_sp_stats
    assert by_sp_stats[sp1]["is_first_joint_book"] is True
    assert by_sp_stats[sp1]["current_round"] == 2
    assert by_sp_stats[sp1]["current_round_joint_completed"] is False
    assert by_sp_stats[sp2]["is_first_joint_book"] is False

    listed = reading_memorial.list_books_we_read(s, persona_id="p_soren", viewer_reader=owner)
    by_sp_mem = {b["space_id"]: b for b in listed["books"]}
    assert by_sp_mem[sp1]["is_first_joint_book"] is True
    assert by_sp_mem[sp1]["joint_completed"] is True
    assert by_sp_mem[sp2]["is_first_joint_book"] is False

    page1 = reading_memorial.get_memorial_page(s, sp1, owner)
    assert page1["is_first_joint_book"] is True
    assert page1["completion"]["joint_completed"] is True
    assert page1["completion"]["current_round"] == 2
    assert page1["completion"]["current_round_joint_completed"] is False

    inv_det = reading_invitations.get_invitation_detail(s, inv1["id"], persona_id="p_soren")
    assert inv_det["book_completed"] is True


def test_p4d05_backup_missing_persona_file_failure_and_cross_para_restore(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    s1 = _settings(tmp_path, "p4d05_src.db")
    b_id = _import_book(
        s1, "跨段恢复测试",
        "第一章 站台\n\n第一段包含表情🚂与中文句子结尾。\n\n第二段延续上一句的回声🌅在这里结束。",
    )
    sp_id = reading_spaces.invite_persona_space(s1, b_id, "p_soren")["id"]
    owner = reading_permissions.owner_reader("owner")
    reading_permissions.record_chapter_opened(s1, sp_id, 0, owner)
    ch = reading_reader.get_chapter(s1, sp_id, 0, owner)
    p0, p1 = ch["paragraphs"][0], ch["paragraphs"][1]
    hl = reading_highlights.create_highlight(
        s1, sp_id, owner, {
            "start_para_index": p0["para_index"], "start_char_offset": 4,
            "end_para_index": p1["para_index"], "end_char_offset": 8,
            "visibility": "space", "note_text": "跨段表情划线",
        },
    )
    expected_quote = hl["quote_text"]
    assert "\n" in expected_quote

    bundle, manifest = reading_export_backup.create_reading_backup_bundle(s1)
    assert len(manifest["files"]) >= 1

    # 1) 目标库缺少人格：恢复必须在写入前干净拒绝，零落库、零写入文件
    s_missing = _settings(tmp_path, "p4d05_missing.db")
    with closing(connect(s_missing.db_path)) as conn, tx(conn):
        conn.execute("DELETE FROM daily_personas WHERE id = 'p_soren'")
    prev_m = reading_export_backup.preview_reading_backup_restore(s_missing, bundle)
    assert "p_soren" in prev_m["conflicts"]["missing_personas"]
    with pytest.raises(InvalidRequest, match="缺少对应人格"):
        reading_export_backup.restore_reading_backup_bundle(s_missing, bundle, confirm=True)
    with closing(connect(s_missing.db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM reading_books").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM reading_spaces").fetchone()[0] == 0
    assert not list(s_missing.reading_data_dir.rglob("*")) if s_missing.reading_data_dir.exists() else True

    # 2) 文件写入中途失败：回滚已写文件，数据库零落库
    s_io = _settings(tmp_path, "p4d05_io.db")
    # 制造第二份文件确保能验证“第一份成功、第二份失败”的回滚
    extra_file = s1.reading_data_dir / "extra_test_asset.bin"
    extra_file.write_bytes(b"extra-asset")
    bundle2, _ = reading_export_backup.create_reading_backup_bundle(s1)
    import os
    orig_replace = os.replace
    calls = {"n": 0}

    def failing_replace(src, dst) -> None:
        if str(s_io.reading_data_dir) in str(dst):
            calls["n"] += 1
            if calls["n"] >= 2:
                raise OSError("disk full simulated")
        return orig_replace(src, dst)

    monkeypatch.setattr(os, "replace", failing_replace)
    with pytest.raises(OSError, match="disk full simulated"):
        reading_export_backup.restore_reading_backup_bundle(s_io, bundle2, confirm=True)
    monkeypatch.setattr(os, "replace", orig_replace)
    with closing(connect(s_io.db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM reading_books").fetchone()[0] == 0
    leftover_files = [p for p in s_io.reading_data_dir.rglob("*") if p.is_file()] if s_io.reading_data_dir.exists() else []
    assert leftover_files == []

    # 3) 正常恢复：跨段中文/表情划线精确逐字校验 + 恢复后真实查询可回到原句
    s_ok = _settings(tmp_path, "p4d05_ok.db")
    restored = reading_export_backup.restore_reading_backup_bundle(s_ok, bundle, confirm=True)
    assert restored["anchor_check"]["highlights_total"] == 1
    assert restored["anchor_check"]["highlights_verified"] == 1
    assert restored["anchor_check"]["mismatched_ids"] == []
    hl_after = reading_highlights.list_highlights(s_ok, sp_id, owner)
    assert len(hl_after) == 1
    assert hl_after[0]["quote_text"] == expected_quote
    assert hl_after[0]["start_para_index"] == p0["para_index"]
    assert hl_after[0]["end_para_index"] == p1["para_index"]


def test_p4d06_memorial_source_validation_and_persona_voluntary_tool(tmp_path: Path) -> None:
    s = _settings(tmp_path, "p4d06.db")
    b1 = _import_book(s, "纪念来源甲", "第一章 星光\n\n第一句可以作为共享来源。\n\n第二章 未开\n\n第二章尚未开放。")
    b2 = _import_book(s, "纪念来源乙", "第一章 别处\n\n另一本书的划线。")
    sp1 = reading_spaces.invite_persona_space(s, b1, "p_soren")["id"]
    sp2 = reading_spaces.invite_persona_space(s, b2, "p_soren")["id"]
    owner = reading_permissions.owner_reader("owner")
    persona = reading_permissions.persona_reader("p_soren")

    reading_permissions.record_chapter_opened(s, sp1, 0, owner)
    reading_permissions.record_chapter_opened(s, sp2, 0, owner)
    p0 = reading_reader.get_chapter(s, sp1, 0, owner)["paragraphs"][0]
    p_b2 = reading_reader.get_chapter(s, sp2, 0, owner)["paragraphs"][0]

    hl_shared = reading_highlights.create_highlight(
        s, sp1, owner, {
            "start_para_index": p0["para_index"], "start_char_offset": 0,
            "end_para_index": p0["para_index"], "end_char_offset": 5,
            "visibility": "space", "note_text": "共享摘抄",
        },
    )
    hl_user_priv = reading_highlights.create_highlight(
        s, sp1, owner, {
            "start_para_index": p0["para_index"], "start_char_offset": 0,
            "end_para_index": p0["para_index"], "end_char_offset": 3,
            "visibility": "private", "note_text": "我的私密划线",
        },
    )
    hl_other_space = reading_highlights.create_highlight(
        s, sp2, owner, {
            "start_para_index": p_b2["para_index"], "start_char_offset": 0,
            "end_para_index": p_b2["para_index"], "end_char_offset": 4,
            "visibility": "space",
        },
    )
    hl_del = reading_highlights.create_highlight(
        s, sp1, owner, {
            "start_para_index": p0["para_index"], "start_char_offset": 1,
            "end_para_index": p0["para_index"], "end_char_offset": 4,
            "visibility": "space",
        },
    )
    reading_highlights.delete_highlight(s, hl_del["id"], owner)

    # 来源校验：跨空间 / 已删除 / 他人私密 均被拒绝
    with pytest.raises(InvalidRequest):
        reading_memorial.add_memorial_item(s, sp1, owner, {"kind": "one_liner", "body": "x", "source_kind": "highlight", "source_id": hl_other_space["id"]})
    with pytest.raises(InvalidRequest):
        reading_memorial.add_memorial_item(s, sp1, owner, {"kind": "one_liner", "body": "x", "source_kind": "highlight", "source_id": hl_del["id"]})
    with pytest.raises(Forbidden):
        reading_memorial.add_memorial_item(s, sp1, persona, {"kind": "one_liner", "body": "x", "source_kind": "highlight", "source_id": hl_user_priv["id"]})

    # 用户可选来源接口只返回当前空间合法来源
    srcs = reading_memorial.list_memorial_sources(s, sp1, owner)
    hl_src_ids = {x["source_id"] for x in srcs["highlights"]}
    assert hl_shared["id"] in hl_src_ids
    assert hl_user_priv["id"] in hl_src_ids
    assert hl_other_space["id"] not in hl_src_ids
    assert hl_del["id"] not in hl_src_ids

    # 人格通过工具自愿留下署名纪念条目（自由填写 + 关联共享划线）
    t1 = reading_tools.execute_tool(
        s, "p_soren", "reading_add_memorial_item",
        {"space_id": sp1, "kind": "one_liner", "title": "夜车寄语", "body": "我也喜欢这句的安静"},
    )
    assert t1["item"]["author_kind"] == "persona"
    assert t1["item"]["source_valid"] is False

    t2 = reading_tools.execute_tool(
        s, "p_soren", "reading_add_memorial_item",
        {"space_id": sp1, "kind": "favorite_quote", "body": "记下这一句", "source_kind": "highlight", "source_id": hl_shared["id"]},
    )
    assert t2["item"]["author_kind"] == "persona"
    assert t2["item"]["source_valid"] is True
    assert t2["item"]["anchor_para_index"] == p0["para_index"]

    # 关门锁生效
    reading_door.set_manual_lock(s, reason="关门测试")
    with pytest.raises(Forbidden):
        reading_tools.execute_tool(s, "p_soren", "reading_add_memorial_item", {"space_id": sp1, "kind": "one_liner", "body": "关门时不应写入"})


def test_p4d05a_chat_posted_invitations_restore_with_and_without_conversations(tmp_path: Path) -> None:
    s_src = _settings(tmp_path, "p4d05a_src.db")
    b_id = _import_book(s_src, "聊天邀请恢复书", "第一章 车票\n\n这封邀请真实发到了聊天里。")
    # 双向真实发卡：用户寄给伙伴 + 伙伴寄给用户，均 post_to_chat=True
    inv_u = reading_invitations.send_invitation(
        s_src, book_id=b_id, persona_id="p_soren", sender_kind="user", sender_id="owner",
        invitation_text="用户真实发卡邀请", post_to_chat=True,
    )
    assert inv_u["conversation_id"] and inv_u["chat_message_id"]
    reading_invitations.respond_invitation(
        s_src, inv_u["id"], actor_kind="persona", actor_id="p_soren", action="later", note="稍后一起看",
    )

    inv_p = reading_invitations.send_invitation(
        s_src, book_id=b_id, persona_id="p_soren", sender_kind="persona", sender_id="p_soren",
        invitation_text="伙伴真实发卡邀请", post_to_chat=True,
    )
    assert inv_p["conversation_id"] and inv_p["chat_message_id"]
    reading_invitations.respond_invitation(
        s_src, inv_p["id"], actor_kind="user", actor_id="owner", action="declined", note="今天先歇一下",
    )

    bundle, _manifest = reading_export_backup.create_reading_backup_bundle(s_src)

    # A) 新库有相同人格，但没有原聊天会话：应平滑解除失效会话引用并完整保留两封邀请与回应
    s_no_chat = _settings(tmp_path, "p4d05a_nochat.db")
    prev = reading_export_backup.preview_reading_backup_restore(s_no_chat, bundle)
    assert len(prev["conflicts"]["missing_conversations"]) >= 1
    res_no_chat = reading_export_backup.restore_reading_backup_bundle(s_no_chat, bundle, confirm=True)
    assert res_no_chat["restored"] is True
    assert res_no_chat["detached_chat_invitations"] == 2
    replay = reading_export_backup.restore_reading_backup_bundle(s_no_chat, bundle, confirm=True)
    assert replay["detached_chat_invitations"] == replay["restored_files"] == 0
    assert not any(replay["inserted_counts"].values())

    det_u = reading_invitations.get_invitation_detail(s_no_chat, inv_u["id"], persona_id="p_soren")
    det_p = reading_invitations.get_invitation_detail(s_no_chat, inv_p["id"], persona_id="p_soren")
    assert det_u["invitation"]["status"] == "later"
    assert det_u["invitation"]["chat_link_valid"] is False
    assert "原聊天会话" in det_u["invitation"]["chat_link_reason"]
    assert any(ev["note"] == "稍后一起看" for ev in det_u["invitation"]["events"])
    assert det_p["invitation"]["status"] == "declined"
    assert det_p["invitation"]["chat_link_valid"] is False
    assert any(ev["note"] == "今天先歇一下" for ev in det_p["invitation"]["events"])

    # B) 目标库保留原聊天会话与消息（模拟同环境恢复读书室数据）：恢复后保持 chat_link_valid=True 可正常回跳
    with closing(connect(s_src.db_path)) as c, tx(c):
        for tbl in reversed(reading_export_backup.BACKUP_TABLES):
            c.execute(f"DELETE FROM {tbl}")
    res_with_chat = reading_export_backup.restore_reading_backup_bundle(s_src, bundle, confirm=True)
    assert res_with_chat["detached_chat_invitations"] == 0
    det_u_ok = reading_invitations.get_invitation_detail(s_src, inv_u["id"], persona_id="p_soren")
    det_p_ok = reading_invitations.get_invitation_detail(s_src, inv_p["id"], persona_id="p_soren")
    assert det_u_ok["invitation"]["chat_link_valid"] is True
    assert det_p_ok["invitation"]["chat_link_valid"] is True


def test_p4d05b_atomic_file_restore_retry_and_conflict_detection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import hashlib
    import os

    s_src = _settings(tmp_path, "p4d05b_src.db")
    _import_book(s_src, "原子恢复书", "第一章 晨光\n\n原书资源必须完整一致。")
    bundle, manifest = reading_export_backup.create_reading_backup_bundle(s_src)
    assert len(manifest["files"]) >= 1
    first_rel = manifest["files"][0]["rel_path"]
    first_sha = manifest["files"][0]["sha256"]
    orig_bytes = (s_src.reading_data_dir / first_rel).read_bytes()

    # Case A: 临时文件写入中途 fsync 抛 OSError -> 零残缺文件、零 .tmp、零落库；重试后与原书字节完全一致
    s_retry = _settings(tmp_path, "p4d05b_retry.db")
    real_fsync = os.fsync

    def fail_fsync(_fd: int) -> None:
        raise OSError("simulated power loss during fsync")

    monkeypatch.setattr(os, "fsync", fail_fsync)
    with pytest.raises(OSError, match="simulated power loss"):
        reading_export_backup.restore_reading_backup_bundle(s_retry, bundle, confirm=True)
    monkeypatch.setattr(os, "fsync", real_fsync)

    assert not (s_retry.reading_data_dir / first_rel).exists()
    tmp_leftovers = [p for p in s_retry.reading_data_dir.rglob("*.tmp")] if s_retry.reading_data_dir.exists() else []
    assert tmp_leftovers == []
    with closing(connect(s_retry.db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM reading_books").fetchone()[0] == 0

    retried = reading_export_backup.restore_reading_backup_bundle(s_retry, bundle, confirm=True)
    assert retried["restored"] is True
    restored_bytes = (s_retry.reading_data_dir / first_rel).read_bytes()
    assert restored_bytes == orig_bytes
    assert hashlib.sha256(restored_bytes).hexdigest() == first_sha

    # Case B: 目标路径已存在残缺/不一致文件 -> 明确报冲突、保留原文件、零落库
    s_conflict = _settings(tmp_path, "p4d05b_conflict.db")
    corrupt_dest = s_conflict.reading_data_dir / first_rel
    corrupt_dest.parent.mkdir(parents=True, exist_ok=True)
    corrupt_dest.write_bytes(b"XX")
    with pytest.raises(InvalidRequest, match="内容不一致"):
        reading_export_backup.restore_reading_backup_bundle(s_conflict, bundle, confirm=True)
    assert corrupt_dest.read_bytes() == b"XX"
    with closing(connect(s_conflict.db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM reading_books").fetchone()[0] == 0


def test_private_highlight_and_partner_rechecked_during_reply(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    bid = _import_book(s, "雨天", "第一章 雨天\n\n一滴雨。")
    sp = reading_spaces.invite_persona_space(s, bid, "p_soren")["id"]
    owner = reading_permissions.owner_reader("owner")
    reading_permissions.record_chapter_opened(s, sp, 0, owner)
    hid = reading_highlights.create_highlight(s, sp, owner, {
        "start_para_index": 1, "start_char_offset": 0,
        "end_para_index": 1, "end_char_offset": 2, "visibility": "space",
    })["id"]
    with pytest.raises(Forbidden):
        reading_threads.confirm_send_to_chat(s, hid, owner, persona_id="p_lin")

    def make_private(*_args):
        reading_highlights.update_highlight(s, hid, owner, {"visibility": "private"})
        return {"content": "迟到的答复"}

    with pytest.raises(Forbidden):
        reading_threads.ask_partner_now(s, hid, owner, question="下雨了吗", model_fn=make_private)
    with pytest.raises(Forbidden):
        reading_threads.add_reply(s, hid, owner, body="私密", interaction_mode="leave_for_partner")
    with pytest.raises(Forbidden):
        reading_threads.preview_send_to_chat(s, hid, owner)
    assert reading_threads.list_thread(s, hid, owner)["replies"] == []


def test_backup_requires_original_and_serializes_replays(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    source = _settings(tmp_path, "source.db")
    target = _settings(tmp_path, "target.db")
    _import_book(source, "夜色", "第一章 夜色\n\n车开了。")
    bundle, manifest = reading_export_backup.create_reading_backup_bundle(source)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(reading_export_backup.restore_reading_backup_bundle,
                               target, bundle, confirm=True) for _ in range(2)]
    results = [future.result() for future in futures]
    assert sum(r["restored_files"] for r in results) == 1
    assert sum(r["inserted_counts"]["reading_books"] for r in results) == 1
    rel = manifest["files"][0]["rel_path"]
    assert (target.reading_data_dir / rel).read_bytes() == (source.reading_data_dir / rel).read_bytes()
    (source.reading_data_dir / rel).unlink()
    with pytest.raises(InvalidRequest, match="原书文件"):
        reading_export_backup.create_reading_backup_bundle(source)


def test_question_replay_and_parent_scope(tmp_path: Path) -> None:
    from app.errors import Conflict, NotFound

    s = _settings(tmp_path)
    bid = _import_book(s, "远行", "第一章 远行\n\n车票与站台。")
    sp = reading_spaces.invite_persona_space(s, bid, "p_soren")["id"]
    owner = reading_permissions.owner_reader("owner")
    reading_permissions.record_chapter_opened(s, sp, 0, owner)
    a, b = [
        reading_highlights.create_highlight(s, sp, owner, {
            "start_para_index": 1, "start_char_offset": start,
            "end_para_index": 1, "end_char_offset": start + 2, "visibility": "space",
        })["id"] for start in (0, 3)
    ]
    note = reading_threads.add_reply(s, a, owner, body="车票", idempotency_key="same")
    with pytest.raises(Conflict):
        reading_threads.add_reply(s, b, owner, body="车票", idempotency_key="same")

    def unexpected(*_args):
        pytest.fail("不应再次调用模型")

    with pytest.raises(NotFound):
        reading_threads.ask_partner_now(s, b, owner, question="去哪", parent_id=note["id"], model_fn=unexpected)
    args = dict(question="去哪", parent_id=note["id"], idempotency_key="ask")
    first = reading_threads.ask_partner_now(s, a, owner, **args, model_fn=lambda *_: {"content": "北方"})
    assert reading_threads.ask_partner_now(s, a, owner, **args, model_fn=unexpected) == first
