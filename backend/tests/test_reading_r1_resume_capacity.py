"""列车读书室 R1 综合验收：续读容量、轻量投影、渐进裁剪、设置 API、预览一致性与外层请求链。"""

from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from app.clock import utcnow_iso
from app.config import Settings, effective_reading_dir
from app.db import connect, init_db
from app.services import (
    daily_builtin_tools,
    reading_bookmarks,
    reading_door,
    reading_facts,
    reading_highlights,
    reading_import,
    reading_journal,
    reading_lookup,
    reading_memory_view,
    reading_organizer,
    reading_permissions,
    reading_reader,
    reading_resume,
    reading_resume_settings,
    reading_spaces,
    reading_summaries,
    reading_threads,
    reading_tools,
)
from app.services.reading_permissions import owner_reader, persona_reader

OWNER = owner_reader("owner")
PARTNER = persona_reader("p_soren")


def _sz(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))


def _assert_no_orphan_sources(resume: dict[str, Any]) -> None:
    retained_ids = (
        {x["id"] for x in resume["stage_summaries"]}
        | {x["id"] for x in resume["recent_chapter_summaries"]}
        | {x["id"] for x in resume["annotation_digests"]}
        | {x["id"] for x in resume["latest_journals"]}
        | {x["id"] for x in resume["facts"]}
    )
    for src in resume["sources"]:
        if "id" in src:
            assert src["id"] in retained_ids, f"Orphan source: {src}"


def _make_settings(tmp_path: Path) -> Settings:
    db_file = tmp_path / "r1.db"
    init_db(db_file)
    now = utcnow_iso()
    with closing(connect(db_file)) as conn:
        for pid, label in [("p_soren", "鸯青"), ("p_other", "顾舟")]:
            conn.execute(
                "INSERT INTO daily_personas (id, label, ai_persona, created_at, updated_at) "
                "VALUES (?, ?, '共读伙伴', ?, ?)",
                (pid, label, now, now),
            )
        conn.commit()
    s = Settings(
        root=tmp_path, db_path=db_file, projects_dir=tmp_path / "projects",
        artifacts_dir=tmp_path / "artifacts", daily_media_dir=tmp_path / "daily_media",
        owner_id="owner", owner_display_name="Owner", owner_timezone="Asia/Shanghai",
        api_host="127.0.0.1", api_port=0, worker_id="w-r1",
        frontend_dist=tmp_path / "dist", debug=False, api_token="t",
        max_upload_bytes=25 * 1024 * 1024, daily_media_max_request_bytes=40 * 1024 * 1024,
        daily_media_image_estimated_tokens=1024, reading_data_dir=tmp_path / "reading",
    )
    s.ensure_dirs()
    effective_reading_dir(s).mkdir(parents=True, exist_ok=True)
    return s


def _seed_book(s: Settings, name: str, chapter_count: int, *, mode: str = "accompany", allow_ahead: bool = False):
    raw = "\n".join(
        f"第{i+1}章 站台{i+1}\n这是第{i+1}章的脱敏正文段落，列车穿过山谷与薄雾，窗边的旧信封与灯影缓缓退去。" * 3
        for i in range(chapter_count)
    )
    imp = reading_import.import_book(s, filename=f"{name}.txt", raw=raw.encode("utf-8"))
    sp = reading_spaces.invite_persona_space(s, imp["book"]["id"], "p_soren", boundary_mode=mode, allow_ahead=allow_ahead)["id"]
    ch_paras: dict[int, dict[str, Any]] = {}
    for ci in range(chapter_count):
        reading_permissions.record_chapter_opened(s, sp, ci, OWNER)
        ch_paras[ci] = reading_reader.get_chapter(s, sp, ci, OWNER)["paragraphs"][-1]
    p_end = ch_paras[chapter_count - 1]
    reading_reader.update_progress(
        s, sp, OWNER, chapter_index=chapter_count - 1, para_index=p_end["para_index"],
        char_offset=len(p_end["text"]),
        read_spans=[[0, 0, p_end["para_index"], len(p_end["text"])]],
        mark_read=True, expected_revision=0,
    )
    reading_organizer.acknowledge_organizer_disclosure(s, sp, OWNER)
    return imp["book"]["id"], sp, ch_paras


