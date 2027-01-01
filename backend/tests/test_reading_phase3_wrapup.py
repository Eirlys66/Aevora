"""列车读书室第三期收尾回归测试（P3-02 至 P3-07 全覆盖，含模型输入捕获与完整人格工具返回值审计）。"""

from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from app.clock import utcnow_iso
from app.config import Settings, effective_reading_dir
from app.db import connect, tx, init_db
from app.errors import Conflict
from app.services import (
    reading_auto_organize,
    reading_bookmarks,
    reading_facts,
    reading_highlights,
    reading_import,
    reading_journal,
    reading_organizer,
    reading_reader,
    reading_spaces,
    reading_summaries,
    reading_threads,
    reading_tools,
)
from app.services import reading_permissions
from app.services.reading_permissions import owner_reader, persona_reader


def _make_settings(tmp_path: Path) -> Settings:
    db_file = tmp_path / "p3_wrapup.db"
    init_db(db_file)
    now = utcnow_iso()
    with closing(connect(db_file)) as conn:
        conn.execute(
            "INSERT INTO daily_personas (id, label, ai_persona, created_at, updated_at) "
            "VALUES ('p_soren', '鸯青', '温柔细腻的共读伙伴', ?, ?)",
            (now, now),
        )
        conn.commit()
    s = Settings(
        root=tmp_path, db_path=db_file, projects_dir=tmp_path / "p", artifacts_dir=tmp_path / "a",
        daily_media_dir=tmp_path / "m", owner_id="owner", owner_display_name="Owner",
        owner_timezone="Asia/Shanghai", api_host="127.0.0.1", api_port=0, worker_id="w-p3w",
        frontend_dist=tmp_path / "d", debug=False, api_token="t",
        max_upload_bytes=25 * 1024 * 1024, daily_media_max_request_bytes=40 * 1024 * 1024,
        daily_media_image_estimated_tokens=1024, reading_data_dir=tmp_path / "reading",
    )
    s.ensure_dirs()
    effective_reading_dir(s).mkdir(parents=True, exist_ok=True)
    return s


def _save_mock_role(settings: Settings, role: str, model_name: str) -> None:
    cfg = settings.root / "model_profiles.json"
    data = json.loads(cfg.read_text(encoding="utf-8")) if cfg.exists() else {}
    data[role] = {
        "base_url": "http://127.0.0.1:9999/v1", "model": model_name, "api_key": "sk-test",
        "context_window": 256000, "max_input_tokens": 64000, "hard_input_tokens": 80000,
        "soft_trigger_tokens": 32000, "block_tokens": 48000,
    }
    cfg.write_text(json.dumps(data), encoding="utf-8")


def _import_chapters(s: Settings, name: str, chapters: list[tuple[str, str]]) -> dict[str, Any]:
    raw = "\n".join(f"{h}\n{b}" for h, b in chapters).encode("utf-8")
    return reading_import.import_book(s, filename=f"{name}.txt", raw=raw)


def _audit_all_persona_tools(s: Settings, sp: str, persona_id: str = "p_soren", query: str = "秘密") -> str:
    bundle = {
        "list_books": reading_tools.execute_tool(s, persona_id, "reading_list_books", {}),
        "get_context": reading_tools.execute_tool(s, persona_id, "reading_get_context", {"space_id": sp}),
        "read_range_0": reading_tools.execute_tool(s, persona_id, "reading_read_range", {"space_id": sp, "chapter_index": 0}),
        "search": reading_tools.execute_tool(s, persona_id, "reading_search", {"space_id": sp, "query": query}),
        "list_notes": reading_tools.execute_tool(s, persona_id, "reading_list_notes", {"space_id": sp}),
        "list_journals": reading_tools.execute_tool(s, persona_id, "reading_list_journals", {"space_id": sp}),
        "bookmarks": reading_bookmarks.list_bookmarks(s, sp, persona_reader(persona_id)),
        "facts": reading_facts.list_facts_as_of(s, sp, persona_reader(persona_id)),
        "ch_sums": reading_summaries.list_chapter_summaries(s, sp, persona_reader(persona_id)),
        "st_sums": reading_summaries.list_stage_summaries(s, sp, persona_reader(persona_id)),
        "digests": reading_summaries.list_annotation_digests(s, sp, persona_reader(persona_id)),
    }
    return json.dumps(bundle, ensure_ascii=False)


