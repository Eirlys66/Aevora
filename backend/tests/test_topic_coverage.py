"""更新任务领取与小模型覆盖检查。

这一批验的是**"该不该领、领到了怎么问、问完停在哪"**，不是"摘要写得好不好"
（那要真材料真模型看，不是单元测试能回答的）。模型全部是假响应，时间用
``now=`` 往前推：没有一行真的等 7 天，也没有一行真的连出去。

几处容易含混的口径，用例名里直接点出来：

* 数量与时间是两条**并列**的触发线，时间线只从**当前有效 pending 的原归属
  时间**算——已处理材料的时间不参与，候选轮那 14 天也不参与；
* 覆盖结论只是证据：不写 disposition、不建版本、不结束材料；
* 检查期间基准换版或冻结材料失效 → 整份作废（``aborted``），不"删掉那一份
  接着发"；
* 一次调用失败 → 计数退避、任务继续；租约过期**不算失败**，由恢复通道接手。
* ``covered`` 的段号不可用（越界/格式非法）→ **连结论一起降为 ``unclear``**：
  定位不上的"已覆盖"不能交给综合阶段吸收。
* 执行者发起的异常收尾必须带原 token；没有处理权就返回 ``lost``，不改任务、
  不写事件。调度器清理失效任务走另一条事务内重新核验的路。
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import timedelta

import pytest

from app.db import connect
from app.services import daily_topic_coverage as coverage, daily_topic_digests as digests

from test_topic_digests import (  # noqa: F401 — 复用同一套造数据工具
    FIVE_PARAGRAPHS,
    _configure,
    _minutes,
    _rows,
)
from test_topic_updates import (  # noqa: F401
    _active_topic,
    _age,
    _count,
    _iso,
    _new_material,
)

# 材料按正文里的标记区分：三份材料的标题都是"测试记忆"，只能认内容。
BODY_A = "甲材料：周三要交的东西还没动。\n\n甲材料：汤里的盐放少了。\n\n甲材料：明天再买一条鱼。"
BODY_B = "乙材料：摊主说挑鱼要看眼睛。\n\n乙材料：清亮的就新鲜。\n\n乙材料：周三之前买齐。"
BODY_C = "丙材料：下周的会改到周四。\n\n丙材料：记得带笔记本。\n\n丙材料：周五再确认一次。"


# ── 开关、读取与造现场 ──────────────────────────────────────
def _on(settings):
    """打开更新开关。``Settings`` 是 frozen dataclass，替换出一份只改开关的副本。"""
    return replace(settings, topic_update_enabled=True)


def _body(settings, topic_id: str) -> str:
    """当前摘要正文（与检查用的是同一条读路径、同一个 sha 校验）。"""
    row = _rows(
        settings,
        "SELECT r.relative_path, r.sha256 FROM daily_topic_digests d"
        " JOIN daily_topic_digest_revisions r ON r.id = d.current_revision_id"
        " WHERE d.topic_id=?",
        (topic_id,),
    )[0]
    return digests._read_digest_file(settings, row["relative_path"], row["sha256"])


def _basis(settings, topic_id: str) -> str:
    """正文里的一整句——``covered`` 的依据必须逐字出现。"""
    for line in _body(settings, topic_id).splitlines():
        text = line.strip()
        if text and not text.startswith("#"):
            return text
    return _body(settings, topic_id).strip()


def _current_revision(settings, topic_id: str) -> str:
    return _rows(
        settings, "SELECT current_revision_id FROM daily_topic_digests WHERE topic_id=?",
        (topic_id,),
    )[0]["current_revision_id"]


def _run(settings, run_id: str) -> dict:
    return _rows(
        settings, "SELECT * FROM daily_topic_synthesis_runs WHERE id=?", (run_id,)
    )[0]


def _items(settings) -> list[dict]:
    return _rows(
        settings,
        "SELECT i.* FROM daily_topic_coverage_items i"
        " JOIN daily_topic_coverage_checks c ON c.id = i.check_id"
        " ORDER BY i.created_at, i.material_id",
    )


def _aborted_events(settings, run_id: str | None = None) -> int:
    """这个任务被写过几条中止事件。事件是"谁把它作废了"的唯一凭据，要能数。"""
    sql = "SELECT COUNT(*) AS n FROM daily_memory_events WHERE type=?"
    params: list = [coverage.EVENT_ABORTED]
    if run_id:
        sql += " AND payload LIKE ?"
        params.append(f"%{run_id}%")
    return int(_rows(settings, sql, tuple(params))[0]["n"])


def _reply(**payload) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _boom(profile, messages):
    raise AssertionError("这一步不该调用模型")


def _steal(settings, run_id: str) -> None:
    """把处理权换给别人（模拟租约被接手）。"""
    conn = connect(settings.db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE daily_topic_synthesis_runs SET token='covtoken_other' WHERE id=?",
            (run_id,),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()


def _bump_digest(settings, topic_id: str) -> str:
    """模拟一次换版：新增一版摘要、把 digest 头指过去。

    只动存储层——这里要验的是"检查期间换版"这件事被不被发现。真实换版走综合
    发布那一笔，那条链另有专门用例，不在这里重复。
    """
    digest = _rows(
        settings, "SELECT * FROM daily_topic_digests WHERE topic_id=?", (topic_id,)
    )[0]
    topic = _rows(settings, "SELECT * FROM daily_topics WHERE id=?", (topic_id,))[0]
    old = _rows(
        settings, "SELECT * FROM daily_topic_digest_revisions WHERE id=?",
        (digest["current_revision_id"],),
    )[0]
    revision_id = f"digestrev_bump_{topic_id}"
    path = digests._digest_path(str(topic["persona_id"]), topic_id, revision_id)
    body = _body(settings, topic_id) + "\n\n补一句新的。"
    sha = digests._write_digest_file(settings, path, body)
    stamp = _iso(timedelta(0))
    conn = connect(settings.db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO daily_topic_digest_revisions "
            "(id,digest_id,persona_id,topic_id,revision_no,title,relative_path,sha256,"
            "body_chars,state,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,'current',?)",
            (revision_id, digest["id"], topic["persona_id"], topic_id,
             int(old["revision_no"]) + 1, old["title"], path, sha, len(body), stamp),
        )
        conn.execute(
            "UPDATE daily_topic_digest_revisions SET state='superseded' WHERE id=?",
            (old["id"],),
        )
        conn.execute(
            "UPDATE daily_topic_digests SET current_revision_id=? WHERE id=?",
            (revision_id, digest["id"]),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()
    return revision_id


def _grow_judgement(settings, material_id: str, topic_id: str, refs: list[int]) -> None:
    """模拟一次补判把新段落并进当前判定（合并逻辑本身在判定那批验过）。"""
    conn = connect(settings.db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE daily_material_judgements SET paragraph_refs=? "
            "WHERE material_id=? AND topic_id=? AND is_current=1",
            (json.dumps(sorted(refs)), material_id, topic_id),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()


def _mark_processed(settings, material_id: str) -> None:
    """给一份材料落一条终态处理记录——它已经"处理完了"，不该再参与等待。"""
    conn = connect(settings.db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO daily_material_dispositions "
            "(id,persona_id,material_id,topic_id,topic_round_no,judgement_id,"
            "judgement_paragraphs,attempt_no,is_current,outcome,reason,closed_at) "
            "SELECT 'disp_cov_' || material_id || '_' || round_no, persona_id, material_id,"
            " topic_id, round_no, judgement_id, '[]', 1, 1, 'synthesized', '测试：已处理', ?"
            " FROM daily_topic_round_materials WHERE material_id=?"
            " ORDER BY round_no DESC LIMIT 1",
            (_iso(timedelta(0)), material_id),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()


# ── C1 没有待处理：不建任务、不调模型 ───────────────────────
def test_no_pending_material_claims_nothing(client, settings):
    on = _on(settings)
    persona, _topic_row = _active_topic(client, settings)
    runs_before = _count(settings, "daily_topic_synthesis_runs")

    assert coverage.claim_update(on, persona_id=persona["id"]) is None

    summary = coverage.run_update_round(on, persona_id=persona["id"], request_model=_boom)
    assert summary["status"] == "ok"
    assert summary["claimed"] == 0
    assert summary["model_calls"] == 0
    assert _count(settings, "daily_topic_synthesis_runs") == runs_before
    assert _count(settings, "daily_topic_coverage_checks") == 0

    view = coverage.preview_updates(on, persona_id=persona["id"])
    assert view["model_calls"] == 0
    assert view["topics"][0]["blocked_by"].startswith("没有进行中的更新轮")


# ── C2 预览只读；开关关着连视图都不给 ───────────────────────
def test_preview_is_read_only_and_says_why_it_waits(client, settings):
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    _new_material(client, settings, persona, topic, key="c2", paragraphs=[1], body=BODY_A)

    tables = (
        "daily_topic_rounds", "daily_topic_round_materials",
        "daily_topic_synthesis_runs", "daily_topic_coverage_checks",
        "daily_topic_coverage_items", "daily_material_dispositions",
    )
    before = {name: _count(settings, name) for name in tables}
    view = coverage.preview_updates(on, persona_id=persona["id"])
    after = {name: _count(settings, name) for name in tables}
    assert before == after

    assert view["model_calls"] == 0
    one = view["topics"][0]
    assert one["round"]["kind"] == "update"
    assert one["pending"]["materials"] == 1
    assert one["trigger"] is None
    assert one["blocked_by"].startswith("还没到触发条件")

    # 关着的时候照样给视图（"如果开，会领谁"），但要把"没启用"写在明处：
    # 返回空白或 None 会让人分不清是没开还是没活。
    view_off = coverage.preview_updates(settings, persona_id=persona["id"])
    assert view_off["enabled"] is False
    assert view_off["model"]["configured"] is False
    assert view_off["model_calls"] == 0
    assert view_off["topics"][0]["trigger"] is None
    # 开关关着就不领：连任务行都不建。
    assert coverage.claim_update(settings, persona_id=persona["id"]) is None


# ── C3 数量达标即领，不等时间线 ─────────────────────────────
def test_quantity_threshold_claims_a_run(client, settings):
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    material = _new_material(
        client, settings, persona, topic, key="c3", paragraphs=[1, 2, 3], body=BODY_A,
    )

    claimed = coverage.claim_update(on, persona_id=persona["id"])
    assert claimed is not None
    assert claimed["trigger"] == "update_threshold"

    run = _run(settings, claimed["run_id"])
    assert run["kind"] == "update"
    assert run["status"] == "running"
    assert run["trigger"] == "update_threshold"
    # 新材料一进来就开了更新轮（round_no+1），领的就是那一轮。
    update_round = _rows(
        settings,
        "SELECT * FROM daily_topic_rounds WHERE topic_id=? AND kind='update' "
        "AND closed_at IS NULL",
        (topic["id"],),
    )[0]
    assert run["round_no"] == int(update_round["round_no"])
    assert run["base_revision_id"] == _current_revision(settings, topic["id"])
    assert run["material_count"] == 1
    assert len(run["input_digest"]) == 64

    snapshot = json.loads(run["input_snapshot"])
    assert [item["material_id"] for item in snapshot["materials"]] == [material]
    assert snapshot["materials"][0]["paragraphs"] == [1, 2, 3]
    assert snapshot["materials"][0]["judgement"] == "assign"
    assert len(snapshot["base"]["sha256"]) == 64

    # 领取只是"把活冻住"，材料一条都没被结束。
    assert _count(settings, "daily_material_dispositions") == 1


# ── C4 167 / 168 小时边界 ──────────────────────────────────
def test_wait_line_boundary_167_and_168_hours(client, settings):
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    material = _new_material(client, settings, persona, topic, key="c4", paragraphs=[1],
                             body=BODY_A)

    _age(settings, material, timedelta(hours=-167))
    assert coverage.claim_update(on, persona_id=persona["id"]) is None
    line = coverage.preview_updates(on, persona_id=persona["id"])["topics"][0]["wait_line"]
    assert line["wait_hours"] == 168
    assert line["satisfied"] is False
    assert 0.4 <= line["hours_left"] <= 1.6

    _age(settings, material, timedelta(hours=-168))
    claimed = coverage.claim_update(on, persona_id=persona["id"])
    assert claimed is not None
    assert claimed["trigger"] == "update_timeout"


# ── C5 已处理材料不把等待线往前拉 ───────────────────────────
def test_processed_material_does_not_pull_the_wait_line_forward(client, settings):
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    old = _new_material(client, settings, persona, topic, key="c5-old", paragraphs=[1],
                        body=BODY_A)
    _age(settings, old, timedelta(days=-9))
    _mark_processed(settings, old)

    _new_material(client, settings, persona, topic, key="c5-new", paragraphs=[1],
                  body=BODY_B)

    one = coverage.preview_updates(on, persona_id=persona["id"])["topics"][0]
    assert one["pending"]["materials"] == 1
    assert one["trigger"] is None
    assert one["wait_line"]["satisfied"] is False
    assert 160 <= one["wait_line"]["hours_left"] <= 168
    assert coverage.claim_update(on, persona_id=persona["id"]) is None


# ── C6 重复扫描不再问一遍 ──────────────────────────────────
def test_rescan_does_not_ask_the_model_again(client, settings):
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    _new_material(client, settings, persona, topic, key="c6", paragraphs=[1, 2, 3],
                  body=BODY_A)
    basis = _basis(settings, topic["id"])
    calls: list[str] = []

    def fake(profile, messages):
        calls.append(messages[-1]["content"])
        return _reply(verdict="covered", basis=basis, paragraphs=[1], reason="摘要里已有")

    claimed = coverage.claim_update(on, persona_id=persona["id"])
    first = coverage.check_coverage(on, claimed, request_model=fake)
    assert first["status"] == "coverage_ready"
    assert first["model_calls"] == 1 and first["covered"] == 1

    second = coverage.check_coverage(on, claimed, request_model=fake)
    assert second["status"] == "coverage_ready"
    assert second["model_calls"] == 0
    assert len(calls) == 1

    summary = coverage.run_update_round(on, persona_id=persona["id"], request_model=fake)
    assert summary["claimed"] == 0 and summary["model_calls"] == 0
    # 建档 1 次 + 更新 1 次，没有第三个 run。
    assert _count(settings, "daily_topic_synthesis_runs") == 2
    assert len(_items(settings)) == 1
    # 结论只是证据：材料处理结果一条没写。
    assert _count(settings, "daily_material_dispositions") == 1


# ── C7 部分覆盖 / 引不出原句 / 取值不认识 → unclear ─────────
def test_partial_and_unreliable_answers_become_unclear(client, settings):
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    a = _new_material(client, settings, persona, topic, key="c7-a", paragraphs=[1], body=BODY_A)
    b = _new_material(client, settings, persona, topic, key="c7-b", paragraphs=[1], body=BODY_B)
    c = _new_material(client, settings, persona, topic, key="c7-c", paragraphs=[1], body=BODY_C)
    basis = _basis(settings, topic["id"])

    def fake(profile, messages):
        prompt = messages[-1]["content"]
        if "甲材料" in prompt:
            return _reply(verdict="covered", basis=basis, paragraphs=[1], reason="已在摘要里")
        if "乙材料" in prompt:
            return _reply(verdict="covered", basis="摘要里根本没有这一句",
                          paragraphs=[1], reason="我觉得覆盖了")
        return _reply(verdict="partially", paragraphs=[9], reason="大概一半吧")

    claimed = coverage.claim_update(on, persona_id=persona["id"])
    out = coverage.check_coverage(on, claimed, request_model=fake)
    assert out["status"] == "coverage_ready"

    items = {row["material_id"]: row for row in _items(settings)}
    assert {key: row["verdict"] for key, row in items.items()} == {
        a: "covered", b: "unclear", c: "unclear",
    }
    assert items[a]["basis"] == basis
    # 降级不丢弃：说清为什么没被采信。
    assert "不在当前摘要正文里" in items[b]["reason"]
    assert "取值不可用" in items[c]["reason"]
    assert "不在本主题判定范围内" in items[c]["reason"]
    assert json.loads(items[c]["cited_paragraphs"]) == []

    check = _rows(settings, "SELECT * FROM daily_topic_coverage_checks")[0]
    assert check["item_count"] == 3 and check["covered_count"] == 1


# ── C8 检查期间摘要换版：整份作废、证据留着 ─────────────────
def test_revision_change_midway_aborts_and_keeps_evidence(client, settings):
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    _new_material(client, settings, persona, topic, key="c8-a", paragraphs=[1, 2], body=BODY_A)
    _new_material(client, settings, persona, topic, key="c8-b", paragraphs=[1, 2], body=BODY_B)
    basis = _basis(settings, topic["id"])
    state = {"bumped": False}

    def fake(profile, messages):
        if not state["bumped"]:
            state["bumped"] = True
            _bump_digest(settings, topic["id"])
        return _reply(verdict="covered", basis=basis, paragraphs=[1], reason="已在摘要里")

    claimed = coverage.claim_update(on, persona_id=persona["id"])
    out = coverage.check_coverage(on, claimed, request_model=fake)
    assert out["status"] == "aborted"
    assert out["reason"] == "base_changed"
    assert out["model_calls"] == 1

    run = _run(settings, claimed["run_id"])
    assert run["status"] == "aborted" and run["error"] == "base_changed"
    # 已经问出来的那条留着当证据，但没人拿它去释放材料。
    assert len(_items(settings)) == 1
    assert _count(settings, "daily_material_dispositions") == 1


# ── C9 冻结材料失效：不再往下问，整份作废 ───────────────────
def test_frozen_material_changed_aborts_before_asking(client, settings):
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    material = _new_material(client, settings, persona, topic, key="c9",
                             paragraphs=[1, 2, 3], body=FIVE_PARAGRAPHS)
    claimed = coverage.claim_update(on, persona_id=persona["id"])
    _grow_judgement(settings, material, topic["id"], [1, 2, 3, 4])

    out = coverage.check_coverage(on, claimed, request_model=_boom)
    assert out["status"] == "aborted"
    assert out["reason"] == "input_changed"
    assert "判定段落集合已变" in out["detail"]
    assert out["model_calls"] == 0
    assert _run(settings, claimed["run_id"])["status"] == "aborted"
    assert _items(settings) == []


# ── C10 检查期间来的新材料：这一趟不管，留给下一趟 ──────────
def test_material_arriving_during_check_stays_for_the_next_pass(client, settings):
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    first = _new_material(client, settings, persona, topic, key="c10-a", paragraphs=[1, 2, 3],
                          body=BODY_A)
    claimed = coverage.claim_update(on, persona_id=persona["id"])
    later = _new_material(client, settings, persona, topic, key="c10-b", paragraphs=[1],
                          body=BODY_B)

    def fake(profile, messages):
        assert "乙材料" not in messages[-1]["content"]
        return _reply(verdict="new", reason="摘要里没有甲材料")

    out = coverage.check_coverage(on, claimed, request_model=fake)
    assert out["status"] == "coverage_ready"
    run = _run(settings, claimed["run_id"])
    assert run["material_count"] == 1
    assert [item["material_id"] for item in _items(settings)] == [first]

    conn = connect(settings.db_path)
    try:
        pending = {
            row["material_id"]
            for row in digests._round_members(conn, persona["id"], topic["id"], int(run["round_no"]))
        }
    finally:
        conn.close()
    assert pending == {first, later}
    # 等综合接手期间不再领新活，避免两份任务问同一个问题。
    assert coverage.claim_update(on, persona_id=persona["id"]) is None


# ── C11 失去处理权（还没问就丢了）──────────────────────────
def test_losing_the_token_before_checking_writes_nothing(client, settings):
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    _new_material(client, settings, persona, topic, key="c11", paragraphs=[1, 2, 3],
                  body=BODY_A)
    claimed = coverage.claim_update(on, persona_id=persona["id"])
    _steal(settings, claimed["run_id"])

    out = coverage.check_coverage(on, claimed, request_model=_boom)
    assert out["status"] == "lost"
    assert out["model_calls"] == 0
    assert _items(settings) == []


# ── C12 失去处理权（写完第一条之后）────────────────────────
def test_token_lost_after_first_item_stops_writing(client, settings):
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    _new_material(client, settings, persona, topic, key="c12-a", paragraphs=[1, 2], body=BODY_A)
    _new_material(client, settings, persona, topic, key="c12-b", paragraphs=[1, 2], body=BODY_B)
    calls = {"n": 0}

    def fake(profile, messages):
        calls["n"] += 1
        if calls["n"] == 2:
            _steal(settings, claimed["run_id"])
        return _reply(verdict="new", reason="摘要里没有这份材料")

    claimed = coverage.claim_update(on, persona_id=persona["id"])
    out = coverage.check_coverage(on, claimed, request_model=fake)
    assert out["status"] == "lost"
    assert out["model_calls"] == 2
    assert len(_items(settings)) == 1
    # 任务不是自己结束的，别替别人写终态。
    assert _run(settings, claimed["run_id"])["status"] == "running"


# ── C13 一次失败后恢复：只补没写的那几份 ────────────────────
def test_resume_after_failure_only_asks_the_rest(client, settings):
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    for key, body in (("c13-a", BODY_A), ("c13-b", BODY_B), ("c13-c", BODY_C)):
        _new_material(client, settings, persona, topic, key=key, paragraphs=[1], body=body)
    calls = {"n": 0}

    def fake(profile, messages):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("网络抖了一下")
        return _reply(verdict="new", reason="摘要里没有这份材料")

    claimed = coverage.claim_update(on, persona_id=persona["id"])
    failed = coverage.check_coverage(on, claimed, request_model=fake)
    assert failed["status"] == "retry"
    assert failed["attempts"] == 1
    run = _run(settings, claimed["run_id"])
    assert run["status"] == "running" and run["coverage_attempts"] == 1
    assert len(_items(settings)) == 1
    runs_before = _count(settings, "daily_topic_synthesis_runs")

    # 租约还没到：普通扫描不抢同一份活。
    assert coverage.resume_coverage(on, now=_minutes(0)) == []
    # 到了：接手继续，不新建 run，也不重问已经写过结论的那一份。
    resumed = coverage.resume_coverage(on, now=_minutes(5), request_model=fake)
    assert len(resumed) == 1
    assert resumed[0]["status"] == "coverage_ready"
    assert resumed[0]["model_calls"] == 2
    assert _count(settings, "daily_topic_synthesis_runs") == runs_before
    assert len(_items(settings)) == 3


# ── C14 租约过期不算失败（普通回收不接 update）──────────────
def test_expired_lease_is_not_reclaimed_as_failure(client, settings):
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    _new_material(client, settings, persona, topic, key="c14", paragraphs=[1, 2, 3],
                  body=BODY_A)
    claimed = coverage.claim_update(on, persona_id=persona["id"])

    out = digests.reclaim_expired_leases(settings, now=_minutes(10))
    assert out["dropped"] == 0 and out["kept"] == 0
    run = _run(settings, claimed["run_id"])
    assert run["status"] == "running"
    assert run["coverage_attempts"] == 0
    assert run["error"] is None


# ── C15 coverage_ready 不可发布，但占着"同一主题一个活任务" ──
def test_coverage_ready_is_not_publishable_and_holds_the_slot(client, settings):
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    _new_material(client, settings, persona, topic, key="c15", paragraphs=[1, 2, 3],
                  body=BODY_A)
    basis = _basis(settings, topic["id"])

    claimed = coverage.claim_update(on, persona_id=persona["id"])
    coverage.check_coverage(
        on, claimed,
        request_model=lambda profile, messages: _reply(
            verdict="covered", basis=basis, paragraphs=[1], reason="已在摘要里"
        ),
    )

    published = digests.publish_artifact(on, run_id=claimed["run_id"])
    assert published["status"] == "not_publishable"
    assert published["state"] == "coverage_ready"

    conn = connect(settings.db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO daily_topic_synthesis_runs "
                "(id,persona_id,topic_id,round_no,attempt_no,kind,trigger,base_revision_id,"
                "input_digest,input_snapshot,material_count,model_role,model_name,"
                "prompt_version,status,token,lease_until,started_at) "
                "SELECT 'updaterun_dup',persona_id,topic_id,round_no,attempt_no+1,kind,"
                " trigger,base_revision_id,input_digest,input_snapshot,material_count,"
                " model_role,model_name,prompt_version,'coverage_ready','covtoken_dup',"
                " lease_until,started_at FROM daily_topic_synthesis_runs WHERE id=?",
                (claimed["run_id"],),
            )
    finally:
        conn.execute("ROLLBACK")
        conn.close()


# ── C16 装不下就放弃，不截断摘要 ───────────────────────────
def test_oversized_input_aborts_instead_of_truncating(client, settings):
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    before = _body(settings, topic["id"])
    long_body = "\n\n".join("长" * 800 for _ in range(3))
    _new_material(client, settings, persona, topic, key="c16", paragraphs=[1, 2, 3],
                  body=long_body)
    # 判定放得下才能归进主题，所以收窄预算要放在归入之后。
    _configure(client, "material_judge", max_input_tokens=5280)   # 预算 4000 - 2000

    claimed = coverage.claim_update(on, persona_id=persona["id"])
    out = coverage.check_coverage(on, claimed, request_model=_boom)
    assert out["status"] == "aborted"
    assert out["reason"] == "capacity_blocked"
    assert out["input_chars"] > out["capacity"]
    assert out["model_calls"] == 0
    # 摘要一个字都没被裁掉：截断后的"覆盖"是拿半份摘要骗出来的。
    assert _body(settings, topic["id"]) == before


# ── C17 交接：综合接手时拿哪几份 ───────────────────────────
def test_view_says_what_synthesis_takes_over(client, settings):
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    a = _new_material(client, settings, persona, topic, key="c17-a", paragraphs=[1, 2], body=BODY_A)
    b = _new_material(client, settings, persona, topic, key="c17-b", paragraphs=[1, 2], body=BODY_B)
    basis = _basis(settings, topic["id"])

    def fake(profile, messages):
        if "甲材料" in messages[-1]["content"]:
            return _reply(verdict="covered", basis=basis, paragraphs=[1], reason="已在摘要里")
        return _reply(verdict="new", reason="摘要里没有乙材料")

    claimed = coverage.claim_update(on, persona_id=persona["id"])
    coverage.check_coverage(on, claimed, request_model=fake)

    view = coverage.coverage_view(on, claimed["run_id"])
    assert view["run"]["status"] == "coverage_ready"
    assert view["handoff"]["to_synthesis"] == [b]
    assert view["handoff"]["to_absorb"] == [a]
    assert view["handoff"]["all_covered"] is False
    assert "综合提交那一笔" in view["handoff"]["note"]
    assert view["check"]["covered_count"] == 1 and view["check"]["item_count"] == 2
    assert view["base"]["revision_id"] == _current_revision(settings, topic["id"])


# ── C18 段号不可用：covered 一并降级 ───────────────────────
def test_unusable_paragraph_refs_downgrade_covered(client, settings):
    """段号是 `covered` 唯一可核对的定位；定位不上就不许按"可吸收"交接。

    这里只验收口函数本身——降级是结构判断，不该混进一次模型调用去看。
    """
    body = "摘要正文第一句。\n\n摘要正文第二句。"
    allowed = {1, 2, 3}

    def finalize(**payload):
        return coverage._finalize(
            {"basis": "摘要正文第一句。", **payload}, body=body, allowed=allowed,
        )

    # 基线：段号合法时 covered 站得住；不给段号也不算"不可用"（段号是可选字段）。
    assert finalize(verdict="covered", paragraphs=[1])["verdict"] == "covered"
    assert finalize(verdict="covered")["verdict"] == "covered"
    assert finalize(verdict="covered", paragraphs=[1, 2])["verdict"] == "covered"

    bad_refs = ([999], [0], [-1], [1, 99], ["2"], [True], [1.0],
                "2", 2, {"no": 1}, [None])
    for bad in bad_refs:
        result = finalize(verdict="covered", paragraphs=bad)
        assert result["verdict"] == "unclear", (bad, result)
        assert result["paragraphs"] == []
        assert result["reason"], (bad, result)

    # 只降 covered：new / unclear 本来就要送综合，段号坏了不必再动它们。
    assert finalize(verdict="new", paragraphs=[999])["verdict"] == "new"
    assert finalize(verdict="unclear", paragraphs=[999])["verdict"] == "unclear"
    # 依据句不可用也照样降级（两条独立的降级理由，任一成立就降）。
    assert coverage._finalize(
        {"verdict": "covered", "basis": "摘要里没有这句", "paragraphs": [999]},
        body=body, allowed=allowed,
    )["verdict"] == "unclear"


# ── C19 旧执行者读失败：不能中止已被接手的任务 ──────────────
def test_old_worker_read_failure_does_not_abort_new_owner(client, settings, monkeypatch):
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    _new_material(client, settings, persona, topic, key="c19", paragraphs=[1, 2, 3],
                  body=BODY_A)
    claimed = coverage.claim_update(on, persona_id=persona["id"])
    before = _run(settings, claimed["run_id"])

    def unavailable(*args, **kwargs):
        # 读正文的这段时间里租约过期、被别人接手了。
        _steal(settings, claimed["run_id"])
        return None, ""

    monkeypatch.setattr(coverage, "_load_material", unavailable)
    out = coverage.check_coverage(on, claimed)

    assert out["status"] == "lost"
    assert out["model_calls"] == 0
    run = _run(settings, claimed["run_id"])
    assert run["status"] == "running"          # 新执行者的任务还在
    assert run["token"] == "covtoken_other"    # 租约没被旧执行者续回去
    assert run["error"] is None                # 没留下"读不出来"的错
    assert run["lease_until"] == before["lease_until"]
    assert _aborted_events(settings, claimed["run_id"]) == 0
    assert _items(settings) == []


# ── C20 收尾必须带原 token ────────────────────────────────
def test_abort_run_needs_the_original_token(client, settings):
    """所有执行者侧的异常收尾都走这里：没有处理权就没有收尾权。"""
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    _new_material(client, settings, persona, topic, key="c20", paragraphs=[1, 2, 3],
                  body=BODY_A)
    claimed = coverage.claim_update(on, persona_id=persona["id"])
    run_id = claimed["run_id"]
    before = _run(settings, run_id)
    stamp = _iso(timedelta(0))
    _steal(settings, run_id)

    assert coverage._abort_run(
        settings, run_id, claimed["token"], "material_unreadable", "读不出正文", stamp,
    ) == "lost"
    run = _run(settings, run_id)
    assert run["status"] == "running"
    assert run["token"] == "covtoken_other"
    assert run["error"] is None
    assert run["lease_until"] == before["lease_until"]
    assert _aborted_events(settings, run_id) == 0

    # 拿着当前 token 才收得动，事件也才落
    assert coverage._abort_run(
        settings, run_id, "covtoken_other", "material_unreadable", "读不出正文", stamp,
    ) == "aborted"
    run = _run(settings, run_id)
    assert run["status"] == "aborted" and run["error"] == "material_unreadable"
    assert _aborted_events(settings, run_id) == 1


# ── C21 调度器清理：事务内重新核，且不碰 running ────────────
def test_scheduler_cleanup_rechecks_inside_the_transaction(client, settings):
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    _new_material(client, settings, persona, topic, key="c21", paragraphs=[1, 2, 3],
                  body=BODY_A)
    claimed = coverage.claim_update(on, persona_id=persona["id"])
    run_id = claimed["run_id"]
    coverage.check_coverage(
        on, claimed, request_model=lambda profile, messages: _reply(
            verdict="new", reason="摘要里没有这份材料"
        ),
    )
    assert _run(settings, run_id)["status"] == "coverage_ready"
    stamp = _iso(timedelta(0))

    # 基准其实没换：调用方就算喊"换版了"，事务内核不过就不动手。
    assert coverage._discard_stale_run(
        settings, run_id, "base_changed", "调用方说换了", stamp,
    ) is False
    assert _run(settings, run_id)["status"] == "coverage_ready"
    assert _aborted_events(settings, run_id) == 0

    # 真换了版才作废
    _bump_digest(settings, topic["id"])
    assert coverage._discard_stale_run(
        settings, run_id, "base_changed", "基准已换版", stamp,
    ) is True
    run = _run(settings, run_id)
    assert run["status"] == "aborted" and run["error"] == "base_changed"
    assert _aborted_events(settings, run_id) == 1

    # running 的任务不归这条路管（它归执行者或 resume_coverage）
    fresh = coverage.claim_update(on, persona_id=persona["id"])
    assert fresh is not None
    assert coverage._discard_stale_run(
        settings, fresh["run_id"], "base_changed", "不该碰", stamp,
    ) is False
    assert _run(settings, fresh["run_id"])["status"] == "running"