def _seed_realistic_sample(s: Settings):
    """脱敏真实规模样本：6 书签、5 章摘要、30 事实、1 手记、3 批注摘要（优化前约 1.7 万字符）。"""
    book_id, sp, ch_paras = _seed_book(s, "realistic", 5)
    ch_texts = [
        ("第一章脱敏摘要：" + "列车在雨夜驶出旧站，旅人在窗边核对旧车票上的站名与日期。" * 8)[:210],
        ("第二章脱敏摘要：" + "众人抵达山腰中转站，站长提到十年前曾经停开过一班夜车。" * 8)[:220],
        ("第三章脱敏摘要：" + "信件的落款与旅人随身笔记吻合，两段看似无关的行程开始交叠。" * 8)[:225],
        ("第四章脱敏摘要：" + "雾散之后旧铁桥露出修补痕迹，档案柜缺页夹在旧时刻表中。" * 8)[:230],
        ("第五章脱敏摘要：" + "晚风吹过站台广播室，留言簿记录匿名来客去向，约定次日核对。" * 8)[:235],
    ]
    for ci in range(5):
        reading_summaries.generate_chapter_summary(
            s, sp, ci, OWNER,
            model_fn=lambda _p, _m, t=ch_texts[ci]: {"model": "mock-org", "content": json.dumps({"summary": t}, ensure_ascii=False)},
        )
    for fi in range(30):
        ch_i = fi % 5
        reading_facts.record_fact_version(s, sp, OWNER, {
            "entity_kind": "character" if fi % 2 == 0 else "event",
            "entity_name": f"角色{fi+1:02d}" if fi % 2 == 0 else f"事件{fi+1:02d}",
            "fact_key": f"关键记录{fi+1:02d}",
            "fact_value": ("脱敏事实描述，记录该人物或事件出现时的状态与变化。" * 3)[:32],
            "known_at_chapter": ch_i,
            "known_at_para": ch_paras[ch_i]["para_index"],
            "known_at_char": 0,
        })
    reading_journal.create_journal(s, sp, OWNER, {
        "title": "夜车停靠后的随记",
        "body": ("窗外的雨点渐渐小了，读到这里忽然觉得慢下来的节奏很好。" * 8)[:265],
        "visibility": "space",
    })
    hl0 = reading_highlights.create_highlight(
        s, sp, OWNER,
        {"start_para_index": ch_paras[0]["para_index"], "start_char_offset": 0, "end_para_index": ch_paras[0]["para_index"], "end_char_offset": 10, "visibility": "space", "note_text": "留着再看"},
    )
    reading_threads.add_reply(s, hl0["id"], OWNER, body="这班夜车真的停开过吗？", interaction_mode="leave_for_partner")
    for idx, ci in enumerate([1, 2]):
        reading_highlights.create_highlight(
            s, sp, OWNER,
            {"start_para_index": ch_paras[ci]["para_index"], "start_char_offset": 0, "end_para_index": ch_paras[ci]["para_index"], "end_char_offset": 12, "visibility": "space", "note_text": f"批注{idx+1}"},
        )
    for idx, ch_opt in enumerate([None, 0, 1]):
        dtxt = (f"第{idx+1}份脱敏批注摘要：" + "我们围绕车票日期、站长证词与人物犹豫展开了讨论。" * 8)[:270]
        reading_summaries.generate_annotation_digest(
            s, sp, OWNER, chapter_index=ch_opt,
            model_fn=lambda _p, _m, t=dtxt: {"model": "mock-org", "content": json.dumps({"digest": t}, ensure_ascii=False)},
        )
    for bi in range(6):
        is_wait = bi == 5
        p = ch_paras[4 if is_wait else bi]
        reading_bookmarks.create_bookmark(
            s, sp, OWNER, para_index=p["para_index"], char_offset=len(p["text"]) if is_wait else 0,
            kind="wait" if is_wait else "note",
            message=(f"脱敏书签留言{bi+1}：" + "这里我想先停下来想想，等你一起读到这里再聊。" * 6)[:145],
        )
    return book_id, sp, ch_paras


def test_realistic_sample_four_budgets_and_preview_parity(tmp_path: Path):
    s = _make_settings(tmp_path)
    _, sp, _ = _seed_realistic_sample(s)

    assert reading_resume_settings.get_resume_settings(s)["resume_max_chars"] == 16000
    results: dict[int, dict[str, Any]] = {}
    for b in (8000, 12000, 16000, 24000):
        reading_resume_settings.update_resume_settings(s, b)
        tool = reading_tools.execute_tool(s, "p_soren", "reading_get_context", {"space_id": sp})
        assert "pending_questions" not in tool
        assert "active_wait_bookmarks" not in tool
        assert "allowed_spans" not in tool["boundary"]
        res = tool["resume"]
        assert _sz(res) <= b
        _assert_no_orphan_sources(res)
        for bm in res["bookmarks"]:
            for gone in ("space_id", "book_id", "version_id", "idempotency_key", "arrived_notified_at"):
                assert gone not in bm
        mv = reading_memory_view.inspect_memory(s, sp)["preview"]
        assert mv["size"] == _sz(res)
        assert mv["tool_size"] == _sz(tool)
        assert mv["configured_budget"] == b
        results[b] = {"tool": tool, "resume": res, "mv": mv}

    # 16000 和 24000 档完整保留全部有效阅读材料
    for b in (16000, 24000):
        r = results[b]["resume"]
        assert r["budget_trimmed"] is False
        assert results[b]["mv"]["overall_status"] == "完整保留"
        assert len(r["recent_chapter_summaries"]) == 5
        assert len(r["facts"]) == 30
        assert len(r["latest_journals"]) == 1
        assert len(r["annotation_digests"]) == 3
        assert len(r["bookmarks"]) == 6
        assert len(r["pending_questions"]) == 1

    # 12000 档优于旧硬档位（保留 5 章全文、全部批注摘要与 >10 条事实）
    r12 = results[12000]["resume"]
    assert len(r12["recent_chapter_summaries"]) == 5
    assert len(r12["annotation_digests"]) == 3
    assert len(r12["facts"]) > 15
    assert r12.get("more_available", {}).get("facts", 0) > 0

    # 8000 档保留最新章节全文、手记、批注摘要、合理事实与查阅提示
    r8 = results[8000]["resume"]
    assert len(r8["recent_chapter_summaries"]) >= 2
    assert len(r8["recent_chapter_summaries"][-1]["summary_text"]) == 235
    assert len(r8["latest_journals"]) == 1
    assert len(r8["annotation_digests"]) >= 2
    assert len(r8["facts"]) >= 5
    assert "reading_get_context" in str(r8.get("more_available", {}).get("hint", ""))