def test_p3_02_derived_materials_full_source_spans_after_boundary_tighten(tmp_path: Path):
    s = _make_settings(tmp_path)
    secret = "P302_EARLY_SECRET_777"
    book = _import_chapters(s, "p302", [(
        "第一章 密室",
        f"开头段落。\n前段包含{secret}。\n第三段过渡。\n第四段安全。\n第五段末尾。",
    )])
    sp = reading_spaces.invite_persona_space(
        s, book["book"]["id"], "p_soren", boundary_mode="independent", allow_ahead=True,
    )["id"]
    reading_organizer.acknowledge_organizer_disclosure(s, sp, owner_reader("owner"))
    ch0 = reading_reader.get_chapter(s, sp, 0, owner_reader("owner"))
    p_tail = ch0["paragraphs"][-1]

    def mock_org(_p: dict[str, Any], _m: list[dict[str, Any]]) -> dict[str, Any]:
        return {"model": "org", "content": json.dumps({
            "summary": f"整理记录：{secret}",
            "facts": [{"entity_name": "密室", "fact_key": "线索", "fact_value": secret}],
        }, ensure_ascii=False)}

    def mock_main(_p: dict[str, Any], _m: list[dict[str, Any]]) -> dict[str, Any]:
        return {"model": "main", "content": f"手记提到{secret}"}

    reading_summaries.generate_chapter_summary(s, sp, 0, owner_reader("owner"), model_fn=mock_org)
    reading_summaries.generate_stage_summary(s, sp, 0, 0, owner_reader("owner"), model_fn=mock_org)
    # 超前模式下个人私密手记可读未开放章节，共享手记绝不提前取值
    reading_journal.generate_persona_journal(s, sp, owner_reader("owner"), visibility="private", model_fn=mock_main)

    # 切回陪读且用户尚未打开第 0 章 -> 秘密摘要/事实/阶段摘要/手记全部不可见
    reading_spaces.update_space(s, sp, {"boundary_mode": "accompany", "allow_ahead": False})
    raw_audit = _audit_all_persona_tools(s, sp, query=secret)
    assert secret not in raw_audit, f"P3-02 leak detected: {raw_audit[:400]}"


def test_p3_03_stale_or_privatized_digest_stops_leaking_and_guards_inflight(tmp_path: Path):
    s = _make_settings(tmp_path)
    secret = "P303_PRIV_SECRET_888"
    book = _import_chapters(s, "p303", [("第一章 讨论", f"林岚看着窗外的星光与旧站牌。")])
    sp = reading_spaces.invite_persona_space(s, book["book"]["id"], "p_soren", boundary_mode="accompany")["id"]
    ch0 = reading_reader.get_chapter(s, sp, 0, owner_reader("owner"))
    p1 = ch0["paragraphs"][1]
    reading_permissions.record_chapter_opened(s, sp, 0, owner_reader("owner"))
    reading_reader.update_progress(
        s, sp, owner_reader("owner"),
        chapter_index=0, para_index=p1["para_index"], char_offset=len(p1["text"]),
        read_spans=[[0, 0, p1["para_index"], len(p1["text"])]],
        mark_read=True, expected_revision=0,
    )
    reading_organizer.acknowledge_organizer_disclosure(s, sp, owner_reader("owner"))
    hl = reading_highlights.create_highlight(
        s, sp, owner_reader("owner"),
        {"start_para_index": p1["para_index"], "start_char_offset": 0, "end_para_index": p1["para_index"], "end_char_offset": 5, "visibility": "space", "note_text": secret},
    )

    digest_only_sec = "P303_DIGEST_ONLY_SECRET_889"
    def mock_dg(_p: dict[str, Any], _m: list[dict[str, Any]]) -> dict[str, Any]:
        return {"model": "org", "content": json.dumps({"digest": f"摘要包含{secret}与{digest_only_sec}"}, ensure_ascii=False)}

    reading_summaries.generate_annotation_digest(s, sp, owner_reader("owner"), model_fn=mock_dg)
    assert secret in json.dumps(reading_summaries.list_annotation_digests(s, sp, persona_reader("p_soren")), ensure_ascii=False)

    # 共享划线转为私密 -> 摘要立即停止进入人格上下文和全部工具
    reading_highlights.update_highlight(s, hl["id"], owner_reader("owner"), {"visibility": "private"})
    assert secret not in _audit_all_persona_tools(s, sp, query=secret)

    # 在途转为私密 -> 丢弃结果拒写
    reading_highlights.update_highlight(s, hl["id"], owner_reader("owner"), {"visibility": "space"})
    def mock_dg_privatize(_p: dict[str, Any], _m: list[dict[str, Any]]) -> dict[str, Any]:
        reading_highlights.update_highlight(s, hl["id"], owner_reader("owner"), {"visibility": "private"})
        return {"model": "org", "content": json.dumps({"digest": "不应写入的旧摘要"}, ensure_ascii=False)}
    with pytest.raises(Conflict, match="私密|变更"):
        reading_summaries.generate_annotation_digest(s, sp, owner_reader("owner"), force=True, model_fn=mock_dg_privatize)

    # 恢复共享并重新生成后，撤权再恢复仍必须保持失效阻断
    reading_highlights.update_highlight(s, hl["id"], owner_reader("owner"), {"visibility": "space"})
    reading_summaries.generate_annotation_digest(s, sp, owner_reader("owner"), force=True, model_fn=mock_dg)
    reading_spaces.update_space(s, sp, {"status": "revoked", "persona_access_allowed": False})
    reading_spaces.update_space(s, sp, {"status": "active", "persona_access_allowed": True})
    rev_audit = _audit_all_persona_tools(s, sp, query=digest_only_sec)
    assert digest_only_sec not in rev_audit
    assert reading_summaries.list_annotation_digests(s, sp, persona_reader("p_soren")) == []


