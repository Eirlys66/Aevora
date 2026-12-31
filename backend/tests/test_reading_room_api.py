"""列车读书室一期端到端 HTTP API 集成测试（隔离 tmp_path）。"""
from __future__ import annotations

import io
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import main
from app.api.deps import settings_dep
from app.clock import utcnow_iso
from app.config import Settings, effective_reading_dir
from app.db import connect, init_db
from test_reading_parser import TINY_PNG, make_sample_epub


@pytest.fixture
def reading_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "aevora.db"
    init_db(db_file)
    now = utcnow_iso()
    with closing(connect(db_file)) as conn:
        conn.execute("INSERT INTO daily_personas (id, label, created_at, updated_at) VALUES ('p_soren', '鸯青', ?, ?)", (now, now))
        conn.execute("INSERT INTO daily_personas (id, label, created_at, updated_at) VALUES ('p_astar', '溯光', ?, ?)", (now, now))
        conn.commit()

    settings = Settings(
        root=tmp_path,
        db_path=db_file,
        projects_dir=tmp_path / "projects",
        artifacts_dir=tmp_path / "artifacts",
        daily_media_dir=tmp_path / "media",
        owner_id="owner",
        owner_display_name="所有者",
        owner_timezone="Asia/Shanghai",
        api_host="127.0.0.1",
        api_port=0,
        worker_id="w-test",
        frontend_dist=tmp_path / "dist",
        debug=False,
        api_token="test-reading-token",
        max_upload_bytes=25 * 1024 * 1024,
        daily_media_max_request_bytes=40 * 1024 * 1024,
        daily_media_image_estimated_tokens=1024,
        reading_data_dir=tmp_path / "reading",
    )
    settings.ensure_dirs()
    effective_reading_dir(settings).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    app = main.create_app()
    app.dependency_overrides[settings_dep] = lambda: settings
    with TestClient(app, headers={"Authorization": "Bearer test-reading-token"}) as client:
        yield client, settings


