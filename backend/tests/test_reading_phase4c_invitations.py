"""列车读书室第四期 C（双向共读邀请卡片与邀请簿）+ P4B-07 回归测试。"""

from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import connect, init_db, tx
from app.errors import Conflict, Forbidden
from app.api.deps import settings_dep
from app.main import create_app
from app.services import (
    daily_conversations,
    daily_message_history,
    notification_attention,
    reading_auto_organize,
    reading_autonomy_policy,
    reading_organizer,
    reading_reader,
    reading_door,
    reading_import,
    reading_invitations,
    reading_library,
    reading_organize_worker,
    reading_permissions,
    reading_spaces,
    reading_summaries,
    reading_tools,
)


def _settings(tmp_path: Path) -> Settings:
    db_path = tmp_path / "app.db"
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
        worker_id="w-test",
        frontend_dist=tmp_path / "dist",
        debug=False,
        api_token="tok-4c",
        max_upload_bytes=25 * 1024 * 1024,
        daily_media_max_request_bytes=40 * 1024 * 1024,
        daily_media_image_estimated_tokens=1024,
        reading_data_dir=tmp_path / "reading",
    )
    (tmp_path / "model_profiles.json").write_text(json.dumps({
        "reading_processing": {
            "base_url": "http://127.0.0.1:9/v1", "model": "mock-org", "api_key": "sk-mock",
            "context_window": 128000, "max_input_tokens": 64000, "hard_input_tokens": 80000,
            "soft_trigger_tokens": 32000, "block_tokens": 60000,
        },
    }), encoding="utf-8")
    init_db(db_path)
    with closing(connect(db_path)) as conn, tx(conn):
        for pid, label in [("p_soren", "Soren"), ("p_lin", "林野")]:
            conn.execute(
                "INSERT INTO daily_personas (id, label, ai_persona, created_at, updated_at) "
                "VALUES (?, ?, 'test', '2026-12-27T00:00:00Z', '2026-12-27T00:00:00Z')",
                (pid, label),
            )
    return s


def _import_book(s: Settings, title: str, chapters: list[tuple[str, str]], author: str = "列车作家") -> str:
    txt = "\n\n".join(f"{ch_title}\n\n{body}" for ch_title, body in chapters)
    res = reading_import.import_book(s, filename=f"{title}.txt", raw=txt.encode("utf-8"), title=title, author=author)
    return str(res["book"]["id"] if "book" in res else res["id"])