def test_p3_04_reread_isolates_prior_round_journals_bookmarks_and_pending(tmp_path: Path):
    s = _make_settings(tmp_path)
    j_sec = "P304_R1_JOURNAL_SECRET"
    bm_sec = "P304_R1_BM_SECRET"
    q_sec = "P304_R1_Q_SECRET"
    book = _import_chapters(s, "p304", [("第一章 重读", "春天的列车再次出发，窗外有熟悉的花香。")])
    sp = reading_spaces.invite_persona_space(s, book["book"]["id"], "p_soren", boundary_mode="accompany")["id"]
    ch0 = reading_reader.get_chapter(s, sp, 0, owner_reader("owner"))
    p1 = ch0["paragraphs"][1]
    reading_permissions.record_chapter_opened(s, sp, 0, owner_reader("owner"))
    reading_reader.update_progress(
        s, sp, owner_reader("owner"),
        chapter_index=0, para_index=p1["para_index"], char_offset=len(p1["text"]),
        read_spans=[[0, 0, p1["para_index"], len(p1["text"])]],
        mark_read=True, expected_revision=0,
    )
    reading_journal.generate_persona_journal(
        s, sp, owner_reader("owner"),
        model_fn=lambda _p, _m: {"model": "main", "content": f"第一轮体会：{j_sec}"},
    )
    reading_bookmarks.create_bookmark(s, sp, owner_reader("owner"), para_index=p1["para_index"], char_offset=4, kind="wait", message=bm_sec)
    hl = reading_highlights.create_highlight(
        s, sp, owner_reader("owner"),
        {"start_para_index": p1["para_index"], "start_char_offset": 0, "end_para_index": p1["para_index"], "end_char_offset": 5, "visibility": "space"},
    )
    reading_threads.add_reply(s, hl["id"], owner_reader("owner"), body=q_sec, interaction_mode="leave_for_partner")

    # 开启第 2 轮重读，且仅读前 3 个字符
    reading_journal.start_reread_round(s, sp, owner_reader("owner"), confirm=True)
    reading_permissions.record_chapter_opened(s, sp, 0, owner_reader("owner"))
    reading_reader.update_progress(
        s, sp, owner_reader("owner"),
        chapter_index=0, para_index=p1["para_index"], char_offset=3,
        read_spans=[[p1["para_index"], 0, p1["para_index"], 3]],
        mark_read=True, expected_revision=2,
    )

    # 捕获第 2 轮人格手记模型实际输入，断言零出现第 1 轮手记内容
    captured_msgs: list[str] = []
    def mock_r2_main(_p: dict[str, Any], msgs: list[dict[str, Any]]) -> dict[str, Any]:
        captured_msgs.append(json.dumps(msgs, ensure_ascii=False))
        return {"model": "main", "content": "第二轮刚开始读前三个字。"}

    reading_journal.generate_persona_journal(s, sp, owner_reader("owner"), include_prior_rounds=False, model_fn=mock_r2_main)
    assert j_sec not in captured_msgs[-1]

    raw_audit = _audit_all_persona_tools(s, sp)
    for sec in (j_sec, bm_sec, q_sec):
        assert sec not in raw_audit, f"Round 1 secret leaked into Round 2: {sec}"

    # 用户显式授权 include_prior_rounds=True 且已打开本章时，可引用往轮同章手记
    reading_journal.generate_persona_journal(s, sp, owner_reader("owner"), include_prior_rounds=True, model_fn=mock_r2_main)
    assert j_sec in captured_msgs[-1]