def test_full_phase1_reading_lifecycle(reading_client):
    client, _ = reading_client

    # 1. 导入 EPUB，验证封面、目录、资源安全响应头
    epub_raw = make_sample_epub()
    r = client.post(
        "/api/reading/books/import",
        files={"file": ("night-train.epub", io.BytesIO(epub_raw), "application/epub+zip")},
        data={"category": "文学", "tags_json": '["慢车","夜读"]'},
    )
    assert r.status_code == 200, r.text
    payload = r.json()
    assert payload["status"] == "created"
    book = payload["book"]
    book_id = book["id"]
    solo_space_id = book["spaces"][0]["id"]
    assert book["has_cover"] is True

    # 封面与重复导入检测
    cov = client.get(f"/api/reading/books/{book_id}/cover")
    assert cov.status_code == 200
    assert cov.headers["x-content-type-options"] == "nosniff"
    dup = client.post(
        "/api/reading/books/import",
        files={"file": ("night-train-copy.epub", io.BytesIO(epub_raw), "application/epub+zip")},
    )
    assert dup.status_code == 200
    assert dup.json()["status"] == "duplicate"

    # 2. 私书默认隔离（即使推荐给 p_soren，人格仍无法读取）
    rec = client.post(
        "/api/reading/recommendations",
        json={"book_id": book_id, "title": "夜行慢车", "to_kind": "persona", "to_id": "p_soren", "reason": "一起看"},
    )
    assert rec.status_code == 201
    assert client.get(f"/api/reading/spaces/{solo_space_id}/toc?as_persona_id=p_soren").status_code == 403

    # 3. 邀请 p_soren 与 p_astar，验证两个独立共读空间互不可见
    inv_a = client.post(f"/api/reading/books/{book_id}/spaces/invite", json={"persona_id": "p_soren"})
    inv_b = client.post(f"/api/reading/books/{book_id}/spaces/invite", json={"persona_id": "p_astar"})
    assert inv_a.status_code == 200 and inv_b.status_code == 200
    sp_a = inv_a.json()["space"]["id"]
    sp_b = inv_b.json()["space"]["id"]
    assert sp_a != sp_b
    assert client.get(f"/api/reading/spaces/{sp_a}/toc?as_persona_id=p_soren").status_code == 200
    assert client.get(f"/api/reading/spaces/{sp_b}/toc?as_persona_id=p_soren").status_code == 403

    # 4. 读取章节 + 跨段/跨章节划线、摘抄、幂等重放与私密隔离
    ch0 = client.get(f"/api/reading/spaces/{sp_a}/chapters/0").json()
    p1 = next(p for p in ch0["paragraphs"] if "列车🚂" in p["text"])
    hl_body = {
        "style": "wavy",
        "color_key": "brass",
        "is_excerpt": True,
        "visibility": "space",
        "start_para_index": p1["para_index"],
        "start_char_offset": p1["text"].index("列车"),
        "end_para_index": p1["para_index"],
        "end_char_offset": p1["text"].index("暮色") + 2,
        "note_text": "很像我们第一次出发。",
        "idempotency_key": "hl-idem-1",
    }
    h1 = client.post(f"/api/reading/spaces/{sp_a}/highlights", json=hl_body)
    assert h1.status_code == 201, h1.text
    hl_id = h1.json()["highlight"]["id"]
    # 幂等重放
    h1_dup = client.post(f"/api/reading/spaces/{sp_a}/highlights", json=hl_body)
    assert h1_dup.status_code == 201 and h1_dup.json()["highlight"]["id"] == hl_id
    # 幂等冲突
    assert client.post(f"/api/reading/spaces/{sp_a}/highlights", json={**hl_body, "note_text": "不同内容"}).status_code == 409
    # p_astar 空间看不到 sp_a 划线
    assert client.get(f"/api/reading/spaces/{sp_b}/highlights?as_persona_id=p_astar").json()["highlights"] == []

    # 5. 全文检索不推进进度，跳章不补齐未读
    hits = client.get(f"/api/reading/spaces/{sp_a}/search?q=怀表").json()["results"]
    assert len(hits) == 1 and hits[0]["chapter_index"] == 1
    assert client.get(f"/api/reading/spaces/{sp_a}/progress").json()["self"] is None

    pr1 = client.put(
        f"/api/reading/spaces/{sp_a}/progress",
        json={"chapter_index": 0, "para_index": p1["para_index"], "char_offset": 0, "read_start_para": 0, "read_end_para": 0, "mark_read": True, "expected_revision": 0},
    )
    assert pr1.status_code == 200
    rev1 = pr1.json()["progress"]["revision"]
    # 旧 revision 冲突拒绝
    stale = client.put(
        f"/api/reading/spaces/{sp_a}/progress",
        json={"chapter_index": 1, "para_index": hits[0]["para_index"], "mark_read": False, "expected_revision": 99},
    )
    assert stale.status_code == 409
    # 跳读第 1 章某段不补齐中间
    pr2 = client.put(
        f"/api/reading/spaces/{sp_a}/progress",
        json={"chapter_index": 1, "para_index": hits[0]["para_index"], "mark_read": False, "expected_revision": rev1},
    )
    assert pr2.status_code == 200
    assert pr2.json()["progress"]["read_ranges"] == [[0, 0]]

    # 6. 按书偏好（余烬主题）与摘抄本
    pref = client.put(f"/api/reading/preferences/{book_id}", json={"theme_key": "ember", "font_size": 22, "layout_mode": "paged", "page_columns": 2})
    assert pref.status_code == 200 and pref.json()["preferences"]["theme_key"] == "ember"
    assert client.get(f"/api/reading/preferences/{book_id}").json()["preferences"]["font_size"] == 22
    assert len(client.get("/api/reading/excerpts?q=列车").json()["excerpts"]) == 1

    # 7. 撤权与回收站隔离 + 恢复 + 永久删除需 confirm
    assert client.patch(f"/api/reading/spaces/{sp_a}", json={"status": "revoked"}).status_code == 200
    assert client.get(f"/api/reading/spaces/{sp_a}/toc?as_persona_id=p_soren").status_code == 403
    assert client.post(f"/api/reading/books/{book_id}/trash").status_code == 200
    assert client.get(f"/api/reading/spaces/{sp_b}/toc?as_persona_id=p_astar").status_code == 403
    assert client.get(f"/api/reading/spaces/{solo_space_id}/toc").status_code == 403
    assert client.delete(f"/api/reading/books/{book_id}").status_code == 422
    assert client.get(f"/api/reading/books/{book_id}/deletion-impact").json()["highlights"] == 1
    assert client.post(f"/api/reading/books/{book_id}/restore").status_code == 200
    assert client.get(f"/api/reading/spaces/{solo_space_id}/toc").status_code == 200

    # 8. 自定义封面上传 & 永久删除确认
    assert client.post(f"/api/reading/books/{book_id}/cover", files={"file": ("c.png", io.BytesIO(TINY_PNG), "image/png")}).status_code == 200
    assert client.delete(f"/api/reading/books/{book_id}?confirm=true").status_code == 200
    assert client.get("/api/reading/books").json()["books"] == []


