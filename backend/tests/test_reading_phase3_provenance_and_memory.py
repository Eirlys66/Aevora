"""列车读书室第三期测试（上）：P3-01 来源校验、独立整理模型、摘要/事实版本、在途守卫与日常记忆隔离。"""

from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from app import model_profiles
from app.clock import utcnow_iso
from app.config import Settings, effective_reading_dir
from app.db import connect, init_db
from app.errors import Conflict, Forbidden, InvalidRequest
from app.services import (
    reading_door,
    reading_facts,
    reading_highlights,
    reading_import,
    reading_organizer,
    reading_reader,
    reading_spaces,
    reading_summaries,
    reading_threads,
)
from app.services.reading_filter import ReadableMaterialFilter
from app.services import reading_permissions
from app.services.reading_permissions import owner_reader, persona_reader


def _make_settings(tmp_path: Path) -> Settings:
    db_file = tmp_path / "p3_mem.db"
    init_db(db_file)
    now = utcnow_iso()
    with closing(connect(db_file)) as conn:
        conn.execute(
            "INSERT INTO daily_personas (id, label, ai_persona, created_at, updated_at) "
            "VALUES ('p_soren', '鸯青', '温柔共读伙伴', ?, ?)",
            (now, now),
        )
        conn.commit()
    s = Settings(
        root=tmp_path,
        db_path=db_file,
        projects_dir=tmp_path / "projects",
        artifacts_dir=tmp_path / "artifacts",
        daily_media_dir=tmp_path / "daily_media",
        owner_id="owner",
        owner_display_name="Owner",
        owner_timezone="Asia/Shanghai",
        api_host="127.0.0.1",
        api_port=0,
        worker_id="w-p3",
        frontend_dist=tmp_path / "dist",
        debug=False,
        api_token="t",
        max_upload_bytes=25 * 1024 * 1024,
        daily_media_max_request_bytes=40 * 1024 * 1024,
        daily_media_image_estimated_tokens=1024,
        reading_data_dir=tmp_path / "reading",
    )
    s.ensure_dirs()
    effective_reading_dir(s).mkdir(parents=True, exist_ok=True)
    return s


def _save_mock_role(settings: Settings, role: str, model_name: str) -> None:
    cfg_path = settings.root / "model_profiles.json"
    data = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {}
    data[role] = {
        "base_url": "http://127.0.0.1:9999/v1",
        "model": model_name,
        "api_key": "sk-test",
        "context_window": 128000,
        "max_input_tokens": 64000,
        "hard_input_tokens": 80000,
    }
    cfg_path.write_text(json.dumps(data), encoding="utf-8")


def _daily_memory_counts(db_path: Path) -> dict[str, int]:
    tables = (
        "daily_atomic_memories",
        "daily_worldbook_blocks",
        "daily_user_profile_document",
        "daily_core_memories",
    )
    with closing(connect(db_path)) as conn:
        return {t: int(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]) for t in tables}


def _import_multi_chapter(s: Settings, title: str, chapters: list[tuple[str, str]]) -> dict[str, Any]:
    text = "\n".join(f"{h}\n{b}" for h, b in chapters)
    return reading_import.import_book(s, filename=f"{title}.txt", raw=text.encode("utf-8"))