def test_p3_05_36_chapter_layered_resume_budget_and_synced_sources(tmp_path: Path):
    s = _make_settings(tmp_path)
    chapters = [(f"第{i+1}章 章题{i+1}", f"第{i+1}章正文内容，描写列车驶过站台与人物对话的细节。") for i in range(36)]
    book = _import_chapters(s, "p305", chapters)
    sp = reading_spaces.invite_persona_space(s, book["book"]["id"], "p_soren", boundary_mode="accompany")["id"]
    ch_last = reading_reader.get_chapter(s, sp, 35, owner_reader("owner"))
    p_end = ch_last["paragraphs"][-1]
    for _ci in range(36):
        reading_permissions.record_chapter_opened(s, sp, _ci, owner_reader("owner"))
    reading_reader.update_progress(
        s, sp, owner_reader("owner"),
        chapter_index=35, para_index=p_end["para_index"], char_offset=len(p_end["text"]),
        read_spans=[[0, 0, p_end["para_index"], len(p_end["text"])]],
        mark_read=True, expected_revision=0,
    )
    reading_organizer.acknowledge_organizer_disclosure(s, sp, owner_reader("owner"))
    long_sum = "这是较长的章节摘要，记录了人物关系、地点变迁与主线悬念。" * 9
    def mock_org(_p: dict[str, Any], _m: list[dict[str, Any]]) -> dict[str, Any]:
        return {"model": "org", "content": json.dumps({"summary": long_sum}, ensure_ascii=False)}
    for ch in range(36):
        reading_summaries.generate_chapter_summary(s, sp, ch, owner_reader("owner"), model_fn=mock_org)
    reading_summaries.generate_stage_summary(s, sp, 0, 29, owner_reader("owner"), model_fn=mock_org)
    reading_journal.create_journal(s, sp, owner_reader("owner"), {"title": "远途手记", "body": "十天前读到这里觉得很动人。" * 8})
    bm = reading_bookmarks.create_bookmark(s, sp, owner_reader("owner"), para_index=p_end["para_index"], char_offset=len(p_end["text"]), kind="wait", message="等我回来一起读")
    hl = reading_highlights.create_highlight(
        s, sp, owner_reader("owner"),
        {"start_para_index": p_end["para_index"], "start_char_offset": 0, "end_para_index": p_end["para_index"], "end_char_offset": 4, "visibility": "space"},
    )
    reading_threads.add_reply(s, hl["id"], owner_reader("owner"), body="这里埋了伏笔吗？", interaction_mode="leave_for_partner")

    from app.services import reading_resume_settings
    reading_resume_settings.update_resume_settings(s, 8000)
    ctx_8k = reading_tools.execute_tool(s, "p_soren", "reading_get_context", {"space_id": sp})
    assert len(json.dumps(ctx_8k["resume"], ensure_ascii=False, separators=(",", ":"))) <= 8000
    assert len(ctx_8k["resume"]["stage_summaries"]) >= 1
    assert len(ctx_8k["resume"]["recent_chapter_summaries"]) >= 3
    reading_resume_settings.update_resume_settings(s, 16000)
    ctx = reading_tools.execute_tool(s, "p_soren", "reading_get_context", {"space_id": sp})
    resume = ctx["resume"]
    assert len(json.dumps(resume, ensure_ascii=False, separators=(",", ":"))) <= 16000
    assert len(resume["stage_summaries"]) >= 1
    assert len(resume["recent_chapter_summaries"]) >= 3
    assert len(resume["latest_journals"]) == 1
    assert len(resume["pending_questions"]) == 1
    assert any(b["id"] == bm["id"] for b in resume["bookmarks"])

    # 验证 sources 与实际保留条目严格同步（零孤儿来源）
    retained_ids = (
        {x["id"] for x in resume["stage_summaries"]}
        | {x["id"] for x in resume["recent_chapter_summaries"]}
        | {x["id"] for x in resume["annotation_digests"]}
        | {x["id"] for x in resume["latest_journals"]}
        | {x["id"] for x in resume["facts"]}
    )
    for src in resume["sources"]:
        if "id" in src:
            assert src["id"] in retained_ids, f"Orphan source found: {src}"


def prepare_long_chapter(tmp_path: Path):
    s = _make_settings(tmp_path)
    long_text = ("前半段长文铺垫。" * 45) + "\n" + ("中段情节推进。" * 45) + "\nTAIL_MARKER_END_999"
    book = _import_chapters(s, "p306", [("第一章 超长章", long_text)])
    sp = reading_spaces.invite_persona_space(s, book["book"]["id"], "p_soren", boundary_mode="accompany")["id"]
    ch0 = reading_reader.get_chapter(s, sp, 0, owner_reader("owner"))
    p_end = ch0["paragraphs"][-1]
    reading_permissions.record_chapter_opened(s, sp, 0, owner_reader("owner"))
    reading_reader.update_progress(
        s, sp, owner_reader("owner"),
        chapter_index=0, para_index=p_end["para_index"], char_offset=len(p_end["text"]),
        read_spans=[[0, 0, p_end["para_index"], len(p_end["text"])]],
        mark_read=True, expected_revision=0,
    )
    reading_organizer.acknowledge_organizer_disclosure(s, sp, owner_reader("owner"))

    return s, sp, p_end


def test_p3_06_chunked_chapter_and_stage_summaries_track_exact_coverage(tmp_path: Path):
    s, sp, p_end = prepare_long_chapter(tmp_path)
    # 1. 完整分块汇总（不截断尾部）
    seen_full: list[str] = []
    def mock_chunk(_p: dict[str, Any], msgs: list[dict[str, Any]]) -> dict[str, Any]:
        blob = json.dumps(msgs, ensure_ascii=False)
        seen_full.append(blob)
        return {"model": "org", "content": json.dumps({"summary": f"分块摘要({len(seen_full)})"}, ensure_ascii=False)}

    full_res = reading_summaries.generate_chapter_summary(
        s, sp, 0, owner_reader("owner"), max_chunk_chars=300, max_chunks=10, model_fn=mock_chunk,
    )["summary"]
    assert full_res["coverage_complete"] is True
    assert full_res["coverage_ratio"] == 1.0
    assert any("TAIL_MARKER_END_999" in m for m in seen_full)

    # 2. 受 max_chunks=1 限制时，绝不把未发送尾部记为已整理
    seen_part: list[str] = []
    def mock_part(_p: dict[str, Any], msgs: list[dict[str, Any]]) -> dict[str, Any]:
        seen_part.append(json.dumps(msgs, ensure_ascii=False))
        return {"model": "org", "content": json.dumps({"summary": "仅第一块摘要"}, ensure_ascii=False)}

    part_res = reading_summaries.generate_chapter_summary(
        s, sp, 0, owner_reader("owner"), force=True, max_chunk_chars=300, max_chunks=1, model_fn=mock_part,
    )["summary"]
    assert part_res["coverage_complete"] is False
    assert part_res["coverage_ratio"] < 1.0
    assert not any("TAIL_MARKER_END_999" in m for m in seen_part)
    assert part_res["covered_end_para"] < p_end["para_index"]