def test_heavy_bookmarks_and_pending_never_starve_memories(tmp_path: Path):
    s = _make_settings(tmp_path)
    _, sp, ch_paras = _seed_book(s, "heavy", 4)
    for ci in range(4):
        reading_summaries.generate_chapter_summary(
            s, sp, ci, OWNER,
            model_fn=lambda _p, _m, c=ci: {"model": "org", "content": json.dumps({"summary": f"第{c+1}章核心剧情。" * 35}, ensure_ascii=False)},
        )
    reading_journal.create_journal(s, sp, OWNER, {"title": "关键手记", "body": "不能被书签挤掉。" * 15, "visibility": "space"})
    for bi in range(15):
        p = ch_paras[3 if bi == 0 else bi % 4]
        reading_bookmarks.create_bookmark(
            s, sp, OWNER, para_index=p["para_index"], char_offset=len(p["text"]) if bi == 0 else 0,
            kind="wait" if bi == 0 else "note", message=(f"书签{bi+1}：" + "留一段较长提醒文字。" * 16)[:220],
        )
    for qi in range(15):
        p = ch_paras[qi % 4]
        hl = reading_highlights.create_highlight(
            s, sp, OWNER,
            {"start_para_index": p["para_index"], "start_char_offset": 0, "end_para_index": p["para_index"], "end_char_offset": 8, "visibility": "space"},
        )
        reading_threads.add_reply(s, hl["id"], OWNER, body=(f"问题{qi+1}：" + "这里怎么理解？" * 20)[:180], interaction_mode="leave_for_partner")

    reading_resume_settings.update_resume_settings(s, 8000)
    res = reading_tools.execute_tool(s, "p_soren", "reading_get_context", {"space_id": sp})["resume"]
    assert _sz(res) <= 8000
    assert len(res["recent_chapter_summaries"]) >= 1
    assert len(res["latest_journals"]) == 1
    assert len(res["bookmarks"]) < 15
    assert len(res["pending_questions"]) < 15
    assert res.get("more_available")
    _assert_no_orphan_sources(res)


def test_long_book_candidate_caps_and_recency_sorting(tmp_path: Path):
    s = _make_settings(tmp_path)
    _, sp, ch_paras = _seed_book(s, "longbook", 12)
    for ci in range(12):
        reading_summaries.generate_chapter_summary(
            s, sp, ci, OWNER,
            model_fn=lambda _p, _m, c=ci: {"model": "org", "content": json.dumps({"summary": f"C{c:02d}_" + "长" * 1000}, ensure_ascii=False)},
        )
    for st_a, st_b in [(0, 2), (3, 5), (6, 8)]:
        reading_summaries.generate_stage_summary(
            s, sp, st_a, st_b, OWNER,
            model_fn=lambda _p, _m, a=st_a: {"model": "org", "content": json.dumps({"summary": f"S{a}_" + "阶" * 1800}, ensure_ascii=False)},
        )
    for fi in range(40):
        ch_i = fi % 12
        reading_facts.record_fact_version(s, sp, OWNER, {
            "entity_name": f"人{fi:02d}", "fact_key": "状态", "fact_value": f"F_CH{ch_i:02d}_{fi:02d}",
            "known_at_chapter": ch_i, "known_at_para": ch_paras[ch_i]["para_index"], "known_at_char": 0,
        })
    for ji in range(5):
        reading_journal.create_journal(s, sp, OWNER, {"title": f"手记{ji}", "body": f"J{ji}_" + "感" * 950, "visibility": "space"})
    for ci in (0, 2, 5, 9, 11):
        reading_highlights.create_highlight(
            s, sp, OWNER,
            {"start_para_index": ch_paras[ci]["para_index"], "start_char_offset": 0, "end_para_index": ch_paras[ci]["para_index"], "end_char_offset": 8, "visibility": "space", "note_text": f"讨论{ci}"},
        )
    for ci in (None, 2, 5, 9, 11):
        reading_summaries.generate_annotation_digest(
            s, sp, OWNER, chapter_index=ci,
            model_fn=lambda _p, _m, c=ci: {"model": "org", "content": json.dumps({"digest": f"D{c}_" + "讨" * 950}, ensure_ascii=False)},
        )

    full = reading_resume.build_resume_context(s, sp, PARTNER, max_chars=50000, log_skimmed=False, for_model=True)
    assert [c["chapter_index"] for c in full["recent_chapter_summaries"]] == list(range(4, 12))
    assert all(len(c["summary_text"]) <= 800 for c in full["recent_chapter_summaries"])
    assert all(len(st["summary_text"]) <= 1500 for st in full["stage_summaries"])
    assert len(full["latest_journals"]) == 3 and all(len(j["body"]) <= 800 for j in full["latest_journals"])
    assert len(full["annotation_digests"]) == 3 and all(len(d["digest_text"]) <= 800 for d in full["annotation_digests"])
    assert any(d["chapter_index"] is None for d in full["annotation_digests"])
    assert any(d["chapter_index"] == 11 for d in full["annotation_digests"])
    assert len(full["facts"]) == 30
    assert full["facts"][0]["known_at_chapter"] == 11