def test_p3_01_provenance_fail_closed_and_load_summary_materials(tmp_path: Path):
    s = _make_settings(tmp_path)
    book_a = _import_multi_chapter(s, "book_a", [("第一章 启程", "甲书已读开头。ALPHA_SECRET_TAIL。")])
    book_b = _import_multi_chapter(s, "book_b", [("第一章 别书", "BETA_CROSS_BOOK_SECRET")])
    sp_a = reading_spaces.invite_persona_space(s, book_a["book"]["id"], "p_soren", boundary_mode="accompany")["id"]
    ch0_a = reading_reader.get_chapter(s, sp_a, 0, owner_reader("owner"))
    p1 = ch0_a["paragraphs"][1]
    cut = len("甲书已读开头。")
    reading_permissions.record_chapter_opened(s, sp_a, 0, owner_reader("owner"))
    reading_reader.update_progress(
        s, sp_a, owner_reader("owner"),
        chapter_index=0, para_index=p1["para_index"], char_offset=cut,
        read_spans=[[p1["para_index"], 0, p1["para_index"], cut]],
        mark_read=True, expected_revision=0,
    )
    # 共享划线 + 私人划线
    hl_shared = reading_highlights.create_highlight(
        s, sp_a, owner_reader("owner"),
        {"start_para_index": p1["para_index"], "start_char_offset": 0, "end_para_index": p1["para_index"], "end_char_offset": cut, "visibility": "space", "note_text": "共享备注"},
    )
    hl_priv = reading_highlights.create_highlight(
        s, sp_a, owner_reader("owner"),
        {"start_para_index": p1["para_index"], "start_char_offset": 0, "end_para_index": p1["para_index"], "end_char_offset": cut, "visibility": "private", "note_text": "PRIV_NOTE_LEAK"},
    )
    missing_prov_p = {"id": "px", "chapter_index": 0, "para_index": p1["para_index"], "text": "MISSING_PROV_LEAK"}
    wrong_book_p = {**p1, "book_id": book_b["book"]["id"], "text": "WRONG_BOOK_LEAK"}
    wrong_ver_p = {**p1, "version_id": "ver_old_999", "text": "WRONG_VER_LEAK"}
    missing_book_ch = {"chapter_index": 0, "title": "MISSING_CH_BOOK", "paragraph_start": 0, "paragraph_count": 2}
    ann_missing_book = {"id": "ax", "space_id": sp_a, "round_number": 1, "highlight_id": hl_shared["id"], "visibility": "space", "author_kind": "user", "author_id": "owner", "body": "MISSING_ANN_BOOK", "deleted_at": None}
    ann_ok = {"id": "ao", "space_id": sp_a, "book_id": book_a["book"]["id"], "round_number": 1, "highlight_id": hl_shared["id"], "visibility": "space", "author_kind": "user", "author_id": "owner", "body": "合法共享批注", "deleted_at": None}

    with closing(connect(s.db_path)) as conn:
        flt = ReadableMaterialFilter.for_persona(conn, sp_a, "p_soren")
        mixed = flt.filter_summary_inputs(
            chapters=[missing_book_ch],
            paragraphs=[p1, missing_prov_p, wrong_book_p, wrong_ver_p],
            highlights=[hl_shared, hl_priv],
            annotations=[ann_missing_book, ann_ok],
        )
        raw = json.dumps(mixed, ensure_ascii=False)
        # 第四期：跨书、跨版本、缺来源、私人笔记仍严格拦截；已开放章内正文整章可用
        for forbidden in ("MISSING_PROV_LEAK", "WRONG_BOOK_LEAK", "WRONG_VER_LEAK", "MISSING_CH_BOOK", "MISSING_ANN_BOOK", "PRIV_NOTE_LEAK"):
            assert forbidden not in raw
        assert len(mixed["chapters"]) == 0
        assert len(mixed["paragraphs"]) == 1
        assert [h["id"] for h in mixed["highlights"]] == [hl_shared["id"]]
        assert [a["id"] for a in mixed["annotations"]] == ["ao"]

        loaded = ReadableMaterialFilter.load_summary_materials(conn, sp_a, "p_soren")
        loaded_raw = json.dumps({k: v for k, v in loaded.items() if k != "filter"}, ensure_ascii=False)
        assert "PRIV_NOTE_LEAK" not in loaded_raw
        assert "BETA_CROSS_BOOK_SECRET" not in loaded_raw
        assert [h["id"] for h in loaded["highlights"]] == [hl_shared["id"]]