def test_p4b07_organize_worker_stops_before_next_chapter_when_disabled(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    book_id = _import_book(
        s,
        "两章测试书",
        [("第一章 出发", "窗外下着细雨。"), ("第二章 到站", "灯火照亮月台。")],
    )
    sp = reading_spaces.invite_persona_space(s, book_id, "p_soren")["id"]
    owner = reading_permissions.owner_reader("owner")
    reading_organizer.acknowledge_organizer_disclosure(s, sp, owner)
    reading_auto_organize.set_auto_organize_enabled(s, sp, owner, True)
    for ch_idx in (0, 1):
        ch = reading_reader.get_chapter(s, sp, ch_idx, owner)
        p_start, p_end = ch["paragraphs"][0], ch["paragraphs"][-1]
        reading_permissions.record_chapter_opened(s, sp, ch_idx, owner)
        reading_reader.update_progress(
            s, sp, owner, chapter_index=ch_idx,
            para_index=p_end["para_index"], char_offset=len(p_end["text"]),
            read_spans=[[p_start["para_index"], 0, p_end["para_index"], len(p_end["text"])]],
            mark_read=True,
        )
    reading_organize_worker.set_worker_enabled(s, True)

    seen_states: list[tuple[int, bool]] = []

    def mock_org(_meta, _items):
        idx = len(seen_states)
        seen_states.append((idx, reading_organize_worker.get_worker_enabled(s)))
        if idx == 0:
            # 第一章模拟模型调用期间关闭后台整理总开关
            reading_organize_worker.set_worker_enabled(s, False)
        return {"model": "mock-org", "content": json.dumps({"summary": f"摘要{idx}"}, ensure_ascii=False)}

    out = reading_organize_worker.run_organize_worker_round(s, max_jobs=3, model_fn=mock_org)
    assert out["ran"] == 1
    assert out.get("stopped_reason") == "disabled"
    assert seen_states == [(0, True)]

    with closing(connect(s.db_path)) as conn:
        statuses = {
            int(r["chapter_index"]): str(r["status"])
            for r in conn.execute("SELECT chapter_index, status FROM reading_organize_jobs WHERE space_id = ?", (sp,))
        }
    assert statuses == {0: "succeeded", 1: "queued"}


def test_bidirectional_invitations_multi_rounds_and_no_auto_access(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    book_id = _import_book(
        s,
        "夜行列车手记",
        [("第一章 雨夜月台", "绝密正文不应在发邀请时可见。")],
        author="周行",
    )

    # 1. 用户先发邀请，预览与发送均不建立共读空间
    pv = reading_invitations.preview_invitation(s, book_id=book_id, persona_id="p_soren")
    assert pv["grants_reading_access"] is False
    assert pv["book_snapshot"]["title"] == "夜行列车手记"
    inv1 = reading_invitations.send_invitation(
        s,
        book_id=book_id,
        persona_id="p_soren",
        sender_kind="user",
        sender_id="owner",
        invitation_text="这周末要不要一起读这本？",
        idempotency_key="idem-user-1",
    )
    assert inv1["status"] == "pending"
    assert inv1["conversation_id"] and inv1["chat_message_id"]
    with closing(connect(s.db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM reading_spaces WHERE persona_id = 'p_soren'").fetchone()[0] == 0

    # 幂等重试不重复发卡
    inv1_dup = reading_invitations.send_invitation(
        s,
        book_id=book_id,
        persona_id="p_soren",
        sender_kind="user",
        sender_id="owner",
        invitation_text="这周末要不要一起读这本？",
        idempotency_key="idem-user-1",
    )
    assert inv1_dup["id"] == inv1["id"]
    assert inv1_dup["idempotent_replay"] is True

    # 2. 人格回应「改天再读」
    r_later = reading_tools.execute_tool(
        s,
        "p_soren",
        "reading_respond_invitation",
        {"invitation_id": inv1["id"], "action": "later", "note": "这几天手头忙，改天陪你翻。"},
    )["invitation"]
    assert r_later["status"] == "later"
    with closing(connect(s.db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM reading_spaces WHERE persona_id = 'p_soren'").fetchone()[0] == 0

    # 3. 之后人格反过来为同一本书发出一封全新邀请
    inv2 = reading_tools.execute_tool(
        s,
        "p_soren",
        "reading_send_invitation",
        {"book_id": book_id, "invitation_text": "今晚车厢很安静，轮到我邀请你一起读啦。"},
    )["invitation"]
    assert inv2["id"] != inv1["id"]
    assert inv2["sender_kind"] == "persona"
    assert inv2["chat_message_role"] == "assistant"

    # 聊天流读取时挂载实时邀请状态，且不露出隐藏占位 system 条
    msgs = daily_message_history.list_page(s, inv2["conversation_id"], limit=50)["messages"]
    card_msgs = [m for m in msgs if m.get("reading_invitation")]
    assert len(card_msgs) == 2
    assert {m["reading_invitation"]["id"] for m in card_msgs} == {inv1["id"], inv2["id"]}
    assert not any(m.get("content") == "［共读邀请］" for m in msgs)

    # StarCore 通知可见待回应邀请，标记已读不清空邀请簿
    att = notification_attention.collect_attention(s)
    inv_notices = [i for i in att["items"] if i["source_type"] == "reading_invitation"]
    assert len(inv_notices) == 1
    assert inv2["id"] in inv_notices[0]["target"]
    notification_attention.mark_attention_read(s, [inv_notices[0]["id"]])

    # 4. 用户接受第二封邀请 -> 建立唯一共读空间，但绝不开启自由阅读/自主政策
    acc = reading_invitations.respond_invitation(
        s, inv2["id"], actor_kind="user", actor_id="owner", action="accepted", note="好啊，这就打开！"
    )
    assert acc["status"] == "accepted"
    assert acc["space_id"]
    with closing(connect(s.db_path)) as conn:
        sp = conn.execute("SELECT * FROM reading_spaces WHERE id = ?", (acc["space_id"],)).fetchone()
        assert sp["boundary_mode"] == "accompany"
        assert int(sp["free_reading_enabled"]) == 0
    assert reading_autonomy_policy.get_policy(s, "p_soren")["enabled"] is False

    # StarCore 待回应通知已消退，邀请簿完整保留两封独立信件
    att_after = notification_attention.collect_attention(s)
    assert not [i for i in att_after["items"] if i["source_type"] == "reading_invitation"]

    detail = reading_invitations.get_invitation_detail(s, inv2["id"], persona_id="p_soren")
    assert len(detail["book_history"]) == 2
    assert detail["book_history"][0]["id"] == inv1["id"]
    assert detail["book_history"][0]["status"] == "later"
    assert detail["book_history"][1]["id"] == inv2["id"]
    assert detail["book_history"][1]["status"] == "accepted"
    assert [e["action"] for e in detail["invitation"]["events"]] == ["sent", "accepted"]
    assert detail["book_completed"] is False


def test_concurrent_accept_isolation_declined_and_door_lock(tmp_path: Path, monkeypatch) -> None:
    s = _settings(tmp_path)
    book_id = _import_book(s, "海边车站", [("第一章 雾", "汽笛穿过白雾。")])
    reading_spaces.create_recommendation(s, title="海边车站", book_id=book_id, to_kind="persona", to_id="p_soren")
    inv = reading_invitations.send_invitation(
        s,
        book_id=book_id,
        persona_id="p_soren",
        sender_kind="persona",
        sender_id="p_soren",
        invitation_text="陪我读读第一章吧。",
    )

    # 参与者隔离：人格林野无权查看或回应 Soren 的邀请
    with pytest.raises(Forbidden):
        reading_invitations.get_invitation_detail(s, inv["id"], persona_id="p_lin")
    assert reading_invitations.list_invitations(s, persona_id="p_lin")["invitations"] == []

    # 并发多次接受只建立一个共读空间
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(reading_invitations.respond_invitation, s, inv["id"], actor_kind="user", actor_id="owner", action="accepted")
        f2 = pool.submit(reading_invitations.respond_invitation, s, inv["id"], actor_kind="user", actor_id="owner", action="accepted")
        r1, r2 = f1.result(), f2.result()
    assert r1["space_id"] == r2["space_id"]
    assert {r1["already_accepted"], r2["already_accepted"]} == {False, True}
    with closing(connect(s.db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM reading_spaces WHERE book_id = ? AND persona_id = 'p_soren'", (book_id,)).fetchone()[0] == 1

    # 婉拒后不能直接改写，且不自动重邀、不建空间
    book2 = _import_book(s, "冬日书简", [("第一章 雪", "壁炉微暖。")])
    reading_spaces.create_recommendation(s, title="冬日书简", book_id=book2, to_kind="persona", to_id="p_soren")
    inv_dec = reading_invitations.send_invitation(
        s, book_id=book2, persona_id="p_soren", sender_kind="persona", sender_id="p_soren", invitation_text="这本呢？"
    )
    dec = reading_invitations.respond_invitation(s, inv_dec["id"], actor_kind="user", actor_id="owner", action="declined", note="这次先不了")
    assert dec["status"] == "declined"
    with pytest.raises(Conflict):
        reading_invitations.respond_invitation(s, inv_dec["id"], actor_kind="user", actor_id="owner", action="accepted")

    # 关门锁期间，人格不可发/回/查邀请，接受邀请也绝不会开门
    reading_door.set_manual_lock(s, reason='测试关门')
    with pytest.raises(Forbidden):
        reading_tools.execute_tool(s, "p_soren", "reading_list_invitations", {})
    with pytest.raises(Forbidden):
        reading_tools.execute_tool(s, "p_soren", "reading_send_invitation", {"book_id": book2, "invitation_text": "敲门"})
    inv_u = reading_invitations.send_invitation(
        s, book_id=book2, persona_id="p_soren", sender_kind="user", sender_id="owner", invitation_text="等开门再看"
    )
    with pytest.raises(Forbidden):
        reading_tools.execute_tool(s, "p_soren", "reading_respond_invitation", {"invitation_id": inv_u["id"], "action": "accepted"})
    assert reading_door.get_door_state(s)["is_locked"] is True

    # 自主唤醒回合受政策约束，且不挤占正文字数额度
    reading_door.open_door(s)
    with pytest.raises(Forbidden):
        reading_tools.execute_tool(
            s, "p_soren", "reading_send_invitation",
            {"book_id": book2, "invitation_text": "未经开启尝试"},
            autonomy_ctx={"is_autonomous_wake": True, "session_key": "wk-1"},
        )
    reading_autonomy_policy.update_policy(s, "p_soren", {"enabled": True, "daily_session_limit": 3, "daily_char_limit": 100})
    # 北京时间中午发邀请。保留静默策略，不让测试依赖当前宿主时钟。
    monkeypatch.setattr(reading_autonomy_policy, "utcnow", lambda: datetime(2026, 12, 27, 4, tzinfo=timezone.utc))
    sent_auto = reading_tools.execute_tool(
        s, "p_soren", "reading_send_invitation",
        {"book_id": book2, "invitation_text": "获准后自然发出的邀请"},
        autonomy_ctx={"is_autonomous_wake": True, "session_key": "wk-2"},
    )["invitation"]
    assert sent_auto["sender_kind"] == "persona"
    assert reading_autonomy_policy.get_quota_status(s, "p_soren")["usage_today"]["chars_used"] == 0


def test_archive_trash_permanent_delete_and_backup_restore(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    book_id = _import_book(s, "旧日车票", [("第一章 票根", "折痕里的日期。")])
    inv = reading_invitations.send_invitation(
        s, book_id=book_id, persona_id="p_soren", sender_kind="user", sender_id="owner", invitation_text="留作纪念的一封邀请"
    )

    # 聊天归档后禁用回跳，但邀请簿记录仍完整保留
    with closing(connect(s.db_path)) as _c, tx(_c): _c.execute("UPDATE daily_conversations SET archived_at = '2026-12-27T01:00:00Z' WHERE id = ?", (inv["conversation_id"],))
    det = reading_invitations.get_invitation_detail(s, inv["id"], persona_id="p_soren")
    assert det["invitation"]["chat_link_valid"] is False
    assert "归档" in det["invitation"]["chat_link_reason"]

    # 备份与恢复后记录仍独立完好
    backup_db = tmp_path / "backup.db"
    with sqlite3.connect(s.db_path) as src, sqlite3.connect(backup_db) as dst:
        src.backup(dst)
    with sqlite3.connect(backup_db) as bc:
        row = bc.execute("SELECT invitation_text FROM reading_invitations WHERE id = ?", (inv["id"],)).fetchone()
        assert row and row[0] == "留作纪念的一封邀请"

    # 移入回收站后禁用预览与打开，且提示原因
    reading_library.trash_book(s, book_id)
    det_trash = reading_invitations.get_invitation_detail(s, inv["id"], persona_id="p_soren")
    assert det_trash["invitation"]["book_state"] == "trashed"
    assert det_trash["invitation"]["can_preview_book"] is False
    assert det_trash["invitation"]["can_open_book"] is False

    # 永久删除影响统计包含邀请数量；不勾选清理则保留失效历史且禁止快照恢复封面
    impact = reading_library.get_deletion_impact(s, book_id)
    assert impact["invitations"] == 1
    reading_library.permanently_delete_book(s, book_id, confirm=True, delete_invitations=False)
    det_del = reading_invitations.get_invitation_detail(s, inv["id"], persona_id="p_soren")
    assert det_del["invitation"]["book_state"] == "deleted"
    assert det_del["invitation"]["book_snapshot"]["has_cover"] is False
    assert det_del["invitation"]["can_preview_book"] is False

    # 勾选 delete_invitations=True 时同步清理关联邀请记录
    book2 = _import_book(s, "清理测试书", [("第一章", "正文。")])
    inv2 = reading_invitations.send_invitation(
        s, book_id=book2, persona_id="p_soren", sender_kind="user", sender_id="owner", invitation_text="删除测试"
    )
    reading_library.permanently_delete_book(s, book2, confirm=True, delete_invitations=True)
    with closing(connect(s.db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM reading_invitations WHERE id = ?", (inv2["id"],)).fetchone()[0] == 0


def test_invitations_http_api_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    s = _settings(tmp_path)
    book_id = _import_book(s, "车站咖啡馆", [("第一章 拿铁", "热气拂过玻璃窗。")])
    monkeypatch.setenv("AEVORA_ROOT", str(s.root))
    monkeypatch.setenv("AEVORA_DB_PATH", str(s.db_path))
    monkeypatch.setenv("AEVORA_READING_DATA_DIR", str(s.reading_data_dir))
    monkeypatch.setenv("AEVORA_API_TOKEN", s.api_token)
    monkeypatch.setattr("app.main.get_settings", lambda: s)
    app = create_app()
    app.dependency_overrides[settings_dep] = lambda: s
    client = TestClient(app)
    hdr = {"Authorization": f"Bearer {s.api_token}"}

    pv = client.post("/api/reading/invitations/preview", json={"book_id": book_id, "persona_id": "p_soren"}, headers=hdr)
    assert pv.status_code == 200 and pv.json()["grants_reading_access"] is False

    sent = client.post("/api/reading/invitations", json={
        "book_id": book_id, "persona_id": "p_soren", "invitation_text": "HTTP 端到端测试邀请",
    }, headers=hdr)
    assert sent.status_code == 200
    inv_id = sent.json()["invitation"]["id"]

    lst = client.get("/api/reading/invitations?persona_id=p_soren&direction=sent&q=咖啡馆", headers=hdr)
    assert lst.status_code == 200 and len(lst.json()["invitations"]) == 1

    det = client.get(f"/api/reading/invitations/{inv_id}?persona_id=p_lin", headers=hdr)
    assert det.status_code == 403


def test_p4c01_old_invitation_cannot_restore_revoked_space_or_ahead_and_notices_version_change(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    book_id = _import_book(
        s,
        "权限与换版之书",
        [("第一章 第一节", "第一章内容。"), ("第二章 秘密", "尚未开放的第二章秘密。")],
        author="甲作者",
    )
    # 1. 建立允许超前的独立共读空间，寄出用户邀请，然后撤权
    sp_id = reading_spaces.invite_persona_space(
        s, book_id, "p_soren", boundary_mode="independent", allow_ahead=True, free_reading_enabled=True
    )["id"]
    inv_old = reading_invitations.send_invitation(
        s, book_id=book_id, persona_id="p_soren", sender_kind="user", sender_id="owner",
        invitation_text="撤权前寄出的一封旧邀请",
    )
    reading_spaces.update_space(s, sp_id, {"status": "revoked", "persona_access_allowed": False})

    # 读正文被拒
    with pytest.raises(Forbidden):
        reading_tools.execute_tool(s, "p_soren", "reading_read_range", {"space_id": sp_id, "chapter_index": 1})

    # P4C-01: 旧邀请 detail 标记 can_accept=False，人格接受旧邀请必须被拒且不得恢复权限或超前能力
    det_old = reading_invitations.get_invitation_detail(s, inv_old["id"], persona_id="p_soren")["invitation"]
    assert det_old["can_accept"] is False
    assert "撤销" in det_old["book_unavailable_reason"]
    with pytest.raises(Forbidden):
        reading_tools.execute_tool(
            s, "p_soren", "reading_respond_invitation",
            {"invitation_id": inv_old["id"], "action": "accepted"},
        )
    with closing(connect(s.db_path)) as conn:
        sp_row = conn.execute("SELECT status, persona_access_allowed, boundary_mode, allow_ahead, free_reading_enabled FROM reading_spaces WHERE id = ?", (sp_id,)).fetchone()
        assert sp_row["status"] == "revoked"
        assert int(sp_row["persona_access_allowed"]) == 0

    # 2. 用户在撤权后明确重发一封新邀请 -> 接受后只按安全默认陪读模式激活，绝不恢复超前/自由阅读
    inv_new = reading_invitations.send_invitation(
        s, book_id=book_id, persona_id="p_soren", sender_kind="user", sender_id="owner",
        invitation_text="现在我想重新和你从陪读开始读这本。",
    )
    assert inv_new["can_accept"] is True
    acc_new = reading_tools.execute_tool(
        s, "p_soren", "reading_respond_invitation",
        {"invitation_id": inv_new["id"], "action": "accepted"},
    )["invitation"]
    assert acc_new["status"] == "accepted"
    with closing(connect(s.db_path)) as conn:
        sp_after = conn.execute("SELECT status, persona_access_allowed, boundary_mode, allow_ahead, free_reading_enabled FROM reading_spaces WHERE id = ?", (sp_id,)).fetchone()
        assert sp_after["status"] == "active"
        assert int(sp_after["persona_access_allowed"]) == 1
        assert sp_after["boundary_mode"] == "accompany"
        assert int(sp_after["allow_ahead"]) == 0
        assert int(sp_after["free_reading_enabled"]) == 0

    # 3. 书籍换版后，旧邀请明确提示版本已变化
    raw_v2 = "第一章 修订版第一节\n\n更新后的正文。\n\n第二章 新秘密\n\n更多内容。".encode("utf-8")
    reading_import.import_book(
        s, filename="v2.txt", raw=raw_v2, title="权限与换版之书",
        duplicate_action="new_version", target_book_id=book_id,
    )
    det_v2 = reading_invitations.get_invitation_detail(s, inv_new["id"], persona_id="p_soren")["invitation"]
    assert det_v2["version_changed"] is True
    assert det_v2["invited_version_number"] == 1
    assert det_v2["current_version_number"] == 2
    assert "第 2 版" in det_v2["version_change_notice"]


def test_p4c02_persona_cannot_probe_private_book_and_discovers_invitable_via_tools(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    private_id = _import_book(s, "绝密私人日记", [("第一章 秘密", "绝对不可泄漏的内容。")], author="私密作者")
    rec_book_id = _import_book(s, "推荐书目星光", [("第一章 月色", "月光落在站台上。")], author="陈旅")

    # 1. 私书不在可读书目与邀请簿中，直接传 book_id 调用 reading_send_invitation 必须被拒且不泄漏书目信息
    books_list = reading_tools.execute_tool(s, "p_soren", "reading_list_books", {})
    assert private_id not in json.dumps(books_list, ensure_ascii=False)
    inv_list_0 = reading_tools.execute_tool(s, "p_soren", "reading_list_invitations", {})
    assert private_id not in json.dumps(inv_list_0, ensure_ascii=False)
    assert "绝密私人日记" not in json.dumps(inv_list_0, ensure_ascii=False)

    with pytest.raises(Forbidden) as exc_info:
        reading_tools.execute_tool(
            s, "p_soren", "reading_send_invitation",
            {"book_id": private_id, "invitation_text": "尝试探查私书"},
        )
    assert "绝密私人日记" not in str(exc_info.value)
    assert "私密作者" not in str(exc_info.value)
    with closing(connect(s.db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM reading_invitations WHERE book_id = ?", (private_id,)).fetchone()[0] == 0

    # 2. 用户明确向该人格推荐一本书后，人格仅通过自身工具 reading_list_invitations 发现可选书目并发出邀请
    reading_spaces.create_recommendation(
        s, title="推荐书目星光", author="陈旅", reason="觉得你会喜欢",
        book_id=rec_book_id, from_kind="user", from_id="owner", to_kind="persona", to_id="p_soren",
    )
    discovered = reading_tools.execute_tool(s, "p_soren", "reading_list_invitations", {})
    invitable = discovered["invitable_books"]
    assert any(b["title"] == "推荐书目星光" and b["source"] == "recommendation" for b in invitable)
    assert not any(b["book_id"] == private_id for b in invitable)

    picked = next(b for b in invitable if b["source"] == "recommendation")
    sent = reading_tools.execute_tool(
        s, "p_soren", "reading_send_invitation",
        {"book_id": picked["book_id"], "invitation_text": "看到你推荐的书了，今晚一起翻第一章？"},
    )["invitation"]
    assert sent["sender_kind"] == "persona"
    assert sent["book_snapshot"]["title"] == "推荐书目星光"

    # 用户正常接受
    accepted = reading_invitations.respond_invitation(
        s, sent["id"], actor_kind="user", actor_id="owner", action="accepted", note="好呀！"
    )
    assert accepted["status"] == "accepted"
    assert accepted["space_id"]


def test_search_runs_before_pagination_finds_old_invitation_beyond_300(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    book_old = _import_book(s, "早年星轨独本", [("第一章", "老故事。")], author="旧客")
    book_new = _import_book(s, "日常短笺", [("第一章", "日常。")], author="新客")
    old_inv = reading_invitations.send_invitation(
        s, book_id=book_old, persona_id="p_soren", sender_kind="user", sender_id="owner",
        invitation_text="独特的早年暗号_STAR_1999", post_to_chat=False,
    )
    # 插入 310 条更新的邀请，验证搜索在 SQL 分页之前生效
    now_iso = "2026-12-27T01:00:00Z"
    with closing(connect(s.db_path)) as conn, tx(conn):
        conn.execute("UPDATE reading_invitations SET created_at = '2025-01-01T00:00:00Z' WHERE id = ?", (old_inv["id"],))
        snap = json.dumps({"book_id_ref": book_new, "title": "日常短笺", "author": "新客", "version_number": 1, "has_cover": False}, ensure_ascii=False)
        rows = [
            (f"rinv_bulk_{i}", book_new, None, "p_soren", "user", "owner", "persona", "p_soren",
             "pending", f"普通邀请第{i}封", snap, None, None, None, None, None, None, now_iso, now_iso)
            for i in range(310)
        ]
        conn.executemany(
            "INSERT INTO reading_invitations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )

    res = reading_invitations.list_invitations(s, persona_id="p_soren", q="早年暗号_STAR_1999", limit=50)
    assert res["total_matched"] == 1
    assert len(res["invitations"]) == 1
    assert res["invitations"][0]["id"] == old_inv["id"]
    assert res["has_more"] is False

    # 分页检查
    page1 = reading_invitations.list_invitations(s, persona_id="p_soren", limit=100, offset=0)
    assert page1["total_matched"] == 311
    assert len(page1["invitations"]) == 100
    assert page1["has_more"] is True

    # LIKE 通配符转义安全
    wild = reading_invitations.list_invitations(s, persona_id="p_soren", q="100%")
    assert wild["total_matched"] == 0