def test_txt_import_preview_reparse_relocates_highlights_and_failed_retry(reading_client):
    client, _ = reading_client

    # 1. TXT 预览与导入
    txt = "第一章 初逢\n站台的风很大，列车🚂准点停靠。\n第二章 告别\n她把旧书签留给了他。"
    prev = client.post("/api/reading/books/preview-txt", files={"file": ("demo.txt", io.BytesIO(txt.encode("gb18030")), "text/plain")})
    assert prev.status_code == 200
    assert prev.json()["encoding"] == "gb18030"
    assert prev.json()["chapter_count"] == 2

    imp = client.post("/api/reading/books/import", files={"file": ("demo.txt", io.BytesIO(txt.encode("gb18030")), "text/plain")})
    book_id = imp.json()["book"]["id"]
    space_id = imp.json()["book"]["spaces"][0]["id"]
    ch0 = client.get(f"/api/reading/spaces/{space_id}/chapters/0").json()
    p1 = ch0["paragraphs"][1]
    hl = client.post(
        f"/api/reading/spaces/{space_id}/highlights",
        json={
            "style": "highlight",
            "start_para_index": p1["para_index"],
            "start_char_offset": p1["text"].index("列车"),
            "end_para_index": p1["para_index"],
            "end_char_offset": p1["text"].index("停靠") + 2,
            "is_excerpt": True,
        },
    ).json()["highlight"]
    assert hl["quote_text"] == "列车🚂准点停靠"

    # 重解析创建新版本并保留精确锚点
    reparse = client.post(f"/api/reading/books/{book_id}/reparse", json={"encoding": "gb18030"})
    assert reparse.status_code == 200
    assert reparse.json()["relocation"]["exact"] == 1

    # 2. 损坏 EPUB 导入记录失败条目（不崩溃）
    bad = client.post("/api/reading/books/import", files={"file": ("broken.epub", io.BytesIO(b"not-a-zip"), "application/epub+zip")})
    assert bad.status_code == 200
    assert bad.json()["status"] == "failed"
    assert bad.json()["book"]["import_status"] == "failed"