def test_organizer_independence_and_disclosure_gate(tmp_path: Path):
    s = _make_settings(tmp_path)
    book = _import_multi_chapter(s, "indep", [("第一章 起风", "列车缓缓驶出站台。")])
    sp = reading_spaces.invite_persona_space(s, book["book"]["id"], "p_soren")["id"]
    # 即使已配置主聊天模型，阅读整理模型未配置时也绝不借用
    _save_mock_role(s, "assistant_primary", "gpt-primary")
    st = reading_organizer.get_organizer_status(s, sp)
    assert st["configured"] is False
    assert st["borrows_primary_model"] is False
    with pytest.raises(InvalidRequest, match="不会借用主聊天模型"):
        reading_summaries.generate_chapter_summary(s, sp, 0, owner_reader("owner"))

    # 配置独立模型但未确认外发告知前仍须拦下
    _save_mock_role(s, "reading_processing", "gpt-organizer")
    st2 = reading_organizer.get_organizer_status(s, sp)
    assert st2["configured"] is True
    assert st2["disclosure_acknowledged"] is False
    with pytest.raises(Conflict, match="外发说明"):
        reading_summaries.generate_chapter_summary(s, sp, 0, owner_reader("owner"))

    acked = reading_organizer.acknowledge_organizer_disclosure(s, sp, owner_reader("owner"))
    assert acked["disclosure_acknowledged"] is True


