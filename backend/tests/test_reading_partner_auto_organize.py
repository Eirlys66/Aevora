"""共读伙伴完整取文触发自动章节整理：18 项独立场景回归测试。"""
import json
from contextlib import closing

import pytest

from app.clock import utcnow_iso
from app.db import connect, tx
from app.errors import Forbidden
from app.services import (
    reading_auto_organize as queue,
    reading_autonomy_policy,
    reading_bookmarks,
    reading_door,
    reading_highlights,
    reading_import,
    reading_journal,
    reading_organize_worker as worker,
    reading_organizer,
    reading_permissions,
    reading_reader,
    reading_resume,
    reading_spaces,
    reading_stats,
    reading_summaries,
    reading_tools,
    reading_traces,
)
from app.services.reading_permissions import owner_reader, persona_reader, record_chapter_opened
from test_reading_phase3_wrapup import _import_chapters, _make_settings, _save_mock_role

USER = owner_reader("owner")
PARTNER = persona_reader("p_soren")


def _setup(tmp_path, chapters=None, *, auto_enabled=True, boundary_mode="accompany", allow_ahead=False, free_reading=False):
    s = _make_settings(tmp_path)
    _save_mock_role(s, "reading_processing", "mock-org")
    book = _import_chapters(s, "auto", chapters or [("第一章 车站", "车窗外的雨声很轻。"), ("第二章 夜航", "远处的灯火闪烁。")])
    sp = reading_spaces.invite_persona_space(
        s, book["book"]["id"], "p_soren",
        boundary_mode=boundary_mode, allow_ahead=allow_ahead, free_reading_enabled=free_reading,
    )["id"]
    reading_organizer.acknowledge_organizer_disclosure(s, sp, USER)
    if auto_enabled:
        queue.set_auto_organize_enabled(s, sp, USER, True)
    return s, book["book"]["id"], sp


def _user_finish(s, sp, ch_idx):
    record_chapter_opened(s, sp, ch_idx, USER)
    ch = reading_reader.get_chapter(s, sp, ch_idx, USER)
    p0, pe = ch["paragraphs"][0], ch["paragraphs"][-1]
    reading_reader.update_progress(
        s, sp, USER, chapter_index=ch_idx, para_index=pe["para_index"], char_offset=len(pe["text"]),
        read_spans=[[p0["para_index"], 0, pe["para_index"], len(pe["text"])]], mark_read=True,
    )
    return ch


def _read_chat(s, sp, ch_idx, **kwargs):
    return reading_tools.execute_tool(
        s, "p_soren", "reading_read_range", {"space_id": sp, "chapter_index": ch_idx, **kwargs},
    )


def _jobs(s, sp):
    return queue.get_auto_organize_state(s, sp, USER)["jobs"]


def test_s01_s02_s03_user_progress_and_split_never_enqueue(tmp_path):
    s, _, sp = _setup(tmp_path, chapters=[("第一章 长章", "甲" * 7000)])
    # S01: 用户完整读完（含打开、进度、标记读完），伙伴未读 -> 0 任务
    _user_finish(s, sp, 0)
    reading_stats.mark_reader_completed(s, sp, USER)
    assert _jobs(s, sp) == []
    # S02: 用户读完，伙伴只读前半章 -> 0 任务
    first = _read_chat(s, sp, 0, from_saved_progress=False)
    assert first["read_end"]["char_offset"] < 7000
    assert _jobs(s, sp) == []
    # S03: 新空间用户读前半 + 伙伴读后半 -> 不合算，0 任务
    s2, _, sp2 = _setup(tmp_path / "b", chapters=[("第一章 拆分", "乙" * 7000)])
    record_chapter_opened(s2, sp2, 0, USER)
    reading_reader.update_progress(
        s2, sp2, USER, chapter_index=0, para_index=1, char_offset=3500,
        read_spans=[[1, 0, 1, 3500]], mark_read=True,
    )
    _read_chat(s2, sp2, 0, start_para_index=1, start_char_offset=3500)
    assert _jobs(s2, sp2) == []