def test_reparse_migrates_both_readers_progress_and_r6_full_isolation(reading_client):
    client, settings = reading_client

    # 导入使用自定义前缀分章的 TXT
    raw_txt = (
        "序言\n开头独白，准备被重新分章。\n"
        "### 第一节\n第一节的正文内容，带列车🚂表情。\n"
        "### 第二节\n第二节的秘密：旧钥匙藏在站台钟楼里。\n"
        "### 第三节\n第三节收尾，留给十天后的重逢。\n"
    )
    imp = client.post(
        "/api/reading/books/import",
        files={"file": ("reparse.txt", io.BytesIO(raw_txt.encode("utf-8")), "text/plain")},
    ).json()
    book_id = imp["book"]["id"]
    sp_a = client.post(f"/api/reading/books/{book_id}/spaces/invite", json={"persona_id": "p_soren"}).json()["space"]["id"]
    sp_b = client.post(f"/api/reading/books/{book_id}/spaces/invite", json={"persona_id": "p_astar"}).json()["space"]["id"]

    # R2: 跳到第 2 段但 mark_read=False -> read_ranges 仍为空，furthest 不得提前推进
    p_init = client.put(
        f"/api/reading/spaces/{sp_a}/progress",
        json={"chapter_index": 0, "para_index": 2, "char_offset": 0, "mark_read": False, "expected_revision": 0},
    ).json()["progress"]
    assert p_init["read_ranges"] == []
    assert p_init["furthest_para_index"] == 0

    # 实际读完 [2, 3] 并停在段 3 偏 4
    p_read = client.put(
        f"/api/reading/spaces/{sp_a}/progress",
        json={"chapter_index": 0, "para_index": 3, "char_offset": 4, "read_ranges": [[2, 3]], "mark_read": True, "expected_revision": p_init["revision"]},
    ).json()["progress"]
    assert p_read["read_ranges"] == [[2, 3]]
    assert p_read["furthest_para_index"] == 3

    # 给 sp_a 建一条共读可见摘抄和一条私密摘抄，并显式写入字符级已读区间以供 R6 隔离矩阵校验（R2-07 不再由 read_ranges 推断整段已读）
    ch0 = client.get(f"/api/reading/spaces/{sp_a}/chapters/0").json()
    target_para = next(p for p in ch0["paragraphs"] if "列车🚂" in p["text"])
    client.put(
        f"/api/reading/spaces/{sp_a}/progress",
        json={
            "chapter_index": 0,
            "para_index": target_para["para_index"],
            "char_offset": len(target_para["text"]),
            "read_spans": [[target_para["para_index"], 0, target_para["para_index"], len(target_para["text"])]],
            "mark_read": True,
            "expected_revision": p_read["revision"],
        },
    )
    client.post(
        f"/api/reading/spaces/{sp_a}/highlights",
        json={
            "style": "highlight",
            "visibility": "space",
            "is_excerpt": True,
            "start_para_index": target_para["para_index"],
            "start_char_offset": 0,
            "end_para_index": target_para["para_index"],
            "end_char_offset": len(target_para["text"]),
            "note_text": "空间A的摘抄",
        },
    )
    client.post(
        f"/api/reading/spaces/{sp_a}/highlights",
        json={
            "style": "underline",
            "visibility": "private",
            "is_excerpt": True,
            "start_para_index": target_para["para_index"],
            "start_char_offset": 0,
            "end_para_index": target_para["para_index"],
            "end_char_offset": 4,
            "note_text": "用户私密草稿",
        },
    )

    assert client.post(f"/api/reading/spaces/{sp_a}/chapters/0/open").status_code == 200
    # R6: 双人格摘抄与空间权限全矩阵隔离
    assert len(client.get(f"/api/reading/excerpts?as_persona_id=p_soren").json()["excerpts"]) == 1  # 看不到用户私密草稿
    assert client.get(f"/api/reading/excerpts?as_persona_id=p_astar").json()["excerpts"] == []  # 看不到 sp_a 任何摘抄
    assert client.get(f"/api/reading/excerpts?space_id={sp_a}&as_persona_id=p_astar").status_code == 403
    assert client.get(f"/api/reading/spaces/{sp_a}/search?q=钟楼&as_persona_id=p_astar").status_code == 403
    assert client.get(f"/api/reading/spaces/{sp_a}/chapters/0?as_persona_id=p_astar").status_code == 403
    assert client.get(f"/api/reading/spaces/{sp_a}/progress?as_persona_id=p_astar").status_code == 403

    # R3: 用新分章正则重新解析，章节数从 1 变成 3，原段号整体保持或偏移，验证进度与摘抄仍指向正确原文
    reparse = client.post(
        f"/api/reading/books/{book_id}/reparse",
        json={"chapter_pattern": r"^###\s+.*$"},
    )
    assert reparse.status_code == 200, reparse.text
    assert reparse.json()["progress_relocation"]["exact"] + reparse.json()["progress_relocation"]["relocated"] == 1
    p_after = client.get(f"/api/reading/spaces/{sp_a}/progress").json()["self"]
    assert p_after["chapter_index"] == 1  # 现已落到新的第 2 章（index 1）
    assert p_after["quote_preview"].startswith("的正文内容") or "列车🚂" in p_after["quote_preview"]
    assert p_after["anchor_status"] in {"exact", "relocated"}

    # R6: 撤权 sp_a 后，p_soren 无法再读摘抄/搜索/章节/进度
    client.patch(f"/api/reading/spaces/{sp_a}", json={"status": "revoked"})
    assert client.get(f"/api/reading/excerpts?as_persona_id=p_soren").json()["excerpts"] == []
    assert client.get(f"/api/reading/excerpts?space_id={sp_a}&as_persona_id=p_soren").status_code == 403
    assert client.get(f"/api/reading/spaces/{sp_a}/search?q=钟楼&as_persona_id=p_soren").status_code == 403
    # sp_b 未受撤权影响
    assert client.get(f"/api/reading/spaces/{sp_b}/chapters/0?as_persona_id=p_astar").status_code == 200