def test_chapter_stage_digest_override_stale_guard_and_solo_isolation(tmp_path: Path):
    s = _make_settings(tmp_path)
    before_mem = _daily_memory_counts(s.db_path)
    book = _import_multi_chapter(s, "long", [
        ("第一章 初遇", "林岚在车站遇到顾舟，顾舟只是普通列车员。"),
        ("第二章 车票", "林岚发现车票背面印着旧站名。"),
    ])
    sp = reading_spaces.invite_persona_space(s, book["book"]["id"], "p_soren", boundary_mode="accompany")["id"]
    ch0 = reading_reader.get_chapter(s, sp, 0, owner_reader("owner"))
    ch1 = reading_reader.get_chapter(s, sp, 1, owner_reader("owner"))
    p0_last = ch0["paragraphs"][-1]
    p1_last = ch1["paragraphs"][-1]
    reading_permissions.record_chapter_opened(s, sp, 0, owner_reader("owner"))
    reading_permissions.record_chapter_opened(s, sp, 1, owner_reader("owner"))
    reading_reader.update_progress(
        s, sp, owner_reader("owner"),
        chapter_index=1, para_index=p1_last["para_index"], char_offset=len(p1_last["text"]),
        read_spans=[
            [ch0["paragraphs"][0]["para_index"], 0, p0_last["para_index"], len(p0_last["text"])],
            [ch1["paragraphs"][0]["para_index"], 0, p1_last["para_index"], len(p1_last["text"])],
        ],
        mark_read=True, expected_revision=0,
    )
    reading_organizer.acknowledge_organizer_disclosure(s, sp, owner_reader("owner"))

    def mock_org(_prof: dict[str, Any], msgs: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "model": "mock-org-v1",
            "content": json.dumps({
                "summary": "车站初遇，顾舟以普通列车员身份出现。",
                "key_points": ["车站初遇"],
                "digest": "双方讨论了初遇细节。",
                "facts": [{
                    "entity_kind": "character",
                    "entity_name": "顾舟",
                    "fact_key": "身份",
                    "fact_value": "普通列车员",
                    "source_excerpt": "顾舟只是普通列车员",
                }],
            }, ensure_ascii=False),
        }

    # 1. 章节摘要 + 人工覆盖保护
    r0 = reading_summaries.generate_chapter_summary(s, sp, 0, owner_reader("owner"), model_fn=mock_org)
    sum0 = r0["summary"]
    assert sum0["model_role"] == "reading_processing"
    assert len(r0["facts_added"]) == 1

    edited = reading_summaries.update_chapter_summary(s, sum0["id"], owner_reader("owner"), {"summary_text": "人工修订版摘要"})
    assert edited["is_manual_override"] is True
    skipped = reading_summaries.generate_chapter_summary(s, sp, 0, owner_reader("owner"), force=False, model_fn=mock_org)
    assert skipped["skipped_manual_override"] is True
    assert skipped["summary"]["summary_text"] == "人工修订版摘要"

    # 2. 阶段摘要（30 章默认窗口校验）
    reading_summaries.generate_chapter_summary(s, sp, 1, owner_reader("owner"), model_fn=mock_org)
    st_res = reading_summaries.generate_stage_summary(s, sp, 0, 1, owner_reader("owner"), model_fn=mock_org)
    assert st_res["summary"]["stage_start_chapter"] == 0
    assert st_res["summary"]["stage_end_chapter"] == 1
    with pytest.raises(InvalidRequest):
        reading_summaries.generate_stage_summary(s, sp, 0, 35, owner_reader("owner"), model_fn=mock_org)

    # 3. 批注摘要 + 私人划线隔离 + 编辑/回复标 stale
    hl_s = reading_highlights.create_highlight(
        s, sp, owner_reader("owner"),
        {"start_para_index": p0_last["para_index"], "start_char_offset": 0, "end_para_index": p0_last["para_index"], "end_char_offset": 4, "visibility": "space", "note_text": "共享笔记"},
    )
    reading_highlights.create_highlight(
        s, sp, owner_reader("owner"),
        {"start_para_index": p0_last["para_index"], "start_char_offset": 4, "end_para_index": p0_last["para_index"], "end_char_offset": 8, "visibility": "private", "note_text": "PRIVATE_DIGEST_SECRET"},
    )
    seen_prompt: list[str] = []
    def mock_digest(_p: dict[str, Any], msgs: list[dict[str, Any]]) -> dict[str, Any]:
        seen_prompt.append(json.dumps(msgs, ensure_ascii=False))
        return {"model": "mock-org-v1", "content": json.dumps({"digest": "共享讨论汇总"}, ensure_ascii=False)}

    dg = reading_summaries.generate_annotation_digest(s, sp, owner_reader("owner"), model_fn=mock_digest)["digest"]
    assert "PRIVATE_DIGEST_SECRET" not in seen_prompt[-1]
    assert dg["is_stale"] is False

    reading_threads.add_reply(s, hl_s["id"], owner_reader("owner"), body="新增追问", interaction_mode="leave_for_partner")
    assert reading_summaries.list_annotation_digests(s, sp, owner_reader("owner"))[0]["is_stale"] is True

    reading_summaries.generate_annotation_digest(s, sp, owner_reader("owner"), force=True, model_fn=mock_digest)
    assert reading_summaries.list_annotation_digests(s, sp, owner_reader("owner"))[0]["is_stale"] is False
    reading_highlights.update_highlight(s, hl_s["id"], owner_reader("owner"), {"note_text": "更新共享笔记"})
    assert reading_summaries.list_annotation_digests(s, sp, owner_reader("owner"))[0]["is_stale"] is True

    # 4. 在途守卫：生成中途关门 -> 丢弃结果不写回
    def mock_org_lock(_p: dict[str, Any], _m: list[dict[str, Any]]) -> dict[str, Any]:
        reading_door.set_manual_lock(s, reason="测试关门")
        return {"model": "mock-org-v1", "content": json.dumps({"summary": "不应落库"}, ensure_ascii=False)}
    with pytest.raises((Conflict, Forbidden), match="关门|门锁|暂停"):
        reading_summaries.generate_chapter_summary(s, sp, 0, owner_reader("owner"), force=True, model_fn=mock_org_lock)
    assert reading_summaries.list_chapter_summaries(s, sp, owner_reader("owner"))[0]["summary_text"] == "人工修订版摘要"
    reading_door.open_door(s)

    # 5. 独立私书空间（无 persona_id）仍可正常运行摘要
    solo_book = _import_multi_chapter(s, "solo", [("第一章 独处", "独自在餐车读完第一页。")])
    with closing(connect(s.db_path)) as conn:
        solo_sp = str(conn.execute("SELECT id FROM reading_spaces WHERE book_id = ? AND space_kind = 'solo'", (solo_book["book"]["id"],)).fetchone()[0])
    reading_organizer.acknowledge_organizer_disclosure(s, solo_sp, owner_reader("owner"))
    solo_sum = reading_summaries.generate_chapter_summary(s, solo_sp, 0, owner_reader("owner"), model_fn=mock_org)["summary"]
    assert solo_sum["space_id"] == solo_sp

    # 6. 零污染日常长期记忆表
    assert _daily_memory_counts(s.db_path) == before_mem