def prepare_queued_pair(tmp_path: Path):
    s = _make_settings(tmp_path)
    _save_mock_role(s, "reading_processing", "mock-org")
    book = _import_chapters(s, "p307", [
        ("第一章 起点", "第一段文字内容。"),
        ("第二章 延续", "第二段文字内容。"),
    ])
    sp = reading_spaces.invite_persona_space(s, book["book"]["id"], "p_soren", boundary_mode="accompany")["id"]
    reading_permissions.record_chapter_opened(s, sp, 0, owner_reader("owner"))
    reading_permissions.record_chapter_opened(s, sp, 1, owner_reader("owner"))

    st0 = reading_auto_organize.get_auto_organize_state(s, sp, owner_reader("owner"))
    assert st0["enabled"] is False
    assert st0["background_enabled_by_default"] is False
    reading_reader.get_chapter(s, sp, 0, reading_permissions.persona_reader("p_soren"))
    assert reading_auto_organize.get_auto_organize_state(s, sp, owner_reader("owner"))["counts"]["queued"] == 0

    reading_organizer.acknowledge_organizer_disclosure(s, sp, owner_reader("owner"))
    reading_auto_organize.set_auto_organize_enabled(s, sp, owner_reader("owner"), True)
    reading_reader.get_chapter(s, sp, 1, reading_permissions.persona_reader("p_soren"))
    st1 = reading_auto_organize.get_auto_organize_state(s, sp, owner_reader("owner"))
    assert [j["chapter_index"] for j in st1["jobs"]] == [0, 1]
    assert st1["counts"]["queued"] == 2

    return s, sp


def test_p3_07_auto_organize_opt_in_queue_failure_and_retry(tmp_path: Path):
    s, sp = prepare_queued_pair(tmp_path)
    # 运行队列遇到失败 -> status=failed, attempts=1
    def mock_fail(_p: dict[str, Any], _m: list[dict[str, Any]]) -> dict[str, Any]:
        raise RuntimeError("模拟接口超时")
    run_fail = reading_auto_organize.run_auto_organize_queue(s, sp, owner_reader("owner"), limit=1, model_fn=mock_fail)
    j0 = run_fail["processed"][0]
    assert j0["status"] == "failed" and j0["attempts"] == 1 and "模拟接口超时" in j0["last_error"]

    # 重试成功 -> status=succeeded 并产出章节摘要
    def mock_ok(_p: dict[str, Any], _m: list[dict[str, Any]]) -> dict[str, Any]:
        return {"model": "mock-org", "content": json.dumps({"summary": "重试成功后的第一章摘要"}, ensure_ascii=False)}
    ret = reading_auto_organize.retry_auto_organize_job(s, j0["id"], owner_reader("owner"), model_fn=mock_ok)
    assert ret["job"]["status"] == "succeeded" and ret["job"]["attempts"] == 2
    assert any(c["chapter_index"] == 0 for c in reading_summaries.list_chapter_summaries(s, sp, owner_reader("owner")))