def test_fallback_statuses_privacy_and_isolation(tmp_path: Path):
    s = _make_settings(tmp_path)
    book_id, sp, ch_paras = _seed_book(s, "privacy", 2)
    # 尚无摘要 -> 原文回退 + 无可用记忆分类可见
    mv0 = reading_memory_view.inspect_memory(s, sp)["preview"]
    assert mv0["fallback"]
    cat_map = {c["key"]: c["status"] for c in mv0["categories"]}
    assert cat_map["recent_chapter_summaries"] == "无可用记忆"
    assert cat_map["fallback_excerpts"] == "完整保留"

    # 私密手记（用户 & 人格）和超前内容隔离
    reading_journal.create_journal(s, sp, OWNER, {"title": "用户私密", "body": "USER_PRIV_J_SECRET", "visibility": "private"})
    reading_journal.create_journal(s, sp, PARTNER, {"title": "伙伴私密", "body": "PARTNER_PRIV_J_SECRET", "visibility": "private"})
    ctx = reading_tools.execute_tool(s, "p_soren", "reading_get_context", {"space_id": sp})
    assert "USER_PRIV_J_SECRET" not in json.dumps(ctx, ensure_ascii=False)
    def counts():
        with closing(connect(s.db_path)) as conn:
            return [conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in (
                "reading_activity_sessions", "reading_processing_records", "reading_progress",
            )]
    before = counts()
    mv = reading_memory_view.inspect_memory(s, sp)
    assert counts() == before
    assert "PARTNER_PRIV_J_SECRET" not in json.dumps(mv, ensure_ascii=False)
    assert mv["preview"]["has_hidden_in_budget"] is True

    # 独立超前：人格可见第二章，但用户未打开时预览不泄露原文
    b2 = reading_import.import_book(s, filename="ahead2.txt", raw="第一章 开头\n普通。\n第二章 尾声\nAHEAD_SECRET_99".encode("utf-8"))["book"]["id"]
    sp2 = reading_spaces.invite_persona_space(s, b2, "p_soren", boundary_mode="independent", allow_ahead=True)["id"]
    reading_permissions.record_chapter_opened(s, sp2, 0, OWNER)
    p_ahead = reading_reader.get_chapter(s, sp2, 1, PARTNER)["paragraphs"][1]
    reading_journal.create_journal(s, sp2, PARTNER, {"title": "超前感想", "body": "AHEAD_JOURNAL_SECRET", "anchor_chapter_index": 1, "anchor_para_index": p_ahead["para_index"]})
    mv2 = reading_memory_view.inspect_memory(s, sp2)
    assert "AHEAD_SECRET_99" not in json.dumps(mv2, ensure_ascii=False)
    assert "AHEAD_JOURNAL_SECRET" not in json.dumps(mv2, ensure_ascii=False)

    # 跨书/轮次/关门锁
    reading_journal.start_reread_round(s, sp, OWNER, confirm=True)
    ctx_r2 = reading_tools.execute_tool(s, "p_soren", "reading_get_context", {"space_id": sp})
    assert "PARTNER_PRIV_J_SECRET" not in json.dumps(ctx_r2, ensure_ascii=False)
    reading_door.set_manual_lock(s, reason="休息")
    mv_locked = reading_memory_view.inspect_memory(s, sp)
    assert mv_locked["preview"] is None and mv_locked["settings"]["resume_max_chars"] == 16000


def test_settings_api_persistence_and_lookup_independence(client, settings):
    # API 默认 16000，非法值拒绝，切换后持久化
    g = client.get("/api/reading/resume-settings")
    assert g.status_code == 200 and g.json()["resume_max_chars"] == 16000
    assert client.put("/api/reading/resume-settings", json={"resume_max_chars": 9999}).status_code == 422
    assert client.put("/api/reading/resume-settings", json={"resume_max_chars": 24000}).status_code == 200
    assert reading_resume_settings.get_resume_max_chars(settings) == 24000
    assert client.get("/api/reading/resume-settings").json()["resume_max_chars"] == 24000

    # 切换全局续读容量不影响 lookup 独立 6000 字 / 8 条分页常量
    assert reading_lookup.LOOKUP_MAX_CHARS == 6000
    assert reading_lookup.LOOKUP_PAGE_SIZE == 8
    assert reading_lookup.AUTO_HINT_MAX_CHARS == 1500
    assert reading_tools.CHAT_READ_MAX_CHARS == 6000


def test_outer_tool_loop_delivers_full_context_and_small_window_cap(client, settings, monkeypatch):
    from test_daily_builtin_tools import _call, _model, _result, _send, _setup
    from app.services import reading_resume_settings as rrs

    conv = _setup(client, monkeypatch)
    with closing(connect(settings.db_path)) as c:
        pid = c.execute("SELECT persona_id FROM daily_conversations WHERE id=?", (conv,)).fetchone()[0]
    raw = "\n".join(f"第{i+1}章 章{i+1}\n内容段落{i+1}，旅途继续。" for i in range(5))
    imp = reading_import.import_book(settings, filename="loop.txt", raw=raw.encode("utf-8"))
    sp = reading_spaces.invite_persona_space(settings, imp["book"]["id"], pid, boundary_mode="accompany")["id"]
    for ci in range(5):
        reading_permissions.record_chapter_opened(settings, sp, ci, OWNER)
    ch4 = reading_reader.get_chapter(settings, sp, 4, OWNER)["paragraphs"][-1]
    reading_reader.update_progress(
        settings, sp, OWNER, chapter_index=4, para_index=ch4["para_index"], char_offset=len(ch4["text"]),
        read_spans=[[0, 0, ch4["para_index"], len(ch4["text"])]], mark_read=True, expected_revision=0,
    )
    reading_organizer.acknowledge_organizer_disclosure(settings, sp, OWNER)
    for ci in range(5):
        reading_summaries.generate_chapter_summary(
            settings, sp, ci, OWNER,
            model_fn=lambda _p, _m, c=ci: {"model": "org", "content": json.dumps({"summary": f"LOOP_CH{c}_" + "摘" * 240}, ensure_ascii=False)},
        )
    for fi in range(30):
        reading_facts.record_fact_version(settings, sp, OWNER, {
            "entity_name": f"人物{fi:02d}", "fact_key": "键", "fact_value": "值" * 35,
            "known_at_chapter": fi % 5, "known_at_para": (fi % 5) * 2 + 1, "known_at_char": 0,
        })

    # 16000 与 24000 档经由真实 daily_tool_loop 组装到发往模型的 messages 中，完整无截断无折叠
    for budget in (16000, 24000):
        rrs.update_resume_settings(settings, budget)
        seen = _model(monkeypatch, [[_call(daily_builtin_tools.CALL_TOOL, {
            "tool_name": "reading_get_context", "arguments": {"space_id": sp},
        }) | {"id": f"ctx-{budget}"}]])
        _send(client, conv, key=f"r1-ctx-{budget}")
        payload = _result(seen, f"ctx-{budget}")
        assert payload["ok"] is True
        inner = payload["result"]
        assert "pending_questions" not in inner and "active_wait_bookmarks" not in inner
        assert "[已折叠" not in json.dumps(inner, ensure_ascii=False)
        assert len(inner["resume"]["recent_chapter_summaries"]) == 5
        assert len(inner["resume"]["facts"]) == 30

    # 小窗口模型轻量兼容：28000 tokens -> 生效预算自动收紧至 8000
    monkeypatch.setattr("app.model_profiles.get_chat_profile", lambda _s, _r: {"max_input_tokens": 28000, "model": "small-ctx"})
    eff, meta = rrs.resolve_effective_resume_budget(settings, pid, configured_budget=24000)
    assert eff == 8000 and meta["capped_by_model_window"] is True