def test_36_chapter_fact_version_as_of_anti_spoiler(tmp_path: Path):
    s = _make_settings(tmp_path)
    chapters = [(f"第{i+1}章 站台{i+1}", f"第{i+1}章正文内容。") for i in range(36)]
    chapters[2] = ("第3章 初查", "众人以为顾舟只是普通列车员。")
    chapters[35] = ("第36章 反转", "FACT_CH36_SECRET 顾舟其实是列车总设计师。")
    book = _import_multi_chapter(s, "mystery36", chapters)
    sp = reading_spaces.invite_persona_space(s, book["book"]["id"], "p_soren", boundary_mode="accompany")["id"]
    ch2 = reading_reader.get_chapter(s, sp, 2, owner_reader("owner"))
    ch35 = reading_reader.get_chapter(s, sp, 35, owner_reader("owner"))

    # 仅标记到第 3 章已读
    p_end_ch2 = ch2["paragraphs"][-1]
    reading_permissions.record_chapter_opened(s, sp, 0, owner_reader("owner"))
    reading_permissions.record_chapter_opened(s, sp, 1, owner_reader("owner"))
    reading_permissions.record_chapter_opened(s, sp, 2, owner_reader("owner"))
    reading_reader.update_progress(
        s, sp, owner_reader("owner"),
        chapter_index=2, para_index=p_end_ch2["para_index"], char_offset=len(p_end_ch2["text"]),
        read_spans=[[0, 0, p_end_ch2["para_index"], len(p_end_ch2["text"])]],
        mark_read=True, expected_revision=0,
    )
    f1 = reading_facts.record_fact_version(s, sp, owner_reader("owner"), {
        "entity_kind": "character", "entity_name": "顾舟", "fact_key": "身份", "fact_value": "普通列车员",
        "known_at_chapter": 2, "known_at_para": p_end_ch2["para_index"], "known_at_char": 2,
    })
    p_ch35 = ch35["paragraphs"][-1]
    f2 = reading_facts.record_fact_version(s, sp, owner_reader("owner"), {
        "entity_kind": "character", "entity_name": "顾舟", "fact_key": "身份", "fact_value": "列车总设计师_CH36_SECRET",
        "known_at_chapter": 35, "known_at_para": p_ch35["para_index"], "known_at_char": 2,
    })
    assert f1["fact_version"] == 1
    assert f2["fact_version"] == 2
    assert f2["supersedes_id"] == f1["id"]

    # 第 3 章视角与人格读取均绝不能见到第 36 章反转
    early_owner = reading_facts.list_facts_as_of(s, sp, owner_reader("owner"), as_of_chapter=2)
    assert [f["fact_value"] for f in early_owner] == ["普通列车员"]
    early_persona = reading_facts.list_facts_as_of(s, sp, persona_reader("p_soren"))
    assert "CH36_SECRET" not in json.dumps(early_persona, ensure_ascii=False)
    assert [f["fact_value"] for f in early_persona] == ["普通列车员"]

    # 第 36 章视角返回 v2
    late_owner = reading_facts.list_facts_as_of(s, sp, owner_reader("owner"), as_of_chapter=35)
    assert [f["fact_value"] for f in late_owner] == ["列车总设计师_CH36_SECRET"]