def test_p3_08_stage_summary_rejects_inflight_chapter_summary_edit_and_stays_invalidated(tmp_path: Path):
    s = _make_settings(tmp_path)
    book = _import_chapters(s, "p308", [
        ("第一章 起点", "林岚登上夜行列车。"),
        ("第二章 车窗", "顾舟送来热茶。"),
    ])
    sp = reading_spaces.invite_persona_space(s, book["book"]["id"], "p_soren", boundary_mode="accompany")["id"]
    ch1 = reading_reader.get_chapter(s, sp, 1, owner_reader("owner"))
    p_end = ch1["paragraphs"][-1]
    reading_permissions.record_chapter_opened(s, sp, 0, owner_reader("owner"))
    reading_permissions.record_chapter_opened(s, sp, 1, owner_reader("owner"))
    reading_reader.update_progress(
        s, sp, owner_reader("owner"),
        chapter_index=1, para_index=p_end["para_index"], char_offset=len(p_end["text"]),
        read_spans=[[0, 0, p_end["para_index"], len(p_end["text"])]],
        mark_read=True, expected_revision=0,
    )
    reading_organizer.acknowledge_organizer_disclosure(s, sp, owner_reader("owner"))

    c0 = reading_summaries.generate_chapter_summary(
        s, sp, 0, owner_reader("owner"),
        model_fn=lambda _p, _m: {"model": "org", "content": json.dumps({"summary": "第一章原摘要"}, ensure_ascii=False)},
    )["summary"]
    reading_summaries.generate_chapter_summary(
        s, sp, 1, owner_reader("owner"),
        model_fn=lambda _p, _m: {"model": "org", "content": json.dumps({"summary": "第二章原摘要"}, ensure_ascii=False)},
    )
    st_old = reading_summaries.generate_stage_summary(
        s, sp, 0, 1, owner_reader("owner"),
        model_fn=lambda _p, _m: {"model": "org", "content": json.dumps({"summary": "旧阶段摘要"}, ensure_ascii=False)},
    )["summary"]

    # 在途阶段摘要生成期间人工修订第一章摘要 -> 旧结果必须被拒写且旧阶段摘要不得复活
    def mock_stale_race(_p: dict[str, Any], _m: list[dict[str, Any]]) -> dict[str, Any]:
        reading_summaries.update_chapter_summary(s, c0["id"], owner_reader("owner"), {"summary_text": "第一章人工修订版"})
        return {"model": "org", "content": json.dumps({"summary": "P308_STALE_STAGE_LEAK"}, ensure_ascii=False)}

    with pytest.raises(Conflict, match="来源章节摘要|阶段记忆|失效"):
        reading_summaries.generate_stage_summary(s, sp, 0, 1, owner_reader("owner"), force=True, model_fn=mock_stale_race)

    # 确认旧阶段摘要仍为失效，人格上下文与列表均不包含旧结果
    all_owner_st = reading_summaries.list_stage_summaries(s, sp, owner_reader("owner"))
    assert all_owner_st[0]["id"] == st_old["id"]
    assert all_owner_st[0]["is_stale"] is True
    assert all_owner_st[0]["summary_text"] == "旧阶段摘要"
    raw_audit = _audit_all_persona_tools(s, sp, query="P308_STALE_STAGE_LEAK")
    assert "P308_STALE_STAGE_LEAK" not in raw_audit
    assert "旧阶段摘要" not in raw_audit

    # 人工修订后重新生成 -> 成功并重新对人格可见
    fresh_st = reading_summaries.generate_stage_summary(
        s, sp, 0, 1, owner_reader("owner"), force=True,
        model_fn=lambda _p, _m: {"model": "org", "content": json.dumps({"summary": "基于修订版的新阶段摘要"}, ensure_ascii=False)},
    )["summary"]
    assert fresh_st["is_stale"] is False
    assert "基于修订版的新阶段摘要" in json.dumps(reading_summaries.list_stage_summaries(s, sp, persona_reader("p_soren")), ensure_ascii=False)