def _paginate_lookup(s: Settings, persona_id: str, sp: str, **query: Any) -> list[dict[str, Any]]:
    seen_ids: set[str] = set()
    items: list[dict[str, Any]] = []
    offset = 0
    for _ in range(30):
        page = reading_tools.execute_tool(
            s, persona_id, "reading_get_context", {"space_id": sp, **query, "offset": offset},
        )
        assert len(page["items"]) <= 8
        assert _sz(page) <= 6000
        for it in page["items"]:
            assert it["id"] not in seen_ids, f"Duplicate lookup item: {it['id']}"
            seen_ids.add(it["id"])
            items.append(it)
        if page["next_offset"] is None:
            return items
        offset = int(page["next_offset"])
    raise AssertionError("Lookup pagination did not terminate")


def test_r1_wrapup_40_wait_bookmarks_paginated_lookup_no_preview(tmp_path: Path):
    s = _make_settings(tmp_path)
    _, sp, ch_paras = _seed_book(s, "bm40", 5)
    for ci in range(5):
        reading_summaries.generate_chapter_summary(
            s, sp, ci, OWNER,
            model_fn=lambda _p, _m, c=ci: {"model": "org", "content": json.dumps({"summary": f"第{c+1}章核心剧情。" * 24}, ensure_ascii=False)},
        )
    reading_journal.create_journal(s, sp, OWNER, {"title": "手记", "body": "保留的感想。" * 10, "visibility": "space"})
    p_end = ch_paras[4]
    created_ids: list[str] = []
    for i in range(40):
        bm = reading_bookmarks.create_bookmark(
            s, sp, OWNER, para_index=p_end["para_index"], char_offset=len(p_end["text"]),
            kind="wait", message=(f"WAIT_BM_{i:02d}_" + "请等我一起读到这里再展开讨论。" * 6)[:160],
        )
        created_ids.append(bm["id"])
    # 另建一条已解除书签，确认不会被翻出
    rel_bm = reading_bookmarks.create_bookmark(
        s, sp, OWNER, para_index=ch_paras[0]["para_index"], char_offset=0,
        kind="note", message="RELEASED_BM_SHOULD_HIDE",
    )
    reading_bookmarks.release_bookmark(s, rel_bm["id"], OWNER)

    reading_resume_settings.update_resume_settings(s, 8000)
    ctx = reading_tools.execute_tool(s, "p_soren", "reading_get_context", {"space_id": sp})
    res = ctx["resume"]
    assert _sz(res) <= 8000
    assert len(res["bookmarks"]) <= 3
    more = res["more_available"]
    assert more["bookmarks"] == 40 - len(res["bookmarks"])
    assert 'kind="bookmarks"' in more["hint"]
    assert "reading_list_notes" not in more["hint"]

    # 按提示分页翻查全部 40 条，零重复、零遗漏、无 quote_preview
    items = _paginate_lookup(s, "p_soren", sp, kind="bookmarks")
    assert len(items) == 40
    assert {it["id"] for it in items} == set(created_ids)
    assert rel_bm["id"] not in {it["id"] for it in items}
    for it in items:
        assert "quote_preview" not in it
        assert it["kind"] == "bookmark" and it["bookmark_kind"] == "wait"
        assert it["status"] == "active" and "WAIT_BM_" in it["text"]

    # kind=bookmarks 不接受 person 参数
    from app.errors import InvalidRequest
    with pytest.raises(InvalidRequest):
        reading_tools.execute_tool(s, "p_soren", "reading_get_context", {"space_id": sp, "kind": "bookmarks", "person": "张三"})


def test_r1_wrapup_35_pending_questions_exceed_20_and_30_limits(tmp_path: Path):
    s = _make_settings(tmp_path)
    _, sp, ch_paras = _seed_book(s, "pq35", 5)
    for ci in range(5):
        reading_summaries.generate_chapter_summary(
            s, sp, ci, OWNER,
            model_fn=lambda _p, _m, c=ci: {"model": "org", "content": json.dumps({"summary": f"第{c+1}章剧情。" * 20}, ensure_ascii=False)},
        )
    expected: dict[str, str] = {}
    for i in range(35):
        p = ch_paras[i % 5]
        hl = reading_highlights.create_highlight(
            s, sp, OWNER,
            {"start_para_index": p["para_index"], "start_char_offset": 0, "end_para_index": p["para_index"], "end_char_offset": 8, "visibility": "space"},
        )
        rep = reading_threads.add_reply(
            s, hl["id"], OWNER, body=(f"PENDING_Q_{i:02d}_" + "你觉得这个伏笔后来会怎么回收？" * 4)[:130],
            interaction_mode="leave_for_partner",
        )
        expected[rep["id"]] = hl["id"]

    # 8000 档裁剪后提示必须指向 kind="pending_questions"，绝不提示 reading_list_notes
    reading_resume_settings.update_resume_settings(s, 8000)
    r8 = reading_tools.execute_tool(s, "p_soren", "reading_get_context", {"space_id": sp})["resume"]
    assert _sz(r8) <= 8000
    assert r8["more_available"]["pending_questions"] == 35 - len(r8["pending_questions"])
    assert 'kind="pending_questions"' in r8["more_available"]["hint"]
    assert "reading_list_notes" not in r8["more_available"]["hint"]

    # 16000 档下续读包仍保持 <=20 有限候选，但精确告知尚有 15 条可继续翻查
    reading_resume_settings.update_resume_settings(s, 16000)
    r16 = reading_tools.execute_tool(s, "p_soren", "reading_get_context", {"space_id": sp})["resume"]
    assert len(r16["pending_questions"]) == 20
    assert r16["more_available"]["pending_questions"] == 15
    assert 'kind="pending_questions"' in r16["more_available"]["hint"]

    # 按提示翻查全部 35 条（包含超过 30 的末尾条目），零重复零遗漏，且可直接回复
    prog_before = reading_reader.get_progress(s, sp, PARTNER)["self"]
    items = _paginate_lookup(s, "p_soren", sp, kind="pending_questions")
    assert len(items) == 35
    assert {it["id"]: it["highlight_id"] for it in items} == expected
    assert all("PENDING_Q_" in it["text"] and it["reply_state"] == "pending_partner" for it in items)
    assert reading_reader.get_progress(s, sp, PARTNER)["self"] == prog_before

    # 确认第 35 条（PENDING_Q_34_）存在于翻查结果中，并直接通过 highlight_id 回复，确认立即从待回复中移除
    last_item = next(it for it in items if "PENDING_Q_34_" in it["text"])
    reading_tools.execute_tool(
        s, "p_soren", "reading_write_note",
        {"space_id": sp, "highlight_id": last_item["highlight_id"], "body": "我觉得伏笔会在终章回应。"},
    )
    after_items = _paginate_lookup(s, "p_soren", sp, kind="pending_questions")
    assert len(after_items) == 34
    assert last_item["id"] not in {it["id"] for it in after_items}