def test_s04_s05_partner_single_and_multi_fetch_without_progress(tmp_path):
    # S04: 单次完整取文，未保存阅读进度 -> 立即入队 1 项
    s, _, sp = _setup(tmp_path)
    record_chapter_opened(s, sp, 0, USER)
    reading_reader.get_chapter(s, sp, 0, PARTNER)
    assert [j["chapter_index"] for j in _jobs(s, sp)] == [0]
    with closing(connect(s.db_path)) as c:
        assert c.execute("SELECT COUNT(*) FROM reading_progress WHERE space_id=? AND reader_kind='persona'", (sp,)).fetchone()[0] == 0

    # S05: 分多次取文覆盖全章，未保存进度 -> 最后一次返回后立即入队
    s2, _, sp2 = _setup(tmp_path / "m", chapters=[("第一章 连续", "丙" * 7000)])
    record_chapter_opened(s2, sp2, 0, USER)
    r1 = _read_chat(s2, sp2, 0, from_saved_progress=False)
    assert _jobs(s2, sp2) == []
    with closing(connect(s2.db_path)) as c, tx(c):
        c.execute("UPDATE reading_processing_records SET created_at='2026-01-01T00:00:00Z' WHERE engagement_kind='deep_read'")
    r2 = _read_chat(s2, sp2, 0, start_para_index=r1["read_end"]["para_index"], start_char_offset=r1["read_end"]["char_offset"])
    assert not r2.get("has_more")
    assert [j["chapter_index"] for j in _jobs(s2, sp2)] == [0]


def test_s06_s07_s08_chat_autonomous_and_duplicate_reads(tmp_path):
    # S06: 普通聊天工具多次取文
    s, _, sp = _setup(tmp_path, chapters=[("第一章 对话", "丁" * 7000), ("第二章 自主", "戊" * 120)])
    record_chapter_opened(s, sp, 0, USER)
    r1 = _read_chat(s, sp, 0, from_saved_progress=False)
    with closing(connect(s.db_path)) as c, tx(c):
        c.execute("UPDATE reading_processing_records SET created_at='2026-01-01T00:00:00Z' WHERE engagement_kind='deep_read'")
    _read_chat(s, sp, 0, start_para_index=r1["read_end"]["para_index"], start_char_offset=r1["read_end"]["char_offset"])
    assert [j["chapter_index"] for j in _jobs(s, sp)] == [0]

    # S07: 自主唤醒工具多次取文（受单次字数上限 30 字截断，两轮共 60 字读完正文）
    s2, _, sp2 = _setup(tmp_path / "a", chapters=[("第一章 自主长文", "己" * 50)], free_reading=True)
    record_chapter_opened(s2, sp2, 0, USER)
    reading_autonomy_policy.update_policy(
        s2, "p_soren",
        {"enabled": True, "quiet_hours_respect": False, "per_session_char_limit": 30, "daily_char_limit": 200},
    )
    ctx1 = {"turn_id": "turn_wk_1", "source": "natural", "is_autonomous_wake": True}
    a1 = reading_tools.execute_tool(s2, "p_soren", "reading_read_range", {"space_id": sp2, "chapter_index": 0}, autonomy_ctx=ctx1)
    assert a1["has_more_in_chapter"] is True and _jobs(s2, sp2) == []
    ctx2 = {"turn_id": "turn_wk_2", "source": "natural", "is_autonomous_wake": True}
    a2 = reading_tools.execute_tool(
        s2, "p_soren", "reading_read_range",
        {"space_id": sp2, "chapter_index": 0, "start_para_index": a1["read_end"]["para_index"], "start_char_offset": a1["read_end"]["char_offset"]},
        autonomy_ctx=ctx2,
    )
    assert a2["has_more_in_chapter"] is False
    assert [j["chapter_index"] for j in _jobs(s2, sp2)] == [0]

    # S08: 重复取文不重复产生任务
    reading_reader.get_chapter(s, sp, 0, PARTNER)
    _read_chat(s, sp, 0, from_saved_progress=False)
    assert len(_jobs(s, sp)) == 1