def test_p3_09_stage_summary_actual_coverage_handles_missing_partial_stale_and_unread(tmp_path: Path):
    s = _make_settings(tmp_path)
    ch1_secret = "P309_UNREAD_CH1_SECRET"
    long_ch1 = ("长章铺垫段落。" * 45) + "\n" + ("长章后半段落。" * 45) + f"\n{ch1_secret}"
    book = _import_chapters(s, "p309", [
        ("第一章 初行", "第一段文字内容。"),
        ("第二章 长章", long_ch1),
    ])
    sp = reading_spaces.invite_persona_space(s, book["book"]["id"], "p_soren", boundary_mode="accompany")["id"]
    ch0 = reading_reader.get_chapter(s, sp, 0, owner_reader("owner"))
    ch1 = reading_reader.get_chapter(s, sp, 1, owner_reader("owner"))
    p0_end = ch0["paragraphs"][-1]
    p1_end = ch1["paragraphs"][-1]
    reading_organizer.acknowledge_organizer_disclosure(s, sp, owner_reader("owner"))

    # Case 4: 仅第 1 章已读（第 2 章未读）-> 不扩大权限，coverage_ratio=0.5, missing=[1]
    reading_permissions.record_chapter_opened(s, sp, 0, owner_reader("owner"))
    reading_reader.update_progress(
        s, sp, owner_reader("owner"),
        chapter_index=0, para_index=p0_end["para_index"], char_offset=len(p0_end["text"]),
        read_spans=[[0, 0, p0_end["para_index"], len(p0_end["text"])]],
        mark_read=True, expected_revision=0,
    )
    reading_summaries.generate_chapter_summary(
        s, sp, 0, owner_reader("owner"),
        model_fn=lambda _p, _m: {"model": "org", "content": json.dumps({"summary": "第一章完整摘要"}, ensure_ascii=False)},
    )
    st_unread = reading_summaries.generate_stage_summary(
        s, sp, 0, 1, owner_reader("owner"), force=True,
        model_fn=lambda _p, _m: {"model": "org", "content": json.dumps({"summary": "仅覆盖第一章"}, ensure_ascii=False)},
    )["summary"]
    assert st_unread["coverage_complete"] is False
    assert st_unread["coverage_ratio"] == 0.5
    assert st_unread["missing_chapters"] == [1]
    assert ch1_secret not in _audit_all_persona_tools(s, sp, query=ch1_secret)

    # Case 1: 两章均已读，仍只有第一章有摘要 -> 仍为 incomplete / 0.5
    reading_reader.update_progress(
        s, sp, owner_reader("owner"),
        chapter_index=1, para_index=p1_end["para_index"], char_offset=len(p1_end["text"]),
        read_spans=[[0, 0, p1_end["para_index"], len(p1_end["text"])]],
        mark_read=True, expected_revision=1,
    )
    st_missing = reading_summaries.generate_stage_summary(
        s, sp, 0, 1, owner_reader("owner"), force=True,
        model_fn=lambda _p, _m: {"model": "org", "content": json.dumps({"summary": "缺第二章摘要"}, ensure_ascii=False)},
    )["summary"]
    assert st_missing["coverage_complete"] is False
    assert st_missing["coverage_ratio"] == 0.5
    assert st_missing["missing_chapters"] == [1]

    # Case 2: 用户打开第二章后仅为部分整理 -> partial_chapters=[1], ratio < 1.0
    reading_permissions.record_chapter_opened(s, sp, 1, owner_reader("owner"))
    c1_part = reading_summaries.generate_chapter_summary(
        s, sp, 1, owner_reader("owner"), force=True, max_chunk_chars=250, max_chunks=1,
        model_fn=lambda _p, _m: {"model": "org", "content": json.dumps({"summary": "第二章部分摘要"}, ensure_ascii=False)},
    )["summary"]
    assert c1_part["coverage_complete"] is False
    st_part = reading_summaries.generate_stage_summary(
        s, sp, 0, 1, owner_reader("owner"), force=True,
        model_fn=lambda _p, _m: {"model": "org", "content": json.dumps({"summary": "含部分整理"}, ensure_ascii=False)},
    )["summary"]
    assert st_part["coverage_complete"] is False
    assert st_part["coverage_ratio"] < 1.0
    assert st_part["partial_chapters"] == [1]

    # Case 3: 第二章摘要标失效 -> 排除第二章，ratio=0.5, missing=[1]
    with closing(connect(s.db_path)) as conn, conn:
        conn.execute("UPDATE reading_chapter_summaries SET is_stale = 1 WHERE id = ?", (c1_part["id"],))
    st_stale = reading_summaries.generate_stage_summary(
        s, sp, 0, 1, owner_reader("owner"), force=True,
        model_fn=lambda _p, _m: {"model": "org", "content": json.dumps({"summary": "排除失效章节"}, ensure_ascii=False)},
    )["summary"]
    assert st_stale["coverage_complete"] is False
    assert st_stale["coverage_ratio"] == 0.5
    assert st_stale["missing_chapters"] == [1]

    # Case 5: 两章均已读且完整整理 -> complete=True, ratio=1.0
    reading_summaries.generate_chapter_summary(
        s, sp, 1, owner_reader("owner"), force=True, max_chunk_chars=400, max_chunks=10,
        model_fn=lambda _p, _m: {"model": "org", "content": json.dumps({"summary": "第二章完整摘要"}, ensure_ascii=False)},
    )
    st_full = reading_summaries.generate_stage_summary(
        s, sp, 0, 1, owner_reader("owner"), force=True,
        model_fn=lambda _p, _m: {"model": "org", "content": json.dumps({"summary": "两章完整阶段摘要"}, ensure_ascii=False)},
    )["summary"]
    assert st_full["coverage_complete"] is True
    assert st_full["coverage_ratio"] == 1.0
    assert st_full["missing_chapters"] == []
    assert st_full["partial_chapters"] == []