def test_ref01_reparse_trashed_book_returns_403_not_name_error(reading_client):
    """REF-01 回归：移入回收站的书籍调用重新解析必须返回 403 Forbidden，绝不抛 NameError/500。"""
    client, _settings = reading_client
    imp = client.post(
        "/api/reading/books/import",
        files={"file": ("trash-reparse.txt", io.BytesIO("第一章 测试\n正文内容。".encode("utf-8")), "text/plain")},
    ).json()
    book_id = imp["book"]["id"]
    assert client.post(f"/api/reading/books/{book_id}/trash").status_code == 200
    resp = client.post(f"/api/reading/books/{book_id}/reparse", json={"encoding": "utf-8"})
    assert resp.status_code == 403, f"Expected 403 Forbidden, got {resp.status_code}: {resp.text}"


def test_ref02_concurrent_and_multi_field_preferences_save_no_lost_updates(reading_client):
    """REF-02 后端回归：并发局部更新多项阅读偏好不得相互覆盖丢字段。"""
    from concurrent.futures import ThreadPoolExecutor
    from app.services import reading_prefs

    client, settings = reading_client
    book_id = "bk_pref_race"
    patches = [
        {"theme_key": "ember"},
        {"layout_mode": "paged"},
        {"page_columns": 2},
        {"font_size": 24},
        {"line_height": 2.1},
    ]
    with ThreadPoolExecutor(max_workers=5) as ex:
        futs = [ex.submit(reading_prefs.save_preferences, settings, book_id, patch) for patch in patches]
        for f in futs:
            f.result()

    saved = client.get(f"/api/reading/preferences/{book_id}").json()["preferences"]
    assert saved["theme_key"] == "ember"
    assert saved["layout_mode"] == "paged"
    assert saved["page_columns"] == 2
    assert saved["font_size"] == 24
    assert abs(saved["line_height"] - 2.1) < 1e-6

    # 多字段同时保存并重新读取一致
    put = client.put(
        f"/api/reading/preferences/{book_id}",
        json={"theme_key": "pine", "font_size": 22, "paragraph_spacing": 20},
    )
    assert put.status_code == 200
    reloaded = client.get(f"/api/reading/preferences/{book_id}").json()["preferences"]
    assert reloaded["theme_key"] == "pine"
    assert reloaded["layout_mode"] == "paged"
    assert reloaded["page_columns"] == 2
    assert reloaded["font_size"] == 22
    assert reloaded["paragraph_spacing"] == 20