def test_s09_s10_progress_only_and_existing_summary_preserved(tmp_path):
    s, book_id, sp = _setup(tmp_path)
    record_chapter_opened(s, sp, 0, USER)
    ch = reading_reader.get_chapter(s, sp, 0, USER)
    # S09: 伙伴仅保存完整进度、浏览目录、搜索、略读、看摘要，未调用 deep_read -> 0 任务
    reading_reader.update_progress(
        s, sp, PARTNER, chapter_index=0, para_index=ch["paragraphs"][-1]["para_index"],
        char_offset=len(ch["paragraphs"][-1]["text"]),
        read_spans=[[0, 0, ch["paragraphs"][-1]["para_index"], len(ch["paragraphs"][-1]["text"])]],
        mark_read=True,
    )
    reading_reader.get_toc(s, sp, PARTNER)
    reading_tools.execute_tool(s, "p_soren", "reading_search", {"space_id": sp, "query": "雨声"})
    reading_tools.execute_tool(s, "p_soren", "reading_get_context", {"space_id": sp, "query": "雨声"})
    reading_tools.execute_tool(s, "p_soren", "reading_list_notes", {"space_id": sp})
    with closing(connect(s.db_path)) as c, tx(c):
        reading_organizer.record_engagement(
            c, space_id=sp, book_id=book_id, version_id=ch["chapter"]["version_id"],
            round_number=1, actor_kind="persona", actor_id="p_soren",
            engagement_kind="skimmed", target_kind="chapter", target_id="0", chapter_index=0, detail={},
        )
    assert _jobs(s, sp) == []

    # S10: 已有有效摘要或人工修订时，伙伴读完不覆盖也不新建任务
    res = reading_summaries.generate_chapter_summary(
        s, sp, 0, USER, model_fn=lambda *_: {"content": '{"summary":"人工底稿"}'},
    )
    reading_summaries.update_chapter_summary(s, res["summary"]["id"], USER, {"summary_text": "手改终稿"})
    reading_reader.get_chapter(s, sp, 0, PARTNER)
    assert _jobs(s, sp) == []
    assert reading_summaries.list_chapter_summaries(s, sp, USER)[0]["summary_text"] == "手改终稿"


def test_s11_s12_s13_s14_s15_boundaries_and_worker_to_resume(tmp_path):
    # S11: allow_ahead 超前读完未开章节 -> 可整理，用户打开前隐藏
    s, _, sp = _setup(tmp_path, boundary_mode="independent", allow_ahead=True)
    reading_reader.get_chapter(s, sp, 1, PARTNER)
    assert [j["chapter_index"] for j in _jobs(s, sp)] == [1]
    # S14: 后台消费关闭 -> 仍入队但 0 调用
    assert worker.run_organize_worker_round(s, model_fn=lambda *_: pytest.fail("worker off"))["ran"] == 0
    # S15: 开启后台消费 -> 模拟模型生成摘要并真正进入伙伴续读与 get_context
    worker.set_worker_enabled(s, True)
    out = worker.run_organize_worker_round(s, model_fn=lambda *_: {"content": '{"summary":"伙伴超前摘要SECRET"}'})
    assert out["ran"] == 1 and out["results"][0]["status"] == "succeeded"
    assert not reading_summaries.list_chapter_summaries(s, sp, USER)
    assert "伙伴超前摘要SECRET" in json.dumps(reading_resume.build_resume_context(s, sp, PARTNER), ensure_ascii=False)
    ctx_res = reading_tools.execute_tool(s, "p_soren", "reading_get_context", {"space_id": sp, "chapter_start": 1, "chapter_end": 1})
    assert "伙伴超前摘要SECRET" in json.dumps(ctx_res, ensure_ascii=False)
    record_chapter_opened(s, sp, 1, USER)
    assert reading_summaries.list_chapter_summaries(s, sp, USER)[0]["summary_text"] == "伙伴超前摘要SECRET"

    # S12: 等待书签与关门锁限制生效
    s2, _, sp2 = _setup(tmp_path / "b")
    record_chapter_opened(s2, sp2, 0, USER)
    bm = reading_bookmarks.create_bookmark(s2, sp2, USER, para_index=1, char_offset=3, kind="wait")
    reading_reader.get_chapter(s2, sp2, 0, PARTNER)
    assert _jobs(s2, sp2) == []
    reading_bookmarks.release_bookmark(s2, bm["id"], USER)
    reading_door.set_manual_lock(s2, reason="休息")
    with pytest.raises(Forbidden):
        reading_reader.get_chapter(s2, sp2, 0, PARTNER)
    reading_door.open_door(s2)
    reading_reader.get_chapter(s2, sp2, 0, PARTNER)
    assert [j["chapter_index"] for j in _jobs(s2, sp2)] == [0]

    # S13: 自动整理关闭 -> 伙伴读完不产生任务
    s3, _, sp3 = _setup(tmp_path / "c", auto_enabled=False)
    record_chapter_opened(s3, sp3, 0, USER)
    reading_reader.get_chapter(s3, sp3, 0, PARTNER)
    assert _jobs(s3, sp3) == []