def test_r1_wrapup_invisible_pending_never_shadows_visible_and_isolates_scopes(tmp_path: Path):
    s = _make_settings(tmp_path)
    book_id, sp, ch_paras = _seed_book(s, "shadow", 4, mode="independent", allow_ahead=True)
    # 仅开放第 0 章（第 1-3 章对用户未开放；再插等待书签卡在第 0 章末尾使第 1 章对人格不可见）
    with closing(connect(s.db_path)) as conn:
        conn.execute("DELETE FROM reading_opened_chapters WHERE space_id = ? AND chapter_index >= 1", (sp,))
        conn.commit()
    p0_end = ch_paras[0]
    reading_bookmarks.create_bookmark(
        s, sp, OWNER, para_index=p0_end["para_index"], char_offset=len(p0_end["text"]),
        kind="wait", message="WAIT_CAP_CH0",
    )
    # 第 1 章的 note 书签在等待书签之后，对人格不可见
    reading_bookmarks.create_bookmark(
        s, sp, OWNER, para_index=ch_paras[1]["para_index"], char_offset=0,
        kind="note", message="HIDDEN_NOTE_BM_CH1",
    )

    # 先插 32 条不可见/无效待回复（早于后续可见留言）
    for i in range(32):
        mode = i % 6
        if mode == 0:
            # 位于等待书签之后的未开放章节
            hl = reading_highlights.create_highlight(
                s, sp, OWNER,
                {"start_para_index": ch_paras[2]["para_index"], "start_char_offset": 0, "end_para_index": ch_paras[2]["para_index"], "end_char_offset": 6, "visibility": "space"},
            )
            reading_threads.add_reply(s, hl["id"], OWNER, body=f"SHADOW_WAIT_{i}", interaction_mode="leave_for_partner")
        elif mode == 1:
            # 私人划线
            hl = reading_highlights.create_highlight(
                s, sp, OWNER,
                {"start_para_index": ch_paras[0]["para_index"], "start_char_offset": 0, "end_para_index": ch_paras[0]["para_index"], "end_char_offset": 6, "visibility": "private"},
            )
            with closing(connect(s.db_path)) as conn:
                conn.execute(
                    "INSERT INTO reading_annotations (id, highlight_id, space_id, book_id, round_number, author_kind, author_id, body, visibility, reply_state, pending_for_persona_id, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, 1, 'user', 'owner', ?, 'space', 'pending_partner', 'p_soren', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
                    (f"ann_priv_hl_{i}", hl["id"], sp, book_id, f"SHADOW_PRIV_HL_{i}"),
                )
                conn.commit()
        elif mode == 2:
            # 私人回复
            hl = reading_highlights.create_highlight(
                s, sp, OWNER,
                {"start_para_index": ch_paras[0]["para_index"], "start_char_offset": 0, "end_para_index": ch_paras[0]["para_index"], "end_char_offset": 6, "visibility": "space"},
            )
            with closing(connect(s.db_path)) as conn:
                conn.execute(
                    "INSERT INTO reading_annotations (id, highlight_id, space_id, book_id, round_number, author_kind, author_id, body, visibility, reply_state, pending_for_persona_id, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, 1, 'user', 'owner', ?, 'private', 'pending_partner', 'p_soren', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
                    (f"ann_priv_rep_{i}", hl["id"], sp, book_id, f"SHADOW_PRIV_REP_{i}"),
                )
                conn.commit()
        elif mode == 3:
            # 已删除回复
            hl = reading_highlights.create_highlight(
                s, sp, OWNER,
                {"start_para_index": ch_paras[0]["para_index"], "start_char_offset": 0, "end_para_index": ch_paras[0]["para_index"], "end_char_offset": 6, "visibility": "space"},
            )
            rep = reading_threads.add_reply(s, hl["id"], OWNER, body=f"SHADOW_DEL_{i}", interaction_mode="leave_for_partner")
            with closing(connect(s.db_path)) as conn:
                conn.execute("UPDATE reading_annotations SET deleted_at = '2026-01-01T00:01:00Z' WHERE id = ?", (rep["id"],))
                conn.commit()
        elif mode == 4:
            # 已回复（非 pending_partner）
            hl = reading_highlights.create_highlight(
                s, sp, OWNER,
                {"start_para_index": ch_paras[0]["para_index"], "start_char_offset": 0, "end_para_index": ch_paras[0]["para_index"], "end_char_offset": 6, "visibility": "space"},
            )
            reading_threads.add_reply(s, hl["id"], OWNER, body=f"SHADOW_DONE_{i}", interaction_mode="note")
        else:
            # 其他人格 / 其他轮次
            hl = reading_highlights.create_highlight(
                s, sp, OWNER,
                {"start_para_index": ch_paras[0]["para_index"], "start_char_offset": 0, "end_para_index": ch_paras[0]["para_index"], "end_char_offset": 6, "visibility": "space"},
            )
            with closing(connect(s.db_path)) as conn:
                conn.execute(
                    "INSERT INTO reading_annotations (id, highlight_id, space_id, book_id, round_number, author_kind, author_id, body, visibility, reply_state, pending_for_persona_id, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, 'user', 'owner', ?, 'space', 'pending_partner', ?, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
                    (f"ann_other_{i}", hl["id"], sp, book_id, 1 if i % 2 == 0 else 2, f"SHADOW_OTHER_{i}", "p_other" if i % 2 == 0 else "p_soren"),
                )
                conn.commit()

    # 再插入 10 条合法可见待回复
    visible_ids: set[str] = set()
    for i in range(10):
        hl = reading_highlights.create_highlight(
            s, sp, OWNER,
            {"start_para_index": ch_paras[0]["para_index"], "start_char_offset": 0, "end_para_index": ch_paras[0]["para_index"], "end_char_offset": 6, "visibility": "space"},
        )
        rep = reading_threads.add_reply(s, hl["id"], OWNER, body=f"VISIBLE_OK_{i:02d}", interaction_mode="leave_for_partner")
        visible_ids.add(rep["id"])

    # 普通续读包和分页翻查都必须完整拿到 10 条可见留言，且零泄露 SHADOW_* 或 HIDDEN_NOTE_BM_CH1
    res = reading_tools.execute_tool(s, "p_soren", "reading_get_context", {"space_id": sp})["resume"]
    assert {q["id"] for q in res["pending_questions"]} == visible_ids
    assert "SHADOW_" not in json.dumps(res, ensure_ascii=False)

    pq_items = _paginate_lookup(s, "p_soren", sp, kind="pending_questions")
    assert {it["id"] for it in pq_items} == visible_ids
    assert "SHADOW_" not in json.dumps(pq_items, ensure_ascii=False)

    bm_items = _paginate_lookup(s, "p_soren", sp, kind="bookmarks")
    assert "HIDDEN_NOTE_BM_CH1" not in json.dumps(bm_items, ensure_ascii=False)
    assert any("WAIT_CAP_CH0" in it["text"] for it in bm_items)