def test_restore_io_error_can_retry_same_zip(reading_client, monkeypatch):
    from app.services import reading_export_backup

    client, _ = reading_client
    bundle = client.post("/api/reading/backup/export").content
    files = {"file": ("reading.zip", bundle, "application/zip")}
    url = "/api/reading/backup/restore?confirm=true"

    def fail(*_args):
        raise OSError("test IO failure")

    with monkeypatch.context() as patch:
        patch.setattr(reading_export_backup, "_write_backup_files", fail)
        failed = client.post(url, files=files)
        assert failed.status_code == 503
        assert "重试" in failed.json()["error"]["message"]
    assert client.post(url, files=files).json()["restored"]



def test_delete_highlight_if_no_replies_atomic_guard(reading_client):
    from contextlib import closing
    from app.db import connect, tx
    from app.services import reading_permissions, reading_threads

    client, settings = reading_client
    book_res = client.post(
        "/api/reading/books/import",
        files={"file": ("undo.txt", "第一章 撤销保护\n\n窗外的星光静静落在纸页上。".encode("utf-8"), "text/plain")},
        data={"title": "撤销保护测试", "author": "测试"},
    )
    assert book_res.status_code == 200
    book_id = book_res.json()["book"]["id"]
    space_id = client.post(
        f"/api/reading/books/{book_id}/spaces/invite",
        json={"persona_id": "p_soren", "boundary_mode": "accompany"},
    ).json()["space"]["id"]

    assert client.post(f"/api/reading/spaces/{space_id}/chapters/0/open").status_code == 200

    # 无回复时 if_no_replies=true 正常删除
    hl1 = client.post(
        f"/api/reading/spaces/{space_id}/highlights",
        json={"style": "highlight", "color_key": "brass", "start_para_index": 1, "start_char_offset": 0, "end_para_index": 1, "end_char_offset": 5},
    ).json()["highlight"]["id"]
    r1 = client.delete(f"/api/reading/highlights/{hl1}?if_no_replies=true")
    assert r1.status_code == 200
    assert r1.json()["deleted"] is True

    # 有未删除回复时 if_no_replies=true 原子拒绝 (409) 并保留划线与回复
    hl2 = client.post(
        f"/api/reading/spaces/{space_id}/highlights",
        json={"style": "wavy", "color_key": "clay", "start_para_index": 1, "start_char_offset": 0, "end_para_index": 1, "end_char_offset": 6},
    ).json()["highlight"]["id"]
    reply = reading_threads.add_reply(settings, hl2, reading_permissions.persona_reader("p_soren"), body="我先回了一条")
    r2 = client.delete(f"/api/reading/highlights/{hl2}?if_no_replies=true")
    assert r2.status_code == 409
    assert "已有讨论" in r2.json()["error"]["message"]
    remaining = client.get(f"/api/reading/spaces/{space_id}/highlights").json()["highlights"]
    assert any(h["id"] == hl2 for h in remaining)
    with closing(connect(settings.db_path)) as conn:
        ann = conn.execute("SELECT deleted_at FROM reading_annotations WHERE id = ?", (reply["id"],)).fetchone()
        assert ann is not None and ann["deleted_at"] is None

    # 若回复已被软删，if_no_replies=true 可以正常删除
    with closing(connect(settings.db_path)) as conn, tx(conn):
        conn.execute("UPDATE reading_annotations SET deleted_at = '2026-12-30T00:00:00Z' WHERE id = ?", (reply["id"],))
    r3 = client.delete(f"/api/reading/highlights/{hl2}?if_no_replies=true")
    assert r3.status_code == 200

    # 普通 DELETE（不带 if_no_replies）有回复时仍按既有业务正常删除
    hl3 = client.post(
        f"/api/reading/spaces/{space_id}/highlights",
        json={"style": "underline", "color_key": "sage", "start_para_index": 1, "start_char_offset": 2, "end_para_index": 1, "end_char_offset": 8},
    ).json()["highlight"]["id"]
    reading_threads.add_reply(settings, hl3, reading_permissions.persona_reader("p_soren"), body="普通删除测试")
    r4 = client.delete(f"/api/reading/highlights/{hl3}")
    assert r4.status_code == 200
    assert r4.json()["deleted"] is True