def test_s16_s17_s18_historical_backfill_isolation_and_regressions(tmp_path):
    # S16: 模拟升级前正式环境：已开启自动整理、无 meta 标记、ch0 多段 spans 完整、ch1 仅段落数无 spans、ch2 存在用户旧 queued 任务
    s, book_id, sp = _setup(
        tmp_path,
        chapters=[("第一章 遗漏", "第一段。\n第二段。"), ("第二章 无坐标", "旧记录无 spans。"), ("第三章 用户旧任务", "仅用户读过。")],
    )
    for ch in (0, 1, 2):
        record_chapter_opened(s, sp, ch, USER)
    c0 = reading_reader.get_chapter(s, sp, 0, USER)
    ver_id = c0["chapter"]["version_id"]
    p1, p2 = c0["paragraphs"][1], c0["paragraphs"][2]
    now = utcnow_iso()
    with closing(connect(s.db_path)) as conn, tx(conn):
        conn.execute("DELETE FROM meta WHERE key = ?", (queue.BACKFILL_META_PREFIX + sp,))
        for p in (p1, p2):
            reading_organizer.record_engagement(
                conn, space_id=sp, book_id=book_id, version_id=ver_id, round_number=1,
                actor_kind="persona", actor_id="p_soren", engagement_kind="deep_read",
                target_kind="chapter", target_id="0", chapter_index=0,
                detail={"paragraphs": 1, "spans": [[p["para_index"], 0, p["para_index"], len(p["text"])]]},
            )
        reading_organizer.record_engagement(
            conn, space_id=sp, book_id=book_id, version_id=ver_id, round_number=1,
            actor_kind="persona", actor_id="p_soren", engagement_kind="deep_read",
            target_kind="chapter", target_id="1", chapter_index=1,
            detail={"paragraphs": 2},
        )
        conn.execute(
            "INSERT INTO reading_organize_jobs (id, space_id, book_id, version_id, round_number, chapter_index, status, attempts, last_error, summary_id, created_at, updated_at) "
            "VALUES ('rojb_legacy_user', ?, ?, ?, 1, 2, 'queued', 0, '', NULL, ?, ?)",
            (sp, book_id, ver_id, now, now),
        )
    # 不关闭再开启开关：worker 首轮自动补扫 ch0，跳过无 spans 的 ch1，并清理旧用户 ch2 任务
    worker.set_worker_enabled(s, True)
    seen = []
    res = worker.run_organize_worker_round(s, max_jobs=5, model_fn=lambda *_: (seen.append(1) or {"content": '{"summary":"补扫摘要"}'}))
    assert res["ran"] == 1 and len(seen) == 1
    jobs = _jobs(s, sp)
    assert [(j["chapter_index"], j["status"]) for j in jobs] == [(0, "succeeded")]
    # 再次运行幂等不重复
    assert worker.run_organize_worker_round(s, max_jobs=5, model_fn=lambda *_: pytest.fail("duplicate backfill"))["ran"] == 0

    # S16b: 验证 get_auto_organize_state 也可独立触发一次性补扫（无需手动开关）
    s_ui, bid_ui, sp_ui = _setup(tmp_path / "ui", chapters=[("第一章 补扫UI", "界面补扫正文。")])
    record_chapter_opened(s_ui, sp_ui, 0, USER)
    c_ui = reading_reader.get_chapter(s_ui, sp_ui, 0, USER)
    with closing(connect(s_ui.db_path)) as conn, tx(conn):
        conn.execute("DELETE FROM meta WHERE key = ?", (queue.BACKFILL_META_PREFIX + sp_ui,))
        reading_organizer.record_engagement(
            conn, space_id=sp_ui, book_id=bid_ui, version_id=c_ui["chapter"]["version_id"], round_number=1,
            actor_kind="persona", actor_id="p_soren", engagement_kind="deep_read",
            target_kind="chapter", target_id="0", chapter_index=0,
            detail={"paragraphs": 1, "spans": [[1, 0, 1, len(c_ui["paragraphs"][1]["text"])]]},
        )
    assert [(j["chapter_index"], j["status"]) for j in _jobs(s_ui, sp_ui)] == [(0, "queued")]
    assert len(_jobs(s_ui, sp_ui)) == 1

    # S17: 不同书籍、人格、版本、轮次不串用记录
    with closing(connect(s.db_path)) as conn, tx(conn):
        conn.execute("INSERT INTO daily_personas (id, label, ai_persona, created_at, updated_at) VALUES ('p_other', '另一位', '伙伴', ?, ?)", (now, now))
    sp_other = reading_spaces.invite_persona_space(s, book_id, "p_other", boundary_mode="accompany")["id"]
    reading_organizer.acknowledge_organizer_disclosure(s, sp_other, USER)
    queue.set_auto_organize_enabled(s, sp_other, USER, True)
    record_chapter_opened(s, sp_other, 0, USER)
    assert _jobs(s, sp_other) == []
    reading_journal.start_reread_round(s, sp, USER, confirm=True)
    assert _jobs(s, sp) == []
    reading_import.retry_or_reparse_book(s, book_id)
    assert _jobs(s, sp) == []

    # S18: 手动整理、阶段摘要、A1-A4 私人批注统计均不受影响
    record_chapter_opened(s, sp, 0, USER)
    manual_sum = reading_summaries.generate_chapter_summary(s, sp, 0, USER, model_fn=lambda *_: {"content": '{"summary":"手动摘要"}'})
    assert manual_sum["summary"]["summary_text"] == "手动摘要"
    stage_sum = reading_summaries.generate_stage_summary(s, sp, 0, 1, USER, model_fn=lambda *_: {"content": '{"summary":"阶段摘要"}'})
    assert stage_sum["summary"]["summary_text"] == "阶段摘要"
    ch_now = reading_reader.get_chapter(s, sp, 0, USER)
    p_now = ch_now["paragraphs"][1]
    reading_highlights.create_highlight(
        s, sp, PARTNER,
        {"start_para_index": p_now["para_index"], "start_char_offset": 0, "end_para_index": p_now["para_index"], "end_char_offset": 2, "visibility": "private", "note_text": "私人感受"},
    )
    assert reading_traces.chapter_private_note_count_conn.__name__
    assert reading_reader.get_chapter(s, sp, 0, USER)["chapter"]["partner_private_note_count"] == 1


