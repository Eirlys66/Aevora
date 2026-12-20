"""月度认知整理（批次任务）：迁移、装箱封批、计数推进、合并/升格/连线。"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import sqlite3

import pytest
from dataclasses import replace
from pathlib import Path

from historical_schema_fixtures import read_historical_schema

from app.db import connect
from app.services import daily_cognition_planner as planner
from test_cognition_layer import _persona_and_turn
from app.services import daily_cognition_review, daily_self_awareness


def _persona(client) -> dict:
    return client.post("/api/daily/personas", json={"label": "整理测试", "ai_persona": "准确"}).json()


def _t3(settings, persona_id: str, title: str, body: str, key: str) -> dict:
    return daily_self_awareness.create_self_awareness(
        settings, persona_id, title, body,  key,
    )


def _state(settings, persona_id: str) -> dict:
    conn = connect(settings.db_path)
    try:
        return {row["id"]: dict(row) for row in conn.execute(
            "SELECT id,status,review_miss_count,resolved_kind,resolved_into "
            "FROM daily_self_awareness WHERE persona_id=?", (persona_id,),
        ).fetchall()}
    finally:
        conn.close()


def _plan(settings, opened: dict, decisions: list[dict], *, now: str | None = None) -> dict:
    explicit = {item["t3_id"] for item in decisions}
    decisions = decisions + [
        {"t3_id": entry["t3_id"], "action": "keep"}
        for entry in opened["entries"] if entry["t3_id"] not in explicit
    ]
    return daily_cognition_review.record_plan(
        settings, opened["run_id"], opened["token"], decisions, now=now,
    )


def _shift_days(days: int) -> str:
    """造一个跨月的时间戳：同月内一条目只审一次是正确语义，多轮要跨月模拟。"""
    from datetime import datetime, timedelta, timezone

    dt = datetime.now(timezone.utc) + timedelta(days=days)
    return dt.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _run_all_keep(settings, persona_id: str, *, now: str | None = None,
                  force: bool = False) -> dict:
    opened = daily_cognition_review.open_batch(settings, persona_id, now=now, force=force)
    assert opened["status"] == "opened"
    _plan(settings, opened, [], now=now)
    daily_cognition_review.apply_batch(settings, opened["run_id"], opened["token"], now=now)
    return daily_cognition_review.close_batch(settings, opened["run_id"], opened["token"], now=now)


def test_upgrade_v112_from_v111_preserves_data(tmp_path):
    v111_schema = read_historical_schema(111)
    db_path = tmp_path / "v111.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(v111_schema)
    conn.execute("INSERT INTO meta (key,value,updated_at) VALUES ('schema_version','111','2026-01-01T00:00:00Z')")
    conn.execute(
        "INSERT INTO daily_personas (id,label,created_at,updated_at) "
        "VALUES ('p1','旧人格','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO daily_self_awareness (id,persona_id,title,status,created_at,updated_at) "
        "VALUES ('t3_1','p1','旧认知','active','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')"
    )
    conn.commit()
    conn.close()

    script = Path(__file__).resolve().parents[2] / "scripts" / "upgrade_v112.py"
    for _round in range(2):
        result = subprocess.run([sys.executable, str(script), str(db_path)],
                                capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
    conn = sqlite3.connect(str(db_path))
    try:
        version = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        kept = conn.execute("SELECT COUNT(*) FROM daily_self_awareness").fetchone()[0]
    finally:
        conn.close()
    assert version == "112"
    assert {"daily_cognition_review_runs", "daily_cognition_review_items",
            "daily_cognition_review_state"} <= tables
    assert kept == 1


def test_open_batch_seals_by_budget_and_waits_for_previous(client, settings):
    persona = _persona(client)
    for index in range(3):
        _t3(settings, persona["id"], f"认知 {index}", "正文" * 600, f"cogbatch-{index:04d}")
    opened = daily_cognition_review.open_batch(settings, persona["id"], batch_chars=1000)
    assert opened["status"] == "opened"
    assert len(opened["entries"]) == 1
    assert opened["remaining"] == 2
    # 上一批没 done，不开下一批
    again = daily_cognition_review.open_batch(settings, persona["id"], batch_chars=1000)
    assert again["status"] == "batch_pending"


def test_explicit_keep_and_sink_actions_are_recorded(client, settings):
    persona = _persona(client)
    first = _t3(settings, persona["id"], "甲", "正文甲", "cogplan-a-0001")
    _t3(settings, persona["id"], "乙", "正文乙", "cogplan-b-0001")
    opened = daily_cognition_review.open_batch(settings, persona["id"])
    result = _plan(settings, opened, [{"t3_id": first["id"], "action": "sink",
                                       "reason": "已经不需要了"}])
    # 测试助手明确声明其余条目 keep，执行层不补隐式动作
    conn = connect(settings.db_path)
    try:
        actions = {row["t3_id"]: row["action"] for row in conn.execute(
            "SELECT t3_id,action FROM daily_cognition_review_items WHERE run_id=?",
            (opened["run_id"],),
        ).fetchall()}
    finally:
        conn.close()
    assert sorted(actions.values()) == ["keep", "sink"]
    assert result["by_action"] == {"sink": 1, "keep": 1}


def test_mutual_merge_required(client, settings):
    persona = _persona(client)
    first = _t3(settings, persona["id"], "甲", "正文甲", "cogmerge-a-0001")
    second = _t3(settings, persona["id"], "乙", "正文乙", "cogmerge-b-0001")
    opened = daily_cognition_review.open_batch(settings, persona["id"])
    import pytest
    from app.errors import InvalidRequest
    with pytest.raises(InvalidRequest, match="都要声明 merge"):
        _plan(settings, opened, [
            {"t3_id": first["id"], "action": "merge", "target_t3_id": second["id"]},
        ])


def test_merge_creates_new_t3_and_keeps_originals(client, settings):
    persona = _persona(client)
    first = _t3(settings, persona["id"], "甲", "正文甲", "cogmerge2-a-0001")
    second = _t3(settings, persona["id"], "乙", "正文乙", "cogmerge2-b-0001")
    opened = daily_cognition_review.open_batch(settings, persona["id"])
    _plan(settings, opened, [
        {"t3_id": first["id"], "action": "merge", "target_t3_id": second["id"]},
        {"t3_id": second["id"], "action": "merge", "target_t3_id": first["id"]},
    ])
    pair = "|".join(sorted([first["id"], second["id"]]))
    daily_cognition_review.apply_batch(
        settings, opened["run_id"], opened["token"],
        {f"merge:{pair}": {"title": "甲乙的合体", "body": "两段经历说的是同一件事。"}},
    )
    rows = _state(settings, persona["id"])
    assert rows[first["id"]]["status"] == "inactive"
    assert rows[first["id"]]["resolved_kind"] == "merged"
    target = rows[first["id"]]["resolved_into"]
    assert rows[second["id"]]["resolved_into"] == target
    assert rows[target]["status"] == "active"


def test_promote_creates_t4_and_marks_promoted(client, settings):
    persona = _persona(client)
    entry = _t3(settings, persona["id"], "我慢热", "我需要时间才信任一个人。", "cogpromote-0001")
    opened = daily_cognition_review.open_batch(settings, persona["id"])
    _plan(settings, opened, [{"t3_id": entry["id"], "action": "promote", "reason": "稳定"}])
    daily_cognition_review.apply_batch(
        settings, opened["run_id"], opened["token"],
        {f"promote:{entry['id']}": {"title": "慢热", "body": "我需要时间建立信任。"}},
    )
    rows = _state(settings, persona["id"])
    assert rows[entry["id"]]["status"] == "inactive"
    assert rows[entry["id"]]["resolved_kind"] == "promoted"
    conn = connect(settings.db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM daily_core_memories WHERE id=?",
                            (rows[entry["id"]]["resolved_into"],)).fetchone()[0] == 1
    finally:
        conn.close()


def test_miss_count_accumulates_and_auto_inactivates(client, settings):
    persona = _persona(client)
    entry = _t3(settings, persona["id"], "待定", "暂时不重要。", "cogmiss-0001")
    _run_all_keep(settings, persona["id"])
    assert _state(settings, persona["id"])[entry["id"]]["review_miss_count"] == 1
    _run_all_keep(settings, persona["id"], now=_shift_days(40), force=True)
    row = _state(settings, persona["id"])[entry["id"]]
    assert row["status"] == "inactive"
    assert row["review_miss_count"] == 2
    assert row["resolved_kind"] is None


def test_group_reset_clears_miss_for_connected_entries(client, settings):
    persona = _persona(client)
    first = _t3(settings, persona["id"], "甲", "正文甲", "coggroup-a-0001")
    second = _t3(settings, persona["id"], "乙", "正文乙", "coggroup-b-0001")
    # 先各攒一次 keep，再看"甲被整理到"能否把乙一起清零
    _run_all_keep(settings, persona["id"])
    assert _state(settings, persona["id"])[second["id"]]["review_miss_count"] == 1
    conn = connect(settings.db_path)
    try:
        with conn:
            conn.execute(
                "INSERT INTO daily_cognition_links (persona_id,entry_id,related_entry_id,kind,created_at) "
                "VALUES (?,?,?,'connected','2026-01-01T00:00:00Z')",
                (persona["id"], *sorted([first["id"], second["id"]])),
            )
    finally:
        conn.close()
    later = _shift_days(40)
    opened = daily_cognition_review.open_batch(settings, persona["id"], now=later, force=True)
    assert opened["status"] == "opened"
    _plan(settings, opened, [{"t3_id": first["id"], "action": "sink", "reason": "并掉了"}], now=later)
    daily_cognition_review.apply_batch(settings, opened["run_id"], opened["token"], now=later)
    daily_cognition_review.close_batch(settings, opened["run_id"], opened["token"], now=later)
    rows = _state(settings, persona["id"])
    assert rows[first["id"]]["status"] == "inactive"
    assert rows[second["id"]]["review_miss_count"] == 0
    assert rows[second["id"]]["status"] == "active"


def test_link_this_round_makes_whole_group_count_as_reviewed(client, settings):
    """本轮新连线把三条并成一组：丙自己判保留不动，但组里的乙被连线 → 丙也算整理到。"""
    persona = _persona(client)
    first = _t3(settings, persona["id"], "甲", "正文甲", "coglink-a-0001")
    second = _t3(settings, persona["id"], "乙", "正文乙", "coglink-b-0001")
    third = _t3(settings, persona["id"], "丙", "正文丙", "coglink-c-0001")
    # 上一轮留下的连线：乙—丙 一组，甲 独立
    conn = connect(settings.db_path)
    try:
        with conn:
            conn.execute(
                "INSERT INTO daily_cognition_links (persona_id,entry_id,related_entry_id,kind,created_at) "
                "VALUES (?,?,?,'connected','2026-01-01T00:00:00Z')",
                (persona["id"], *sorted([second["id"], third["id"]])),
            )
    finally:
        conn.close()
    _run_all_keep(settings, persona["id"])
    assert _state(settings, persona["id"])[third["id"]]["review_miss_count"] == 1

    later = _shift_days(40)
    opened = daily_cognition_review.open_batch(settings, persona["id"], now=later, force=True)
    assert opened["status"] == "opened"
    # 本轮只声明"甲 连线 乙"，丙不提 → 默认保留不动
    _plan(settings, opened, [{"t3_id": first["id"], "action": "link",
                              "target_t3_id": second["id"], "reason": "同一件事"}], now=later)
    daily_cognition_review.apply_batch(settings, opened["run_id"], opened["token"], now=later)
    daily_cognition_review.close_batch(settings, opened["run_id"], opened["token"], now=later)

    rows = _state(settings, persona["id"])
    for entry in (first, second, third):
        assert rows[entry["id"]]["review_miss_count"] == 0, entry["title"]
        assert rows[entry["id"]]["status"] == "active", entry["title"]


def test_latest_review_exposes_log(client, settings):
    persona = _persona(client)
    _t3(settings, persona["id"], "记一笔", "正文", "coglog-0001")
    _run_all_keep(settings, persona["id"])
    latest = daily_cognition_review.latest_review(settings, persona["id"])
    assert latest["run"]["status"] == "done"
    assert latest["items"][0]["action"] == "keep"


# ── 模型规划层 ────────────────────────────────────────────────────


def _enabled(settings, **kwargs):
    """Settings 是 frozen dataclass：开关只能在测试里换一个实例，不能就地赋值。"""
    return replace(settings, cognition_review_enabled=True, **kwargs)


def _profile(settings) -> None:
    """配一个假档案：请求会被替换掉，这里只是让 get_chat_profile 不报"未配置"。"""
    path = settings.db_path.parent / "model_profiles.json"
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    data["cognition_processing"] = {"base_url": "http://127.0.0.1:9/v1", "api_key": "k", "model": "m"}
    data["memory_processing"] = {"base_url": "http://127.0.0.1:9/v1",
                                 "model": "fake-planner", "api_key": "x"}
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _fake_model(monkeypatch, decisions, *, content=None, fenced=False):
    """替换 HTTP 调用：规划返回 decisions，补正文返回固定 JSON。记下调用次数。"""
    calls: list[list[dict]] = []

    def fake(profile, messages, *, timeout=120):
        calls.append(messages)
        if "整理成一条新的认知条目" in messages[0]["content"]:
            payload = json.dumps(content or {"title": "整理后的条目", "body": "整理后的正文"},
                                 ensure_ascii=False)
        else:
            if decisions is None:
                ids = re.findall(r"^- id=([^｜]+)｜", messages[1]["content"], re.M)
                payload = json.dumps({"decisions": [
                    {"t3_id": item, "action": "keep", "reason": "占位"} for item in ids
                ]}, ensure_ascii=False)
            else:
                payload = json.dumps({"decisions": decisions}, ensure_ascii=False)
        return f"```json\n{payload}\n```" if fenced else payload

    monkeypatch.setattr(planner, "_request", fake)
    return calls


def _new_t3_titles(settings, persona_id: str) -> list[str]:
    conn = connect(settings.db_path)
    try:
        return [str(row[0]) for row in conn.execute(
            "SELECT title FROM daily_self_awareness WHERE persona_id=? AND origin='curated'",
            (persona_id,),
        ).fetchall()]
    finally:
        conn.close()


def test_planner_plans_once_and_fills_merge_body(client, settings, monkeypatch):
    persona = _persona(client)
    first = _t3(settings, persona["id"], "甲", "正文甲", "cogplan-a-0001")
    second = _t3(settings, persona["id"], "乙", "正文乙", "cogplan-b-0001")
    third = _t3(settings, persona["id"], "丙", "正文丙", "cogplan-c-0001")
    _profile(settings)
    calls = _fake_model(monkeypatch, [
        {"t3_id": first["id"], "action": "merge", "target_t3_id": second["id"], "reason": "同一件事"},
        {"t3_id": second["id"], "action": "merge", "target_t3_id": first["id"], "reason": "同一件事"},
        {"t3_id": third["id"], "action": "keep", "reason": "还不到时候"},
    ])

    summary = planner.run_round(_enabled(settings), persona["id"])

    assert summary["aborted"] == 0, summary
    assert len(calls) == 2, "一次规划 + 一次合并正文，不该逐条调"
    rows = _state(settings, persona["id"])
    assert rows[first["id"]]["status"] == "inactive"
    assert rows[first["id"]]["resolved_kind"] == "merged"
    assert rows[second["id"]]["status"] == "inactive"
    assert rows[third["id"]]["status"] == "active"
    assert rows[third["id"]]["review_miss_count"] == 1, "丙单独一组，keep → +1"
    assert "整理后的条目" in _new_t3_titles(settings, persona["id"])


def test_planner_accepts_fenced_json(client, settings, monkeypatch):
    persona = _persona(client)
    _t3(settings, persona["id"], "甲", "正文甲", "cogfence-0001")
    _profile(settings)
    _fake_model(monkeypatch, None, fenced=True)

    summary = planner.run_round(_enabled(settings), persona["id"])
    assert summary["aborted"] == 0, summary


def test_planner_fills_omitted_entry_as_keep(client, settings, monkeypatch):
    """模型漏掉一条：规划层补「保留不动」，整批照常走完，遗漏也累计一次。"""
    persona = _persona(client)
    first = _t3(settings, persona["id"], "甲", "正文甲", "cogomit-a-0001")
    second = _t3(settings, persona["id"], "乙", "正文乙", "cogomit-b-0001")
    _profile(settings)
    _fake_model(monkeypatch, [
        {"t3_id": first["id"], "action": "sink", "reason": "已经不需要了"},
    ])

    summary = planner.run_round(_enabled(settings), persona["id"])

    assert summary["aborted"] == 0, summary
    rows = _state(settings, persona["id"])
    assert rows[first["id"]]["status"] == "inactive", "模型明确沉淀的那条照办"
    assert rows[second["id"]]["status"] == "active"
    assert rows[second["id"]]["review_miss_count"] == 1, "模型没提到的按保留不动 +1"


def test_planner_aborts_batch_on_unknown_id(client, settings, monkeypatch):
    persona = _persona(client)
    entry = _t3(settings, persona["id"], "甲", "正文甲", "cogbadid-0001")
    _profile(settings)
    _fake_model(monkeypatch, [{"t3_id": "t3-not-in-batch", "action": "keep", "reason": "编的"}])

    summary = planner.run_round(_enabled(settings), persona["id"])

    assert summary["aborted"] == 1
    row = _state(settings, persona["id"])[entry["id"]]
    assert row["status"] == "active" and row["review_miss_count"] == 0, "整批作废，不动条目"


def test_planner_aborts_batch_when_model_unavailable(client, settings, monkeypatch):
    persona = _persona(client)
    entry = _t3(settings, persona["id"], "甲", "正文甲", "cogdown-0001")
    _profile(settings)

    def boom(profile, messages, *, timeout=120):
        raise planner.ServiceUnavailable("模型挂了")

    monkeypatch.setattr(planner, "_request", boom)
    summary = planner.run_round(_enabled(settings), persona["id"])

    assert summary["aborted"] == 1
    row = _state(settings, persona["id"])[entry["id"]]
    assert row["status"] == "active" and row["review_miss_count"] == 0


def test_run_round_splits_when_budget_full(client, settings, monkeypatch):
    persona = _persona(client)
    for index in range(30):
        _t3(settings, persona["id"], f"条目{index}", "正" * 100, f"cogsplit-{index:04d}")
    _profile(settings)
    _fake_model(monkeypatch, None)

    summary = planner.run_round(
        _enabled(settings, cognition_review_batch_chars=3000), persona["id"],
    )

    assert summary["aborted"] == 0, summary
    batches = summary["rounds"][0]["batches"]
    done = [item for item in batches if item.get("status") == "done"]
    assert len(done) >= 2, f"预算装不下应拆批，实际 {batches}"
    # 全部覆盖后由 open_batch 的 empty 分支封月
    assert batches[-1].get("status") == "empty", batches
    conn = connect(settings.db_path)
    try:
        dupes = conn.execute(
            "SELECT t3_id, COUNT(*) AS n FROM daily_cognition_review_items "
            "GROUP BY t3_id HAVING n > 1"
        ).fetchall()
    finally:
        conn.close()
    assert not dupes, f"同一条目被重复送审：{dupes}"


def test_run_round_respects_switch(client, settings, monkeypatch):
    assert planner.run_round(settings) == {"enabled": False,
                                           "reason": "未启用（AEVORA_COGNITION_REVIEW=1 才跑）"}


def test_cognition_review_api_exposes_log(client, settings, monkeypatch):
    persona = _persona(client)
    _t3(settings, persona["id"], "甲", "正文甲", "cogapi-0001")
    _profile(settings)
    _fake_model(monkeypatch, None)
    planner.run_round(_enabled(settings), persona["id"])

    payload = client.get(f"/api/daily/personas/{persona['id']}/cognition-review").json()
    assert payload["enabled"] is False or payload["enabled"] is True
    assert payload["latest"]["run"]["status"] == "done"
    assert payload["latest"]["items"], "日志要能查到每条的动作与原因"


def test_planner_completes_one_sided_merge(client, settings, monkeypatch):
    """模型只说「甲并进乙」时，planner 补上反向声明；乙的 keep 以 merge 为准。"""
    persona = _persona(client)
    first = _t3(settings, persona["id"], "甲", "正文甲", "cogoneside-a-0001")
    second = _t3(settings, persona["id"], "乙", "正文乙", "cogoneside-b-0001")
    _profile(settings)
    calls = _fake_model(monkeypatch, [
        {"t3_id": first["id"], "action": "merge", "target_t3_id": second["id"], "reason": "同一件事"},
        {"t3_id": second["id"], "action": "keep", "reason": "本来没打算动"},
    ])

    summary = planner.run_round(_enabled(settings), persona["id"])

    assert summary["aborted"] == 0, summary
    assert len(calls) == 2, "一次规划 + 一次合并正文"
    rows = _state(settings, persona["id"])
    assert rows[first["id"]]["resolved_kind"] == "merged"
    assert rows[second["id"]]["resolved_kind"] == "merged", "keep 不能把合并挡回去"


def test_planner_merges_three_when_one_points_to_two(client, settings, monkeypatch):
    """甲同时指向乙和丙：三条并成一条。合并不限数量，指向多条不再是歧义。"""
    persona = _persona(client)
    first = _t3(settings, persona["id"], "甲", "正文甲", "cogambig-a-0001")
    second = _t3(settings, persona["id"], "乙", "正文乙", "cogambig-b-0001")
    third = _t3(settings, persona["id"], "丙", "正文丙", "cogambig-c-0001")
    _profile(settings)
    calls = _fake_model(monkeypatch, [
        {"t3_id": first["id"], "action": "merge",
         "target_t3_ids": [second["id"], third["id"]], "reason": "同一件事"},
    ])

    summary = planner.run_round(_enabled(settings), persona["id"])

    assert summary["aborted"] == 0, summary
    assert len(calls) == 2, "一次规划 + 一次三条合并正文"
    rows = _state(settings, persona["id"])
    products = {rows[entry["id"]]["resolved_into"] for entry in (first, second, third)}
    assert len(products) == 1 and None not in products, "三条要并进同一条产物"
    for entry in (first, second, third):
        assert rows[entry["id"]]["status"] == "inactive", entry["title"]
        assert rows[entry["id"]]["resolved_kind"] == "merged", entry["title"]


def test_planner_merges_chain_declaration(client, settings, monkeypatch):
    """A→B、B→C 的链式声明 = 三条一组，按连通分量成组，不当作歧义作废。"""
    persona = _persona(client)
    first = _t3(settings, persona["id"], "甲", "正文甲", "cogchain-a-0001")
    second = _t3(settings, persona["id"], "乙", "正文乙", "cogchain-b-0001")
    third = _t3(settings, persona["id"], "丙", "正文丙", "cogchain-c-0001")
    _profile(settings)
    _fake_model(monkeypatch, [
        {"t3_id": first["id"], "action": "merge", "target_t3_id": second["id"], "reason": "像"},
        {"t3_id": second["id"], "action": "merge", "target_t3_id": third["id"], "reason": "也像"},
    ])

    summary = planner.run_round(_enabled(settings), persona["id"])

    assert summary["aborted"] == 0, summary
    rows = _state(settings, persona["id"])
    products = {rows[entry["id"]]["resolved_into"] for entry in (first, second, third)}
    assert len(products) == 1 and None not in products


def test_merge_three_moves_links_and_merges_sources(client, settings):
    """三条合并：一条产物、三条都 inactive、原有连线整体搬到产物上。"""
    persona = _persona(client)
    first = _t3(settings, persona["id"], "甲", "正文甲", "cogthree-a-0001")
    second = _t3(settings, persona["id"], "乙", "正文乙", "cogthree-b-0001")
    third = _t3(settings, persona["id"], "丙", "正文丙", "cogthree-c-0001")
    outsider = _t3(settings, persona["id"], "丁", "正文丁", "cogthree-d-0001")
    conn = connect(settings.db_path)
    try:
        with conn:
            conn.execute(
                "INSERT INTO daily_cognition_links (persona_id,entry_id,related_entry_id,kind,created_at) "
                "VALUES (?,?,?,'connected','2026-01-01T00:00:00Z')",
                (persona["id"], *sorted([first["id"], outsider["id"]])),
            )
    finally:
        conn.close()

    opened = daily_cognition_review.open_batch(settings, persona["id"])
    assert opened["status"] == "opened"
    ids = sorted([first["id"], second["id"], third["id"]])
    _plan(settings, opened, [
        {"t3_id": ids[index], "action": "merge",
         "target_t3_id": ids[(index + 1) % len(ids)], "reason": "同一件事"}
        for index in range(len(ids))
    ])
    daily_cognition_review.apply_batch(
        settings, opened["run_id"], opened["token"],
        {f"merge:{'|'.join(ids)}": {"title": "合并后的条目", "body": "合并后的正文"}},
    )

    rows = _state(settings, persona["id"])
    products = {rows[t3_id]["resolved_into"] for t3_id in ids}
    assert len(products) == 1 and None not in products
    product_id = products.pop()
    for t3_id in ids:
        assert rows[t3_id]["status"] == "inactive" and rows[t3_id]["resolved_kind"] == "merged"
    edges = _edges(settings, persona["id"])
    assert tuple(sorted((outsider["id"], product_id))) in edges, "原连线要继承到产物"
    assert all(t3_id not in edge for t3_id in ids for edge in edges), "不能留指向被合并条目的边"
    assert _new_t3_titles(settings, persona["id"]).count("合并后的条目") == 1, "三条只产出一条新条目"


def test_no_new_cognition_seals_month_and_mid_month_addition_waits(client, settings):
    """当月判定没有新增就封月：月中后来冒出的条目不当场再审，等下一轮。"""
    persona = _persona(client)
    first = daily_cognition_review.open_batch(settings, persona["id"])
    assert first["status"] == "no_new", first
    assert first["next_due_at"] > first["month"] + "-28", first
    _t3(settings, persona["id"], "新条目", "正文", "cogwait-0001")
    same_month = daily_cognition_review.open_batch(settings, persona["id"])
    assert same_month["status"] == "not_due", same_month
    next_month = daily_cognition_review.open_batch(settings, persona["id"], now=_shift_days(40))
    assert next_month["status"] == "opened", next_month


def test_first_ever_review_counts_existing_cognition(client, settings):
    """从没整理过的人格：存量认知都算新增，第一次轮询就该审，不能永久空转。"""
    persona = _persona(client)
    old = _t3(settings, persona["id"], "旧条目", "正文", "cogfirst-0001")
    conn = connect(settings.db_path)
    try:
        with conn:
            conn.execute(
                "UPDATE daily_self_awareness SET created_at='2026-01-01T00:00:00Z',"
                "updated_at='2026-01-01T00:00:00Z' WHERE id=?", (old["id"],),
            )
    finally:
        conn.close()

    opened = daily_cognition_review.open_batch(settings, persona["id"])
    assert opened["status"] == "opened", opened
    conn = connect(settings.db_path)
    try:
        pending = {str(row[0]) for row in conn.execute(
            "SELECT t3_id FROM daily_cognition_review_items WHERE run_id=?",
            (opened["run_id"],),
        ).fetchall()}
    finally:
        conn.close()
    assert old["id"] in pending, "存量条目必须进第一批"


def test_done_month_ignores_new_cognition_until_next_month(client, settings, monkeypatch):
    """本月已经整理完：月中新建的认知不进本月的批，留到下一轮月度整理。"""
    persona = _persona(client)
    # 存量条目先于批次存在：批在 11-01 跑完，月中新增的条目 created_at 晚于它
    elder = _t3(settings, persona["id"], "甲", "正文甲", "cogmid-0001")
    conn = connect(settings.db_path)
    try:
        with conn:
            conn.execute(
                "UPDATE daily_self_awareness SET created_at='2026-10-31T00:00:00Z',"
                "updated_at='2026-10-31T00:00:00Z' WHERE id=?", (elder["id"],),
            )
    finally:
        conn.close()
    _run_all_keep(settings, persona["id"], now="2026-11-01T00:00:00Z")

    # Both creation and polling belong to the same synthetic month, regardless
    # of the host calendar (a real December poll correctly starts a new month).
    mid_month = "2026-11-15T00:00:00Z"
    monkeypatch.setattr(daily_self_awareness, "utcnow_iso", lambda: mid_month)
    fresh = _t3(settings, persona["id"], "月中新增", "正文", "cogmid-0002")
    same_month = daily_cognition_review.open_batch(settings, persona["id"], now=mid_month)
    assert same_month["status"] == "empty", same_month
    assert same_month["deferred"] == 1, same_month

    next_month = daily_cognition_review.open_batch(settings, persona["id"], now="2026-12-01T00:00:00Z")
    assert next_month["status"] == "opened", next_month
    conn = connect(settings.db_path)
    try:
        pending = {str(row[0]) for row in conn.execute(
            "SELECT t3_id FROM daily_cognition_review_items WHERE run_id=?",
            (next_month["run_id"],),
        ).fetchall()}
    finally:
        conn.close()
    assert fresh["id"] in pending, "上月新建的条目要在下一轮补上"


def test_cognition_added_during_first_batch_waits_for_next_month(client, settings):
    """第一批执行期间新增的认知不进本轮任何后续批次；之后没有别的动静，下月也能触发。"""
    persona = _persona(client)
    body = "正" * 300
    first = _t3(settings, persona["id"], "甲", body, "cogdur-a-0001")
    second = _t3(settings, persona["id"], "乙", body, "cogdur-b-0001")

    # 预算只够装一组：本轮名单 = {甲, 乙}，第一批只带甲
    opened = daily_cognition_review.open_batch(settings, persona["id"], batch_chars=700)
    assert opened["status"] == "opened", opened
    assert len(opened["entries"]) == 1, opened
    packed_first = opened["entries"][0]["t3_id"]
    pending_second = second["id"] if packed_first == first["id"] else first["id"]

    # 第一批还在跑的时候进来一条新的
    mid = _t3(settings, persona["id"], "丙", body, "cogdur-c-0001")
    _plan(settings, opened, [])
    daily_cognition_review.apply_batch(settings, opened["run_id"], opened["token"], {})
    daily_cognition_review.close_batch(settings, opened["run_id"], opened["token"])

    # 第二批只接名单里的乙，丙被挡在外面
    second_batch = daily_cognition_review.open_batch(settings, persona["id"], batch_chars=700)
    assert second_batch["status"] == "opened", second_batch
    assert [entry["t3_id"] for entry in second_batch["entries"]] == [pending_second]
    assert second_batch["deferred"] == 1, second_batch
    _plan(settings, second_batch, [])
    daily_cognition_review.apply_batch(settings, second_batch["run_id"], second_batch["token"], {})
    daily_cognition_review.close_batch(settings, second_batch["run_id"], second_batch["token"])

    # 名单跑完就封月：丙不因为"还没审过"在本月再被抓一轮
    closing = daily_cognition_review.open_batch(settings, persona["id"], batch_chars=700)
    assert closing["status"] == "empty", closing
    assert closing["deferred"] == 1, closing

    # 之后没有任何新增，下月仍然要触发，并且把丙带上
    next_month = daily_cognition_review.open_batch(settings, persona["id"], now=_shift_days(40))
    assert next_month["status"] == "opened", next_month
    conn = connect(settings.db_path)
    try:
        pending = {str(row[0]) for row in conn.execute(
            "SELECT t3_id FROM daily_cognition_review_items WHERE run_id=?",
            (next_month["run_id"],),
        ).fetchall()}
    finally:
        conn.close()
    assert mid["id"] in pending, "整理期间新增的条目必须在下月被纳入"


def test_miss_counted_once_per_round(client, settings):
    """同一条目在一轮里被重复入批（失败重试、脏数据）也只推进一次 miss。"""
    persona = _persona(client)
    entry = _t3(settings, persona["id"], "待定", "暂时不重要。", "cogonce-0001")
    _run_all_keep(settings, persona["id"])
    assert _state(settings, persona["id"])[entry["id"]]["review_miss_count"] == 1

    now = _shift_days(1)
    month = str(now[:7])
    run_id, token = "cogr_dup_round", "cogrtok_dup_round"
    conn = connect(settings.db_path)
    try:
        with conn:
            conn.execute(
                "INSERT INTO daily_cognition_review_runs (id,persona_id,month,batch_no,status,"
                "token,lease_expires_at,batch_chars,summary,started_at,created_at) "
                "VALUES (?,?,?,2,'applied',?,?,16000,'{}',?,?)",
                (run_id, persona["id"], month, token, _shift_days(2), now, now),
            )
            conn.execute(
                "INSERT INTO daily_cognition_review_items (run_id,persona_id,t3_id,action,created_at) "
                "VALUES (?,?,?,'keep',?)",
                (run_id, persona["id"], entry["id"], now),
            )
    finally:
        conn.close()

    daily_cognition_review.close_batch(settings, run_id, token, now=now)
    assert _state(settings, persona["id"])[entry["id"]]["review_miss_count"] == 1, \
        "同一轮内不能二次累计 miss"


def test_aborted_batch_reopens_same_month_with_original_entries(client, settings):
    """作废的批已经放下，当月还能再开一批——否则一次失败等于整月不整理。"""
    persona = _persona(client)
    entry = _t3(settings, persona["id"], "甲", "正文甲", "cogabort-0001")
    first = daily_cognition_review.open_batch(settings, persona["id"])
    assert first["status"] == "opened"
    daily_cognition_review.abort_batch(settings, first["run_id"], first["token"], "模型输出不合规")

    again = daily_cognition_review.open_batch(settings, persona["id"])
    assert again["status"] == "opened", again
    assert again["batch_no"] == first["batch_no"] + 1
    assert [item["t3_id"] for item in again["entries"]] == [entry["id"]]


def _edges(settings, persona_id: str) -> set[tuple[str, str]]:
    conn = connect(settings.db_path)
    try:
        return {tuple(sorted((str(row[0]), str(row[1])))) for row in conn.execute(
            "SELECT entry_id,related_entry_id FROM daily_cognition_links "
            "WHERE persona_id=? AND kind='connected'", (persona_id,),
        ).fetchall()}
    finally:
        conn.close()


def _run_merge(client, settings, first: dict, second: dict, extra_decisions: list[dict],
               *, contents_title: str = "合并后的条目", now: str | None = None,
               force: bool = False) -> dict:
    persona = {"id": first["persona_id"]}
    opened = daily_cognition_review.open_batch(settings, persona["id"], now=now, force=force)
    assert opened["status"] == "opened"
    pair = sorted([first["id"], second["id"]])
    decisions = [
        {"t3_id": first["id"], "action": "merge", "target_t3_id": second["id"], "reason": "同一件事"},
        {"t3_id": second["id"], "action": "merge", "target_t3_id": first["id"], "reason": "同一件事"},
        *extra_decisions,
    ]
    _plan(settings, opened, decisions, now=now)
    daily_cognition_review.apply_batch(
        settings, opened["run_id"], opened["token"],
        {f"merge:{pair[0]}|{pair[1]}": {"title": contents_title, "body": "合并后的正文"}},
        now=now,
    )
    return {"persona": persona, "opened": opened, "new_id": _state(
        settings, persona["id"])[first["id"]]["resolved_into"]}


def test_link_to_merged_entry_points_at_new_t3(client, settings):
    """丙连的是乙，乙本轮被合并掉 → 这条连线要落在合并产物上，不能指向 inactive。"""
    persona = _persona(client)
    first = _t3(settings, persona["id"], "甲", "正文甲", "cogrepoint-a-0001")
    second = _t3(settings, persona["id"], "乙", "正文乙", "cogrepoint-b-0001")
    third = _t3(settings, persona["id"], "丙", "正文丙", "cogrepoint-c-0001")

    result = _run_merge(client, settings, first, second, [
        {"t3_id": third["id"], "action": "link", "target_t3_id": second["id"], "reason": "有关联"},
    ])
    edges = _edges(settings, result["persona"]["id"])
    assert tuple(sorted((third["id"], result["new_id"]))) in edges
    assert all(second["id"] not in edge for edge in edges), "不能留指向已合并条目的边"


def test_merge_carries_existing_links(client, settings):
    """甲—丙 原来就有连线；甲被合并后，这条线要整体搬到合并产物上。"""
    persona = _persona(client)
    first = _t3(settings, persona["id"], "甲", "正文甲", "cogcarry-a-0001")
    second = _t3(settings, persona["id"], "乙", "正文乙", "cogcarry-b-0001")
    third = _t3(settings, persona["id"], "丙", "正文丙", "cogcarry-c-0001")
    conn = connect(settings.db_path)
    try:
        with conn:
            conn.execute(
                "INSERT INTO daily_cognition_links (persona_id,entry_id,related_entry_id,kind,created_at) "
                "VALUES (?,?,?,'connected','2026-01-01T00:00:00Z')",
                (persona["id"], *sorted([first["id"], third["id"]])),
            )
    finally:
        conn.close()

    result = _run_merge(client, settings, first, second, [])
    edges = _edges(settings, result["persona"]["id"])
    assert tuple(sorted((third["id"], result["new_id"]))) in edges
    assert all(first["id"] not in edge for edge in edges)


# ── 审阅回归（2026-11-07）─────────────────────────────────────


def test_month_completes_after_round(client, settings, monkeypatch):
    """整月候选覆盖完要封月：第二次轮询必须是 not_due，保留不再被反复送审。"""
    persona = _persona(client)
    entry = _t3(settings, persona["id"], "月度一次", "正文", "audit-month-0001")
    _profile(settings)
    _fake_model(monkeypatch, None)
    first = planner.run_round(_enabled(settings), persona["id"])
    batches = first["rounds"][0]["batches"]
    assert batches[-1]["status"] == "empty", batches
    state = daily_cognition_review.review_state(settings, persona["id"])
    assert state["last_month"] is not None, f"整月完成后要封月：{state}"
    second = planner.run_round(_enabled(settings), persona["id"])
    assert second["rounds"][0]["batches"][-1]["status"] == "not_due"
    row = _state(settings, persona["id"])[entry["id"]]
    assert row["status"] == "active" and row["review_miss_count"] == 1, row


def test_merge_counts_as_review_for_existing_group(client, settings):
    """A—C 原是一组，A 本轮被合并：C 要随产物清零，不能被冤枉沉淀。"""
    persona = _persona(client)
    first = _t3(settings, persona["id"], "甲", "正文甲", "audit-group-a001")
    second = _t3(settings, persona["id"], "乙", "正文乙", "audit-group-b001")
    third = _t3(settings, persona["id"], "丙", "正文丙", "audit-group-c001")
    conn = connect(settings.db_path)
    try:
        with conn:
            conn.execute(
                "INSERT INTO daily_cognition_links (persona_id,entry_id,related_entry_id,kind,created_at) "
                "VALUES (?,?,?,'connected','2026-01-01T00:00:00Z')",
                (persona["id"], *sorted([first["id"], third["id"]])),
            )
    finally:
        conn.close()
    _run_all_keep(settings, persona["id"])
    result = _run_merge(client, settings, first, second, [], now=_shift_days(40), force=True)
    daily_cognition_review.close_batch(
        settings, result["opened"]["run_id"], result["opened"]["token"],
    )
    row = _state(settings, persona["id"])[third["id"]]
    assert row["status"] == "active" and row["review_miss_count"] == 0, row


def test_failed_apply_does_not_mutate_entries(client, settings):
    """升格正文不合法要整批拒掉：先声明的沉淀也不能生效。"""
    persona = _persona(client)
    first = _t3(settings, persona["id"], "甲", "正文", "audit-fail-a0001")
    second = _t3(settings, persona["id"], "乙", "正文", "audit-fail-b0001")
    opened = daily_cognition_review.open_batch(settings, persona["id"])
    assert opened["status"] == "opened"
    daily_cognition_review.record_plan(settings, opened["run_id"], opened["token"], [
        {"t3_id": first["id"], "action": "sink"},
        {"t3_id": second["id"], "action": "promote"},
    ])
    from app.errors import InvalidRequest
    with pytest.raises(InvalidRequest):
        daily_cognition_review.apply_batch(
            settings, opened["run_id"], opened["token"],
            {f"promote:{second['id']}": {"title": "核心认知", "body": "需要时间建立信任。"}},
        )
    daily_cognition_review.abort_batch(settings, opened["run_id"], opened["token"], "升格正文被拒")
    rows = _state(settings, persona["id"])
    assert rows[first["id"]]["status"] == "active", rows
    assert rows[second["id"]]["status"] == "active", rows


def test_read_linked_entry_expands_group(client, settings):
    """读认知要带出连线组成员：A—B—C 传递展开。"""
    persona = _persona(client)
    first = _t3(settings, persona["id"], "甲", "正文甲", "audit-read-a0001")
    second = _t3(settings, persona["id"], "乙", "正文乙", "audit-read-b0001")
    third = _t3(settings, persona["id"], "丙", "正文丙", "audit-read-c0001")
    opened = daily_cognition_review.open_batch(settings, persona["id"])
    daily_cognition_review.record_plan(settings, opened["run_id"], opened["token"], [
        {"t3_id": first["id"], "action": "link", "target_t3_id": second["id"]},
        {"t3_id": second["id"], "action": "link", "target_t3_id": third["id"]},
        {"t3_id": third["id"], "action": "keep"},
    ])
    daily_cognition_review.apply_batch(settings, opened["run_id"], opened["token"])
    daily_cognition_review.close_batch(settings, opened["run_id"], opened["token"])
    data = daily_self_awareness.read_self_awareness(settings, first["id"])
    linked_ids = {item["id"] for item in data["linked"]}
    assert linked_ids == {second["id"], third["id"]}, data["linked"]


def test_chat_evidence_is_readable(client, settings, monkeypatch):
    """chat 认知的对话原文出处要在读取时返回。"""
    persona, _conversation, user_id = _persona_and_turn(client, settings, monkeypatch)
    entry = daily_self_awareness.create_chat_self_awareness(
        settings, persona["id"], "对话认知", "我发现了自己的习惯", user_id, "audit-chat-0001",
    )
    data = daily_self_awareness.read_self_awareness(settings, entry["id"])
    assert data["source_chat_count"] == 1
    assert data["source_chat"][0]["source_user_message_id"] == user_id


def test_curated_merge_preserves_predecessor_links(client, settings, monkeypatch):
    """curated 认知合并：产物保留两个 merged_from 前身关联。"""
    persona, _conversation, _user_id = _persona_and_turn(client, settings, monkeypatch)
    first = _t3(settings, persona["id"], "甲", "正文甲", "audit-prov-a001")
    second = _t3(settings, persona["id"], "乙", "正文乙", "audit-prov-b001")
    result = _run_merge(client, settings, first, second, [])
    conn = connect(settings.db_path)
    try:
        merged_from = conn.execute(
            "SELECT COUNT(*) FROM daily_cognition_links "
            "WHERE entry_id=? AND kind='merged_from'", (result["new_id"],),
        ).fetchone()[0]
    finally:
        conn.close()
    assert merged_from == 2, merged_from
    data = daily_self_awareness.read_self_awareness(settings, result["new_id"])
    assert data["linked_truncated"] is False


def test_merge_product_not_repacked_same_month(client, settings):
    """合并产物本月不重入待办池：池空即封月，产物下月再审。"""
    persona = _persona(client)
    first = _t3(settings, persona["id"], "甲", "正文甲", "audit-product-a001")
    second = _t3(settings, persona["id"], "乙", "正文乙", "audit-product-b001")
    result = _run_merge(client, settings, first, second, [])
    daily_cognition_review.close_batch(
        settings, result["opened"]["run_id"], result["opened"]["token"],
    )
    opened = daily_cognition_review.open_batch(settings, persona["id"])
    assert opened["status"] == "empty", opened
    assert opened["products"] >= 1, opened
    state = daily_cognition_review.review_state(settings, persona["id"])
    assert state["last_month"] is not None, "池空要封月"


@pytest.fixture(autouse=True)
def no_retired_schema(client, settings):
    from cleanup_fixtures import without_legacy_tables
    without_legacy_tables(settings)