def test_r1_final_full_text_bookmarks_pending_and_oversized_paging(tmp_path: Path):
    s = _make_settings(tmp_path)
    book_id, sp, ch_paras = _seed_book(s, "fulltxt", 3)
    p0 = ch_paras[0]

    # 1. 450 字书签（末尾带独特标记）+ 共 12 条长书签分页不重复不遗漏
    bm_ids: dict[str, str] = {}
    for i in range(12):
        tail = f"BM_TAIL_MARK_{i:02d}"
        msg = (f"BM_HEAD_{i:02d}_" + "这段书签留言包含较长的阅读感想与具体疑问，" * 22)[:450 - len(tail)] + tail
        bm = reading_bookmarks.create_bookmark(
            s, sp, OWNER, para_index=ch_paras[2]["para_index"], char_offset=len(ch_paras[2]["text"]), kind="wait", message=msg,
        )
        bm_ids[bm["id"]] = tail

    bm_items = _paginate_lookup(s, "p_soren", sp, kind="bookmarks")
    assert len(bm_items) == 12
    assert {it["id"] for it in bm_items} == set(bm_ids.keys())
    for it in bm_items:
        assert len(it["text"]) == 450
        assert it["text"].endswith(bm_ids[it["id"]])
        assert "quote_preview" not in it

    # 2. 1200 字待回复留言（末尾带标记）完整返回；普通关键词查阅仍保持 260 字节选
    hl = reading_highlights.create_highlight(
        s, sp, OWNER,
        {"start_para_index": p0["para_index"], "start_char_offset": 0, "end_para_index": p0["para_index"], "end_char_offset": 8, "visibility": "space"},
    )
    pq_tail = "LONG_PQ_TAIL_MARKER_1200"
    pq_body = ("LONG_PQ_HEAD_" + "这是放在待回复留言中的详细问题背景与多段思考，" * 60)[:1200 - len(pq_tail)] + pq_tail
    rep_1200 = reading_threads.add_reply(s, hl["id"], OWNER, body=pq_body, interaction_mode="leave_for_partner")

    pq_items = _paginate_lookup(s, "p_soren", sp, kind="pending_questions")
    assert len(pq_items) == 1 and pq_items[0]["id"] == rep_1200["id"]
    assert len(pq_items[0]["text"]) == 1200 and pq_items[0]["text"].endswith(pq_tail)

    kw_page = reading_tools.execute_tool(s, "p_soren", "reading_get_context", {"space_id": sp, "keyword": "LONG_PQ_HEAD_"})
    assert len(kw_page["items"]) == 1 and len(kw_page["items"][0]["text"]) == 260

    # 3. 3 条接近 3000 字上限（2900 字）的合法留言 + 1 条 7000 字极端库内记录 -> 无空页死循环、无漏项
    expected_long: dict[str, int] = {rep_1200["id"]: 1200}
    for i in range(3):
        t_mark = f"NEAR3K_END_{i}"
        body = (f"NEAR3K_START_{i}_" + "接近合法上限的长留言内容用于验证分页前进。" * 160)[:2900 - len(t_mark)] + t_mark
        r = reading_threads.add_reply(s, hl["id"], OWNER, body=body, interaction_mode="leave_for_partner")
        expected_long[r["id"]] = 2900
    with closing(connect(s.db_path)) as conn:
        conn.execute(
            "INSERT INTO reading_annotations (id, highlight_id, space_id, book_id, round_number, author_kind, author_id, body, visibility, reply_state, pending_for_persona_id, created_at, updated_at) "
            "VALUES ('ann_extreme_7k', ?, ?, ?, 1, 'user', 'owner', ?, 'space', 'pending_partner', 'p_soren', '2027-01-01T00:00:00Z', '2027-01-01T00:00:00Z')",
            (hl["id"], sp, book_id, "EXTREME_7K_" + "超长" * 3500),
        )
        conn.commit()
    all_items = _paginate_lookup(s, "p_soren", sp, kind="pending_questions")
    assert len(all_items) == 5
    by_id = {it["id"]: it for it in all_items}
    assert set(by_id.keys()) == set(expected_long.keys()) | {"ann_extreme_7k"}
    for rid, length in expected_long.items():
        assert len(by_id[rid]["text"]) == length
        assert not by_id[rid].get("truncated")
    ext = by_id["ann_extreme_7k"]
    assert ext["truncated"] is True and ext["full_chars"] == len("EXTREME_7K_" + "超长" * 3500)
    assert ext["text"].startswith("EXTREME_7K_") and ext["text"].endswith("…")