@pytest.mark.parametrize("action", ["release", "delete"])
def test_a5_04_wait_bookmark_release_and_delete_retrigger_backfill(tmp_path, action):
    """A5-04: 升级首次补扫被等待书签挡住，解除或删除等待书签后自动重获补扫机会（无需重读或重开开关）。"""
    s, _, sp = _setup(
        tmp_path,
        chapters=[("第一章 待解", "完整章节正文内容。"), ("第二章 半章", "甲" * 7000)],
        auto_enabled=False,
    )
    record_chapter_opened(s, sp, 0, USER)
    record_chapter_opened(s, sp, 1, USER)
    # 伙伴完整取完第 0 章、仅取前半第 1 章（均不保存进度）
    _read_chat(s, sp, 0, from_saved_progress=False)
    _read_chat(s, sp, 1, from_saved_progress=False)
    bm1 = reading_bookmarks.create_bookmark(s, sp, USER, para_index=1, char_offset=2, kind="wait")
    bm2 = reading_bookmarks.create_bookmark(s, sp, USER, para_index=1, char_offset=4, kind="wait")
    # 开启自动整理 -> 补扫标记已写入，但因等待书签存在仍为 0 任务
    queue.set_auto_organize_enabled(s, sp, USER, True)
    assert _jobs(s, sp) == []
    worker.set_worker_enabled(s, True)
    assert worker.run_organize_worker_round(s, model_fn=lambda *_: pytest.fail("blocked by wait"))["ran"] == 0

    def _remove(bm_id):
        if action == "release":
            reading_bookmarks.release_bookmark(s, bm_id, USER)
        else:
            reading_bookmarks.delete_bookmark(s, bm_id, USER)

    # 只移除一个等待书签时仍有另一个有效等待边界 -> 仍不得入队
    _remove(bm1["id"])
    assert _jobs(s, sp) == []
    assert worker.run_organize_worker_round(s, model_fn=lambda *_: pytest.fail("still blocked"))["ran"] == 0

    # 移除最后一个有效等待书签后 -> 无需重读或重开开关，立即补扫入队且仅处理第 0 章一次
    _remove(bm2["id"])
    calls = []
    res = worker.run_organize_worker_round(s, model_fn=lambda *_: (calls.append(1) or {"content": '{"summary":"解除等待后摘要"}'}))
    assert res["ran"] == 1 and len(calls) == 1
    assert [(j["chapter_index"], j["status"]) for j in _jobs(s, sp)] == [(0, "succeeded")]
    # 半章第 1 章不得入队；再次执行不重复生成
    assert worker.run_organize_worker_round(s, model_fn=lambda *_: pytest.fail("duplicate"))["ran"] == 0
    assert len(calls) == 1