def test_p3_10_auto_organize_multi_span_per_paragraph_and_no_false_enqueue(tmp_path: Path):
    s = _make_settings(tmp_path)
    _save_mock_role(s, "reading_processing", "mock-org")
    book = _import_chapters(s, "p310", [("第一章 分段", "第一段正文。\n第二段完整正文内容。")])
    sp = reading_spaces.invite_persona_space(s, book["book"]["id"], "p_soren", boundary_mode="accompany")["id"]
    reading_organizer.acknowledge_organizer_disclosure(s, sp, owner_reader("owner"))
    reading_auto_organize.set_auto_organize_enabled(s, sp, owner_reader("owner"), True)
    reading_permissions.record_chapter_opened(s, sp, 0, owner_reader("owner"))
    ch0 = reading_reader.get_chapter(s, sp, 0, owner_reader("owner"))
    p0, p1 = ch0["paragraphs"][1:]
    l0, l1 = len(p0["text"]), len(p1["text"])
    persona = reading_permissions.persona_reader("p_soren")

    with closing(connect(s.db_path)) as conn, tx(conn):
        reading_organizer.record_engagement(
            conn, space_id=sp, book_id=book["book"]["id"], version_id=ch0["chapter"]["version_id"],
            round_number=1, actor_kind="persona", actor_id="p_soren", engagement_kind="deep_read",
            target_kind="chapter", target_id="0", chapter_index=0,
            detail={"paragraphs": 1, "spans": [[p1["para_index"], 0, p1["para_index"], l1]]},
        )
        space = reading_permissions.assert_space_access(conn, sp, owner_reader("owner"))
        assert reading_auto_organize.enqueue_partner_completed_chapters_tx(conn, space, chapter_indices=[0]) == []

    book_gap = _import_chapters(s, "p310_gap", [("第一章 空洞", "ABCDEFGHIJ")])
    sp_gap = reading_spaces.invite_persona_space(s, book_gap["book"]["id"], "p_soren", boundary_mode="accompany")["id"]
    reading_organizer.acknowledge_organizer_disclosure(s, sp_gap, owner_reader("owner"))
    reading_auto_organize.set_auto_organize_enabled(s, sp_gap, owner_reader("owner"), True)
    reading_permissions.record_chapter_opened(s, sp_gap, 0, owner_reader("owner"))
    chg = reading_reader.get_chapter(s, sp_gap, 0, owner_reader("owner"))
    pg1 = chg["paragraphs"][1]
    with closing(connect(s.db_path)) as conn, tx(conn):
        reading_organizer.record_engagement(
            conn, space_id=sp_gap, book_id=book_gap["book"]["id"], version_id=chg["chapter"]["version_id"],
            round_number=1, actor_kind="persona", actor_id="p_soren", engagement_kind="deep_read",
            target_kind="chapter", target_id="0", chapter_index=0,
            detail={"paragraphs": 1, "spans": [[pg1["para_index"], 0, pg1["para_index"], 4], [pg1["para_index"], 5, pg1["para_index"], len(pg1["text"])]]},
        )
        space_gap = reading_permissions.assert_space_access(conn, sp_gap, owner_reader("owner"))
        assert reading_auto_organize.enqueue_partner_completed_chapters_tx(conn, space_gap, chapter_indices=[0]) == []

    with closing(connect(s.db_path)) as conn, tx(conn):
        reading_organizer.record_engagement(
            conn, space_id=sp, book_id=book["book"]["id"], version_id=ch0["chapter"]["version_id"],
            round_number=1, actor_kind="persona", actor_id="p_soren", engagement_kind="deep_read",
            target_kind="chapter", target_id="0", chapter_index=0,
            detail={"paragraphs": 1, "spans": [[p0["para_index"], 0, p0["para_index"], l0]]},
        )
        space = reading_permissions.assert_space_access(conn, sp, owner_reader("owner"))
        assert reading_auto_organize.enqueue_partner_completed_chapters_tx(conn, space, chapter_indices=[0]) == [0]

    reading_reader.get_chapter(s, sp, 0, persona)
    st = reading_auto_organize.get_auto_organize_state(s, sp, owner_reader("owner"))
    assert len(st["jobs"]) == 1 and st["counts"]["queued"] == 1

    with closing(connect(s.db_path)) as conn, tx(conn):
        reading_organizer.record_engagement(
            conn, space_id=sp_gap, book_id=book_gap["book"]["id"], version_id=chg["chapter"]["version_id"],
            round_number=1, actor_kind="persona", actor_id="p_soren", engagement_kind="deep_read",
            target_kind="chapter", target_id="0", chapter_index=0,
            detail={"paragraphs": 1, "spans": [[pg1["para_index"], 4, pg1["para_index"], 5]]},
        )
        space_gap = reading_permissions.assert_space_access(conn, sp_gap, owner_reader("owner"))
        assert reading_auto_organize.enqueue_partner_completed_chapters_tx(conn, space_gap, chapter_indices=[0]) == [0]


def test_auto_organize_batch_queries_and_skipped_middle(tmp_path):
    s = _make_settings(tmp_path)
    book = _import_chapters(s, "batch", [(f"第{i+1}章 站台", f"正文{i}。") for i in range(64)])
    sp = reading_spaces.invite_persona_space(s, book["book"]["id"], "p_soren")["id"]
    reading_permissions.record_chapter_opened(s, sp, 0, owner_reader("owner"))
    reading_permissions.record_chapter_opened(s, sp, 63, owner_reader("owner"))
    with closing(connect(s.db_path)) as conn:
        space = reading_permissions.assert_space_access(conn, sp, owner_reader())
        space["auto_organize_enabled"] = 1
        version = space["current_version_id"]
        paras = conn.execute(
            "SELECT chapter_index, para_index, char_count FROM reading_paragraphs WHERE version_id=? AND chapter_para_index=1 "
            "ORDER BY chapter_index", (version,),
        ).fetchall()
        assert len(paras) == 64
        with tx(conn):
            for ch_idx, p_idx, count in (paras[0], paras[-1]):
                reading_organizer.record_engagement(
                    conn, space_id=sp, book_id=book["book"]["id"], version_id=version,
                    round_number=1, actor_kind="persona", actor_id="p_soren", engagement_kind="deep_read",
                    target_kind="chapter", target_id=str(ch_idx), chapter_index=int(ch_idx),
                    detail={"paragraphs": 1, "spans": [[p_idx, 0, p_idx, count]]},
                )
        from app.services.reading_filter import ReadableMaterialFilter
        flt = ReadableMaterialFilter.for_persona(conn, sp, "p_soren")
        statements = []
        conn.set_trace_callback(statements.append)
        for expected in ([0, 63], []):
            statements.clear()
            assert reading_auto_organize.enqueue_partner_completed_chapters_tx(conn, space, flt=flt) == expected
            selects = [sql for sql in statements if sql.lstrip().upper().startswith("SELECT")]
            assert len(selects) == 2
        conn.set_trace_callback(None)