def test_r1_final_parent_id_single_resolution_and_compat(tmp_path: Path):
    s = _make_settings(tmp_path)
    book_id, sp, ch_paras = _seed_book(s, "single_reply", 2)
    p0 = ch_paras[0]

    # 同一划线下 2 条待回复留言
    hl_a = reading_highlights.create_highlight(
        s, sp, OWNER,
        {"start_para_index": p0["para_index"], "start_char_offset": 0, "end_para_index": p0["para_index"], "end_char_offset": 8, "visibility": "space"},
    )
    q1 = reading_threads.add_reply(s, hl_a["id"], OWNER, body="第一个问题", interaction_mode="leave_for_partner")
    q2 = reading_threads.add_reply(s, hl_a["id"], OWNER, body="第二个问题", interaction_mode="leave_for_partner")

    # 另一条划线 / 另一人格 / 另一轮次上的待回复（不得被误更新）
    hl_b = reading_highlights.create_highlight(
        s, sp, OWNER,
        {"start_para_index": ch_paras[1]["para_index"], "start_char_offset": 0, "end_para_index": ch_paras[1]["para_index"], "end_char_offset": 8, "visibility": "space"},
    )
    q_other_hl = reading_threads.add_reply(s, hl_b["id"], OWNER, body="另一条划线的问题", interaction_mode="leave_for_partner")
    with closing(connect(s.db_path)) as conn:
        conn.execute(
            "INSERT INTO reading_annotations (id, highlight_id, space_id, book_id, round_number, author_kind, author_id, body, visibility, reply_state, pending_for_persona_id, created_at, updated_at) "
            "VALUES ('ann_p_other', ?, ?, ?, 1, 'user', 'owner', '其他人格问题', 'space', 'pending_partner', 'p_other', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'),"
            "       ('ann_r_other', ?, ?, ?, 2, 'user', 'owner', '其他轮次问题', 'space', 'pending_partner', 'p_soren', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
            (hl_a["id"], sp, book_id, hl_a["id"], sp, book_id),
        )
        conn.commit()

    prog_before = reading_reader.get_progress(s, sp, PARTNER)["self"]
    # 明确指定 parent_id=q1["id"] 回复 -> 只结清 q1，q2 与其他目标保持 pending_partner
    reading_tools.execute_tool(
        s, "p_soren", "reading_write_note",
        {"space_id": sp, "highlight_id": hl_a["id"], "parent_id": q1["id"], "body": "先答第一个"},
    )
    pq_after_1 = _paginate_lookup(s, "p_soren", sp, kind="pending_questions")
    assert {it["id"] for it in pq_after_1} == {q2["id"], q_other_hl["id"]}
    resume_after_1 = reading_tools.execute_tool(s, "p_soren", "reading_get_context", {"space_id": sp})["resume"]
    assert {q["id"] for q in resume_after_1["pending_questions"]} == {q2["id"], q_other_hl["id"]}
    assert reading_reader.get_progress(s, sp, PARTNER)["self"] == prog_before

    # 再回复 q2 -> hl_a 下的待回复清空，仅剩 hl_b 的 q_other_hl
    reading_tools.execute_tool(
        s, "p_soren", "reading_write_note",
        {"space_id": sp, "highlight_id": hl_a["id"], "parent_id": q2["id"], "body": "再答第二个"},
    )
    pq_after_2 = _paginate_lookup(s, "p_soren", sp, kind="pending_questions")
    assert [it["id"] for it in pq_after_2] == [q_other_hl["id"]]

    # 确认其他人格与其他轮次未受影响
    with closing(connect(s.db_path)) as conn:
        states = dict(conn.execute(
            "SELECT id, reply_state FROM reading_annotations WHERE id IN ('ann_p_other', 'ann_r_other')",
        ).fetchall())
    assert states == {"ann_p_other": "pending_partner", "ann_r_other": "pending_partner"}

    # 旧行为兼容：同一划线下 2 条待回复留言，不传 parent_id 回复时仍结清整条划线本轮待回复
    c1 = reading_threads.add_reply(s, hl_b["id"], OWNER, body="整串问题一", interaction_mode="leave_for_partner")
    c2 = reading_threads.add_reply(s, hl_b["id"], OWNER, body="整串问题二", interaction_mode="leave_for_partner")
    assert {it["id"] for it in _paginate_lookup(s, "p_soren", sp, kind="pending_questions")} == {q_other_hl["id"], c1["id"], c2["id"]}
    reading_tools.execute_tool(
        s, "p_soren", "reading_write_note",
        {"space_id": sp, "highlight_id": hl_b["id"], "body": "统一回应这处讨论"},
    )
    assert _paginate_lookup(s, "p_soren", sp, kind="pending_questions") == []