def test_a5_03_highlight_idempotency_key_and_color_check(tmp_path):
    """A5-03: 相同幂等键重试仅创建一条；同键改色抛 Conflict；不同键同原句允许并存。"""
    from app.errors import Conflict

    s, _, sp = _setup(tmp_path)
    record_chapter_opened(s, sp, 0, USER)
    ch0 = reading_reader.get_chapter(s, sp, 0, USER)
    p = ch0["paragraphs"][1]
    base = {
        "style": "highlight",
        "color_key": "brass",
        "is_excerpt": False,
        "visibility": "space",
        "start_para_index": p["para_index"],
        "start_char_offset": 0,
        "end_para_index": p["para_index"],
        "end_char_offset": 4,
        "note_text": "同一条重试",
        "idempotency_key": "idem-a5-001",
    }
    h1 = reading_highlights.create_highlight(s, sp, USER, base)
    h2 = reading_highlights.create_highlight(s, sp, USER, base)
    assert h1["id"] == h2["id"]
    with pytest.raises(Conflict):
        reading_highlights.create_highlight(s, sp, USER, {**base, "color_key": "clay"})
    with pytest.raises(Conflict):
        reading_highlights.create_highlight(s, sp, USER, {**base, "note_text": "改了内容"})
    # 同原句新幂等键允许独立并存（不做全局原文去重）
    h3 = reading_highlights.create_highlight(s, sp, USER, {**base, "idempotency_key": "idem-a5-002", "note_text": "新的感想"})
    assert h3["id"] != h1["id"]
    assert len(reading_highlights.list_highlights(s, sp, USER)) == 2
