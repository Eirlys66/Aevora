"""覆盖完成之后的综合与提交。

这一批验的是**"这一趟该不该问、问了之后写什么、写之前核什么"**：

* 全覆盖 → 一次大模型都不调，直接 ``NO_CHANGE``；
* 有 ``new/unclear`` → 只把那几份送进去，``covered`` 的不进上下文；
* 产物先落库再写文件再提交，存储失败留在 ``artifact_ready`` 重来，**不重调模型**；
* 提交那一笔自己核：处理权、基准版本与哈希、更新轮、全部冻结材料；
* 任何一个不成立 → 整份作废，**不建版本、不写任何材料终态**。

模型全是假响应，时间用 ``now=`` 推：没有一行真的连出去。
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from app.db import connect
from app.services import daily_memories
from app.services import daily_topic_coverage as coverage
from app.services import daily_topic_digests as digests
from app.services import daily_topic_synthesis as synthesis

from test_topic_coverage import (  # noqa: F401 — 复用同一套造数据工具
    BODY_A,
    BODY_B,
    BODY_C,
    _aborted_events,
    _basis,
    _body,
    _bump_digest,
    _grow_judgement,
    _items,
    _on,
    _reply,
    _run,
    _steal,
)
from test_topic_digests import _rows  # noqa: F401
from test_topic_updates import _active_topic, _iso, _new_material

BODY_D = "丁材料：锅要换一个不粘的。\n\n丁材料：旧的糊底了。\n\n丁材料：周末去买。"


def _boom(profile, messages):
    raise AssertionError("这一步不该调用大模型")


def _update_run_count(settings) -> int:
    """这一主题上**更新**任务的总数。建档那一趟也是 run，但不该算在这里。"""
    return int(_rows(
        settings,
        "SELECT COUNT(*) AS n FROM daily_topic_synthesis_runs WHERE kind='update'",
    )[0]["n"])


def _revisions(settings, topic_id: str) -> list[dict]:
    return _rows(
        settings,
        "SELECT * FROM daily_topic_digest_revisions WHERE topic_id=? ORDER BY revision_no",
        (topic_id,),
    )


def _sources(settings, revision_id: str) -> list[dict]:
    return _rows(
        settings,
        "SELECT * FROM daily_topic_digest_sources WHERE revision_id=? "
        "ORDER BY material_id",
        (revision_id,),
    )


def _dispositions(settings, topic_id: str, round_no: int) -> list[dict]:
    return _rows(
        settings,
        "SELECT * FROM daily_material_dispositions WHERE topic_id=? AND topic_round_no=? "
        "ORDER BY material_id",
        (topic_id, round_no),
    )


def _round(settings, topic_id: str, round_no: int) -> dict | None:
    rows = _rows(
        settings, "SELECT * FROM daily_topic_rounds WHERE topic_id=? AND round_no=?",
        (topic_id, round_no),
    )
    return rows[0] if rows else None


def _claim(settings, run_id: str) -> dict | None:
    """领一份综合任务。

    ``settings`` fixture 是**关着开关**的原始副本（更新功能默认关闭），综合入口
    认的是打开的那份，所以这里统一翻一次——否则每个用例都会在门口就被挡住，
    而那种"挡住"看起来和"对账不过"一模一样，测出来的结论是假的。
    """
    return synthesis.claim_synthesis(_on(settings), run_id=run_id)


def _cover(on, settings, persona, topic, verdicts: dict[str, str]) -> str:
    """把这一轮的 pending 跑到 coverage_ready。``verdicts`` 按材料正文标记指定结论。"""
    claimed = coverage.claim_update(on, persona_id=persona["id"])
    assert claimed is not None, "领不到更新任务"
    basis = _basis(settings, topic["id"])

    def fake(profile, messages):
        text = messages[-1]["content"]
        marker = next((name for name in verdicts if name in text), None)
        assert marker is not None, text[:200]
        verdict = verdicts[marker]
        if verdict == "covered":
            return _reply(verdict="covered", basis=basis, paragraphs=[1],
                          reason="已在摘要里")
        return _reply(verdict=verdict, reason="摘要里没有这份材料")

    out = coverage.check_coverage(on, claimed, request_model=fake)
    assert out["status"] == "coverage_ready", out
    return str(claimed["run_id"])


def _synth(settings, run_id: str, request_model) -> dict:
    claimed = _claim(settings, run_id)
    assert claimed is not None, "领不到综合任务"
    return synthesis.run_update_synthesis(settings, claimed,
                                          request_model=request_model)


def _update_reply(cited: list[dict], *, body: str = "新版正文：买菜、做饭、收拾厨房，另加一条。",
                  title: str = "周末买菜") -> str:
    return _reply(decision="UPDATE", title=title, body=body, cited=cited,
                  reason="把这批新材料写进去")


# ── S0 开关关着：连领都不领 ────────────────────────────────
def test_switch_off_claims_nothing_at_all(client, settings):
    """更新功能默认关闭。关着时综合入口连领都不领，任务状态一个字不动。

    这条单独写，是因为上面每个用例都得靠"打开开关"才走得下去——如果不点明，
    "被开关挡住"与"对账不过"看上去是同一种失败，测出来的结论是假的。
    """
    persona, topic = _active_topic(client, settings)
    _new_material(client, settings, persona, topic, key="s0", paragraphs=[1, 2, 3],
                  body=BODY_A)
    run_id = _cover(_on(settings), settings, persona, topic, {"甲材料": "covered"})
    before = _run(settings, run_id)

    assert synthesis.claim_synthesis(settings, run_id=run_id) is None
    assert _run(settings, run_id) == before
    assert synthesis.run_update_synthesis_round(settings, limit=1)["claimed"] == 0


# ── S1 全覆盖：一次大模型都不调 ────────────────────────────
def test_all_covered_commits_no_change_without_calling_the_model(client, settings):
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    _new_material(client, settings, persona, topic, key="s1-a", paragraphs=[1, 2],
                  body=BODY_A)
    _new_material(client, settings, persona, topic, key="s1-b", paragraphs=[1, 2],
                  body=BODY_B)
    run_id = _cover(on, settings, persona, topic,
                    {"甲材料": "covered", "乙材料": "covered"})
    run = _run(settings, run_id)
    before_revisions = _revisions(settings, topic["id"])
    before_body = _body(settings, topic["id"])

    out = _synth(settings, run_id, _boom)
    assert out["status"] == "saved" and out["decision"] == "NO_CHANGE"
    assert out["model_calls"] == 0

    published = synthesis.publish_update(settings, run_id)
    assert published["status"] == "published"
    assert published["decision"] == "NO_CHANGE"
    assert published["revision_id"] is None
    assert published["absorbed"] == 2

    # 不建版本、正文没动
    assert _revisions(settings, topic["id"]) == before_revisions
    assert _body(settings, topic["id"]) == before_body
    # 但材料确实处理完了：两条 absorbed，指向仍然有效的那一版
    rows = _dispositions(settings, topic["id"], int(run["round_no"]))
    assert [row["outcome"] for row in rows] == ["absorbed", "absorbed"]
    assert {row["digest_revision_id"] for row in rows} == {run["base_revision_id"]}
    # 本轮没有 pending，关轮
    assert _run(settings, run_id)["status"] == "published"
    rnd = _round(settings, topic["id"], int(run["round_no"]))
    assert rnd["close_reason"] == "no_change" and rnd["closed_at"]


# ── S2 混合材料：只送 new / unclear，covered 不进上下文 ──────
def test_mixed_batch_sends_only_what_is_needed(client, settings):
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    covered = _new_material(client, settings, persona, topic, key="s2-a",
                            paragraphs=[1, 2], body=BODY_A)
    fresh = _new_material(client, settings, persona, topic, key="s2-b",
                          paragraphs=[1, 2], body=BODY_B)
    fuzzy = _new_material(client, settings, persona, topic, key="s2-c",
                          paragraphs=[1, 2], body=BODY_C)
    run_id = _cover(on, settings, persona, topic,
                    {"甲材料": "covered", "乙材料": "new", "丙材料": "unclear"})

    seen: list[str] = []

    def fake(profile, messages):
        prompt = messages[-1]["content"]
        seen.append(prompt)
        assert "甲材料" not in prompt       # 已覆盖的不再送
        assert "乙材料" in prompt and "丙材料" in prompt
        return _update_reply([{"material_id": fresh, "paragraphs": [1, 2]}])

    out = _synth(settings, run_id, fake)
    assert out["status"] == "saved"
    assert out["model_calls"] == 1
    assert len(seen) == 1                   # 一批一次，不是一份一次

    published = synthesis.publish_update(settings, run_id)
    assert published["status"] == "published"
    assert published["absorbed"] == 1 and published["sent"] == 2
    assert published["cited"] == 1

    rows = {row["material_id"]: row for row in _dispositions(
        settings, topic["id"], int(_run(settings, run_id)["round_no"]))}
    assert rows[covered]["outcome"] == "absorbed"
    assert rows[fresh]["outcome"] == "synthesized"
    assert rows[fuzzy]["outcome"] == "considered"   # 送了没引用：看过但没用上


# ── S3 UPDATE：新版本、旧版保留、来源分直接与沿革 ───────────
def test_update_writes_a_new_revision_and_keeps_the_old_one(client, settings):
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    fresh = _new_material(client, settings, persona, topic, key="s3-a",
                          paragraphs=[1, 2], body=BODY_A)
    fuzzy = _new_material(client, settings, persona, topic, key="s3-b",
                          paragraphs=[1, 2], body=BODY_B)
    run_id = _cover(on, settings, persona, topic,
                    {"甲材料": "new", "乙材料": "unclear"})
    run = _run(settings, run_id)
    base_revision = str(run["base_revision_id"])
    old_rows = _revisions(settings, topic["id"])
    old_body = _body(settings, topic["id"])
    old_sources = _sources(settings, base_revision)
    assert old_sources, "基线版本应当有来源，否则测不到沿革"

    out = _synth(settings, run_id, lambda p, m: _update_reply(
        [{"material_id": fresh, "paragraphs": [1, 2]}]))
    assert out["status"] == "saved"
    published = synthesis.publish_update(settings, run_id)
    assert published["status"] == "published"
    assert published["decision"] == "UPDATE"

    rows = _revisions(settings, topic["id"])
    assert len(rows) == len(old_rows) + 1
    new_row = rows[-1]
    assert int(new_row["revision_no"]) == int(old_rows[-1]["revision_no"]) + 1
    assert new_row["state"] == "current"
    assert new_row["prompt_version"] == synthesis.PROMPT_VERSION
    # 旧版：降级但**正文还在磁盘上**，不是删掉了
    old_after = _rows(settings, "SELECT * FROM daily_topic_digest_revisions WHERE id=?",
                      (base_revision,))[0]
    assert old_after["state"] == "superseded"
    assert digests._read_digest_file(
        settings, old_after["relative_path"], old_after["sha256"]) == old_body

    digest = _rows(settings, "SELECT * FROM daily_topic_digests WHERE topic_id=?",
                   (topic["id"],))[0]
    assert digest["current_revision_id"] == new_row["id"]

    # 来源：本次直接引用 1 份（carried 为 NULL），旧版的那份转成沿革
    sources = _sources(settings, new_row["id"])
    direct = [row for row in sources if row["carried_from_revision_id"] is None]
    carried = [row for row in sources if row["carried_from_revision_id"] is not None]
    assert [row["material_id"] for row in direct] == [fresh]
    assert json.loads(direct[0]["cited_paragraphs"]) == [1, 2]
    assert {row["material_id"] for row in carried} == {
        row["material_id"] for row in old_sources}
    assert {row["carried_from_revision_id"] for row in carried} == {base_revision}
    # 沿革行不冒充本版证据：它不带 disposition，也不指向本次处理记录
    assert all(row["disposition_id"] is None for row in carried)

    rnd = _round(settings, topic["id"], int(run["round_no"]))
    assert rnd["close_reason"] == "updated"
    assert rows[-1]["id"] == published["revision_id"]


# ── S4 NO_CHANGE（有新材料但模型认为不用改）────────────────
def test_no_change_from_the_model_still_finishes_the_materials(client, settings):
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    covered = _new_material(client, settings, persona, topic, key="s4-a",
                            paragraphs=[1, 2], body=BODY_A)
    fresh = _new_material(client, settings, persona, topic, key="s4-b",
                          paragraphs=[1, 2], body=BODY_B)
    run_id = _cover(on, settings, persona, topic,
                    {"甲材料": "covered", "乙材料": "new"})
    run = _run(settings, run_id)
    before_revisions = _revisions(settings, topic["id"])
    before_body = _body(settings, topic["id"])

    out = _synth(settings, run_id, lambda p, m: _reply(
        decision="NO_CHANGE", reason="乙材料说的是已经写过的同一件事"))
    assert out["status"] == "saved" and out["decision"] == "NO_CHANGE"
    assert out["model_calls"] == 1

    published = synthesis.publish_update(settings, run_id)
    assert published["status"] == "published" and published["revision_id"] is None
    assert _revisions(settings, topic["id"]) == before_revisions
    assert _body(settings, topic["id"]) == before_body

    rows = {row["material_id"]: row for row in _dispositions(
        settings, topic["id"], int(run["round_no"]))}
    assert rows[covered]["outcome"] == "absorbed"
    assert rows[fresh]["outcome"] == "no_change"     # 看过、不用改，也是终态
    assert _round(settings, topic["id"], int(run["round_no"]))["close_reason"] == "no_change"


# ── S5 基准换版：整份作废，零版本零处理 ────────────────────
def test_base_revision_change_before_synthesis_costs_nothing(client, settings):
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    _new_material(client, settings, persona, topic, key="s5", paragraphs=[1, 2, 3],
                  body=BODY_A)
    run_id = _cover(on, settings, persona, topic, {"甲材料": "new"})
    run = _run(settings, run_id)
    _bump_digest(settings, topic["id"])

    out = _synth(settings, run_id, _boom)
    assert out["status"] == "aborted" and out["reason"] == "base_changed"
    assert out["model_calls"] == 0          # 换版了就别花钱
    assert _run(settings, run_id)["status"] == "aborted"
    assert _dispositions(settings, topic["id"], int(run["round_no"])) == []


def test_base_revision_change_before_commit_voids_the_whole_proposal(client, settings):
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    fresh = _new_material(client, settings, persona, topic, key="s5b",
                          paragraphs=[1, 2], body=BODY_A)
    _new_material(client, settings, persona, topic, key="s5c", paragraphs=[1, 2],
                  body=BODY_B)
    run_id = _cover(on, settings, persona, topic,
                    {"甲材料": "new", "乙材料": "covered"})
    run = _run(settings, run_id)

    out = _synth(settings, run_id, lambda p, m: _update_reply(
        [{"material_id": fresh, "paragraphs": [1, 2]}]))
    assert out["status"] == "saved"         # 产物已经落库

    _bump_digest(settings, topic["id"])     # 提交前换版
    after_bump = _revisions(settings, topic["id"])   # 换版是这一场测试自己摆的
    published = synthesis.publish_update(settings, run_id)
    assert published["status"] == "aborted"
    assert published["reason"] == "base_changed"
    assert _revisions(settings, topic["id"]) == after_bump   # 提案没再添一版
    # 连"已经判成 covered"的那一份也不许写 absorbed
    assert _dispositions(settings, topic["id"], int(run["round_no"])) == []
    assert _run(settings, run_id)["status"] == "aborted"


# ── S6 冻结材料失效：整份作废，不剔除那一份照发 ─────────────
def test_frozen_material_change_voids_every_disposition(client, settings):
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    fresh = _new_material(client, settings, persona, topic, key="s6-a",
                          paragraphs=[1, 2, 3], body=BODY_A)
    covered = _new_material(client, settings, persona, topic, key="s6-b",
                            paragraphs=[1, 2], body=BODY_B)
    run_id = _cover(on, settings, persona, topic,
                    {"甲材料": "new", "乙材料": "covered"})
    run = _run(settings, run_id)
    before_revisions = _revisions(settings, topic["id"])

    out = _synth(settings, run_id, lambda p, m: _update_reply(
        [{"material_id": fresh, "paragraphs": [1, 2]}]))
    assert out["status"] == "saved"

    _grow_judgement(settings, covered, topic["id"], [1, 2, 3])   # 判定变了
    published = synthesis.publish_update(settings, run_id)
    assert published["status"] == "aborted"
    assert published["reason"].startswith("input_changed")
    assert _revisions(settings, topic["id"]) == before_revisions
    assert _dispositions(settings, topic["id"], int(run["round_no"])) == []


# ── S7 综合期间来了新材料：不影响本次，轮不关 ───────────────
def test_new_material_during_synthesis_waits_for_the_next_window(client, settings):
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    _new_material(client, settings, persona, topic, key="s7-a", paragraphs=[1, 2],
                  body=BODY_A)
    _new_material(client, settings, persona, topic, key="s7-b", paragraphs=[1, 2],
                  body=BODY_B)
    run_id = _cover(on, settings, persona, topic,
                    {"甲材料": "covered", "乙材料": "covered"})
    run = _run(settings, run_id)
    # 全覆盖 → 产物已经暂存好了（一次模型都没调），只差提交
    assert _synth(settings, run_id, _boom)["decision"] == "NO_CHANGE"
    # 覆盖跑完、综合还没提交的时候又进来一份
    later = _new_material(client, settings, persona, topic, key="s7-c",
                          paragraphs=[1, 2], body=BODY_C)

    published = synthesis.publish_update(settings, run_id)
    assert published["status"] == "published"
    assert published["decision"] == "NO_CHANGE"
    assert published["absorbed"] == 2        # 只有冻结的那两份
    assert published["round_closed"] is False

    rnd = _round(settings, topic["id"], int(run["round_no"]))
    assert rnd["closed_at"] is None          # 轮还开着，新料继续按自己的时间计时
    rows = {row["material_id"] for row in _dispositions(
        settings, topic["id"], int(run["round_no"]))}
    assert later not in rows


# ── S8 失去处理权：一个字都不许改 ──────────────────────────
def test_losing_the_synthesis_token_changes_nothing(client, settings):
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    _new_material(client, settings, persona, topic, key="s8", paragraphs=[1, 2, 3],
                  body=BODY_A)
    run_id = _cover(on, settings, persona, topic, {"甲材料": "new"})
    claimed = _claim(settings, run_id)
    assert claimed is not None
    token = str(claimed["token"])
    _steal(settings, run_id)                 # 被接手的另一种：token 换人

    out = synthesis.run_update_synthesis(settings, claimed, request_model=_boom)
    assert out["status"] == "lost"
    assert out["model_calls"] == 0
    run = _run(settings, run_id)
    assert run["status"] == "synthesizing" and run["token"] == "covtoken_other"
    assert run["error"] is None
    assert _dispositions(settings, topic["id"], int(run["round_no"])) == []

    # 拿旧 token 也发不出去
    assert synthesis.publish_update(settings, run_id, token=token)["status"] == "lost"


def test_publish_with_a_stale_token_does_not_touch_the_run(client, settings):
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    fresh = _new_material(client, settings, persona, topic, key="s8b",
                          paragraphs=[1, 2, 3], body=BODY_A)
    run_id = _cover(on, settings, persona, topic, {"甲材料": "new"})
    claimed = _claim(settings, run_id)
    token = str(claimed["token"])
    assert synthesis.run_update_synthesis(
        settings, claimed,
        request_model=lambda p, m: _update_reply(
            [{"material_id": fresh, "paragraphs": [1, 2]}]),
    )["status"] == "saved"
    before = _run(settings, run_id)
    _steal(settings, run_id)

    out = synthesis.publish_update(settings, run_id, token=token)
    assert out["status"] == "lost"
    run = _run(settings, run_id)
    assert run["status"] == before["status"] == "artifact_ready"
    assert run["token"] == "covtoken_other"
    assert _dispositions(settings, topic["id"], int(before["round_no"])) == []


# ── S9 暂存后恢复：只重写文件，不重调模型 ──────────────────
def test_storage_failure_resumes_without_calling_the_model_again(client, settings, monkeypatch):
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    fresh = _new_material(client, settings, persona, topic, key="s9",
                          paragraphs=[1, 2, 3], body=BODY_A)
    run_id = _cover(on, settings, persona, topic, {"甲材料": "new"})
    out = _synth(settings, run_id, lambda p, m: _update_reply(
        [{"material_id": fresh, "paragraphs": [1, 2]}]))
    assert out["status"] == "saved"

    def broken(*args, **kwargs):
        raise OSError("磁盘满了")

    monkeypatch.setattr(digests, "_write_digest_file", broken)
    failed = synthesis.publish_update(settings, run_id)
    assert failed["status"] == "storage_failed"
    run = _run(settings, run_id)
    assert run["status"] == "artifact_ready"     # 产物还在库里，等下一次
    assert run["artifact_body"]
    assert _dispositions(settings, topic["id"], int(run["round_no"])) == []

    monkeypatch.undo()
    # 恢复那一趟：走的是发布通道，**不调模型**（调用次数必须还是 0）
    summary = synthesis.run_update_synthesis_round(on, limit=1)
    assert summary["model_calls"] == 0
    assert summary["published"] == 1
    assert _run(settings, run_id)["status"] == "published"


# ── S10 重复提交：不重复版本、不重复处理记录 ───────────────
def test_publishing_twice_does_not_duplicate_anything(client, settings):
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    fresh = _new_material(client, settings, persona, topic, key="s10",
                          paragraphs=[1, 2, 3], body=BODY_A)
    run_id = _cover(on, settings, persona, topic, {"甲材料": "new"})
    _synth(settings, run_id, lambda p, m: _update_reply(
        [{"material_id": fresh, "paragraphs": [1, 2]}]))
    first = synthesis.publish_update(settings, run_id)
    assert first["status"] == "published"
    revisions = _revisions(settings, topic["id"])
    dispositions = _dispositions(settings, topic["id"], 2)
    sources = _sources(settings, str(first["revision_id"]))

    second = synthesis.publish_update(settings, run_id)
    assert second["status"] == "already_published"
    assert _revisions(settings, topic["id"]) == revisions
    assert _dispositions(settings, topic["id"], 2) == dispositions
    assert _sources(settings, str(first["revision_id"])) == sources


# ── S11 接手对账：缺项 / 错配 / 多余 一律不许继续 ───────────
def _break_item(settings, run_id: str, sql: str, params: tuple = ()) -> None:
    conn = connect(settings.db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(sql, params)
        conn.execute("COMMIT")
    finally:
        conn.close()


def test_missing_coverage_item_blocks_synthesis(client, settings):
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    _new_material(client, settings, persona, topic, key="s11-a", paragraphs=[1, 2],
                  body=BODY_A)
    _new_material(client, settings, persona, topic, key="s11-b", paragraphs=[1, 2],
                  body=BODY_B)
    run_id = _cover(on, settings, persona, topic,
                    {"甲材料": "covered", "乙材料": "covered"})
    conn = connect(settings.db_path)
    try:
        item = conn.execute(
            "SELECT * FROM daily_topic_coverage_items ORDER BY material_id LIMIT 1"
        ).fetchone()
    finally:
        conn.close()
    _break_item(settings, run_id,
                "DELETE FROM daily_topic_coverage_items WHERE id=?", (item["id"],))

    assert _claim(settings, run_id) is None
    run = _run(settings, run_id)
    assert run["status"] == "aborted"
    assert run["error"] == "coverage_mismatch"
    assert _dispositions(settings, topic["id"], int(run["round_no"])) == []


def test_mismatched_coverage_item_blocks_synthesis(client, settings):
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    _new_material(client, settings, persona, topic, key="s11-c", paragraphs=[1, 2, 3],
                  body=BODY_A)
    run_id = _cover(on, settings, persona, topic, {"甲材料": "covered"})
    # 结论记到了别的版本上：条数没变，但已经不是同一件事
    _break_item(settings, run_id,
                "UPDATE daily_topic_coverage_items SET revision_id='rev_wrong'")

    assert _claim(settings, run_id) is None
    run = _run(settings, run_id)
    assert run["status"] == "aborted" and run["error"] == "coverage_mismatch"


def test_duplicate_coverage_item_is_rejected_by_the_schema(client, settings):
    """结论表用 (check_id, material_id) 挡住重复：一条材料只能有一个结论。"""
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    _new_material(client, settings, persona, topic, key="s11-d", paragraphs=[1, 2, 3],
                  body=BODY_A)
    run_id = _cover(on, settings, persona, topic, {"甲材料": "covered"})
    conn = connect(settings.db_path)
    try:
        item = dict(conn.execute(
            "SELECT * FROM daily_topic_coverage_items LIMIT 1"
        ).fetchone())
        conn.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO daily_topic_coverage_items "
                "(id,check_id,material_id,revision_id,judgement_id,verdict,basis,"
                "cited_paragraphs,reason,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                ("covitem_dup", item["check_id"], item["material_id"],
                 item["revision_id"], item["judgement_id"], "new", "", "[]", "",
                 _iso(timedelta(0))),
            )
    finally:
        conn.execute("ROLLBACK")
        conn.close()


# ── S12 预算：超限暂停，不截断 ─────────────────────────────
def test_budget_overflow_pauses_instead_of_truncating(client, settings):
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    long_body = "\n\n".join("长" * 800 for _ in range(3))
    _new_material(client, settings, persona, topic, key="s12", paragraphs=[1, 2, 3],
                  body=long_body)
    run_id = _cover(on, settings, persona, topic, {"长": "new"})
    run = _run(settings, run_id)
    before_body = _body(settings, topic["id"])

    # 判定/覆盖都跑完了，这时再收窄综合的输入预算：
    # 容量 = 9001 - (正文上限 8000 + 输出预留 1000) = 1 字，任何请求都装不下。
    from test_topic_digests import _configure  # noqa: PLC0415 — 复用同一套配置工具
    _configure(client, "topic_digest", max_input_tokens=11882)

    out = _synth(settings, run_id, _boom)
    assert out["status"] == "aborted" and out["reason"] == "capacity_blocked"
    assert out["model_calls"] == 0
    assert out["input_chars"] > out["capacity"]
    assert _body(settings, topic["id"]) == before_body      # 一个字都没被裁
    # 主题被标受阻：不会再自动上手，人要 `resume_blocked` 才继续
    fresh_topic = _rows(settings, "SELECT * FROM daily_topics WHERE id=?",
                        (topic["id"],))[0]
    assert fresh_topic["synthesis_blocked_at"]
    assert coverage.claim_update(on, persona_id=persona["id"]) is None
    assert _dispositions(settings, topic["id"], int(run["round_no"])) == []


# ── S13 失败计数：综合与覆盖分开，且不无限重试 ─────────────
def test_synthesis_failure_counts_separately_and_stops_at_the_cap(client, settings):
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    _new_material(client, settings, persona, topic, key="s13", paragraphs=[1, 2, 3],
                  body=BODY_A)
    run_id = _cover(on, settings, persona, topic, {"甲材料": "new"})
    assert _run(settings, run_id)["coverage_attempts"] == 0

    def broken(profile, messages):
        raise RuntimeError("网络断了")

    for attempt in (1, 2):
        claimed = _claim(settings, run_id)
        assert claimed is not None, attempt
        out = synthesis.run_update_synthesis(settings, claimed, request_model=broken)
        assert out["status"] == "retry"
        run = _run(settings, run_id)
        assert run["status"] == "coverage_ready"     # 退回等下一趟，不新建任务
        assert run["synthesis_attempts"] == attempt
        assert run["coverage_attempts"] == 0         # 覆盖的额度一点没动
        # 退避窗口里不再领
        assert _claim(settings, run_id) is None
        conn = connect(settings.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE daily_topic_synthesis_runs SET lease_until=? WHERE id=?",
                (_iso(timedelta(seconds=-1)), run_id),
            )
            conn.execute("COMMIT")
        finally:
            conn.close()

    claimed = _claim(settings, run_id)
    out = synthesis.run_update_synthesis(settings, claimed, request_model=broken)
    assert out["status"] == "failed" and out["attempts"] == 3
    run = _run(settings, run_id)
    assert run["status"] == "failed"
    # 到上限就不再反复领新任务，也不再悄悄重跑一遍覆盖
    assert _claim(settings, run_id) is None
    assert coverage.claim_update(on, persona_id=persona["id"]) is None
    blocked = _rows(settings, "SELECT * FROM daily_topics WHERE id=?",
                    (topic["id"],))[0]
    assert blocked["synthesis_blocked_at"]
    assert _update_run_count(settings) == 1   # 从头到尾只有这一趟，没有偷偷再建


# ── S14 视图：沿革与直接引用分开显示 ───────────────────────
def test_view_separates_direct_sources_from_carried_ones(client, settings):
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    fresh = _new_material(client, settings, persona, topic, key="s14",
                          paragraphs=[1, 2, 3], body=BODY_A)
    run_id = _cover(on, settings, persona, topic, {"甲材料": "new"})
    _synth(settings, run_id, lambda p, m: _update_reply(
        [{"material_id": fresh, "paragraphs": [1, 2]}]))
    published = synthesis.publish_update(settings, run_id)

    view = synthesis.synthesis_view(settings, run_id)
    assert view["run"]["status"] == "published"
    assert view["run"]["decision"] == "UPDATE"
    assert view["new_revision_id"] == published["revision_id"]
    assert view["base_still_current"] is False      # 已经换到新版了
    assert [row["id"] for row in view["revisions"]][-1] == published["revision_id"]
    direct = [row for row in view["sources"] if row["direct"]]
    carried = [row for row in view["sources"] if not row["direct"]]
    assert len(direct) == 1 and direct[0]["material_id"] == fresh
    assert carried and all(row["carried_from_revision_id"] for row in carried)
    assert view["handoff"]["problems"] == []


# ── S15 走错门：建档通道不接手更新任务 ─────────────────────
def test_create_channel_refuses_an_update_run_without_touching_it(client, settings):
    """两条通道各核各的基准：建档核候选期限，更新核基准版本与更新轮。

    走错门不会"顺便发出去"：它会拿候选那套判据看一份更新任务，然后判成
    ``already_published`` 或者干脆作废——一条本来好的任务就这么没了。所以
    在门口就得挡住，并且**一个字都不改**。
    """
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    _new_material(client, settings, persona, topic, key="s15", paragraphs=[1, 2, 3],
                  body=BODY_A)
    run_id = _cover(on, settings, persona, topic, {"甲材料": "covered"})
    assert _synth(settings, run_id, _boom)["decision"] == "NO_CHANGE"
    before = _run(settings, run_id)

    out = digests.publish_artifact(settings, run_id, token=str(before["token"]))
    assert out["status"] == "not_publishable"
    assert out["reason"] == "update_run" and out["state"] == "artifact_ready"
    assert _run(settings, run_id) == before          # 状态、token、时间都没动
    assert _dispositions(settings, topic["id"], int(before["round_no"])) == []

    # 真正的发布通道照常能把它提交出去
    assert synthesis.publish_update(settings, run_id)["status"] == "published"


# ── S16 指定单份：给了 run_id 就只动这一份 ─────────────────
def test_round_scoped_to_one_run_leaves_the_others_alone(client, settings):
    """命令行能指定"只跑这份样本"。指定了却不生效，比不给这个参数更糟：
    人以为只动了一份，其实动了别的。"""
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    _new_material(client, settings, persona, topic, key="s16", paragraphs=[1, 2, 3],
                  body=BODY_A)
    run_id = _cover(on, settings, persona, topic, {"甲材料": "covered"})
    before = _run(settings, run_id)

    other = synthesis.run_update_synthesis_round(
        on, run_id="updaterun_not_this_one", limit=1, request_model=_boom,
    )
    assert other["claimed"] == 0 and other["resumed"] == 0
    assert _run(settings, run_id) == before

    mine = synthesis.run_update_synthesis_round(
        on, run_id=run_id, limit=1, request_model=_boom,
    )
    assert mine["claimed"] == 1 and mine["published"] == 1
    assert mine["model_calls"] == 0
    assert mine["sent"] == 0


# ── S17 tick 汇总：数字要能对上现场，不重复计 ───────────────
def test_round_summary_counts_each_sent_material_once(client, settings):
    """综合与提交两步手里是同一份 handoff，都报"送了几份"。汇总只能算一次：
    两倍的数字会让人以为多送了一批材料给模型。"""
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    _new_material(client, settings, persona, topic, key="s17-a", paragraphs=[1, 2],
                  body=BODY_A)
    _new_material(client, settings, persona, topic, key="s17-b", paragraphs=[1, 2],
                  body=BODY_B)
    run_id = _cover(on, settings, persona, topic,
                    {"甲材料": "covered", "乙材料": "new"})
    summary = synthesis.run_update_synthesis_round(
        on, run_id=run_id, limit=1,
        request_model=lambda p, m: _reply(decision="NO_CHANGE", reason="这批不用改"),
    )
    assert summary["model_calls"] == 1
    assert summary["sent"] == 1            # 只有乙材料进去了，且只算一次
    assert summary["absorbed"] == 1
    assert summary["published"] == 1


# ── S18 综合前复核：材料在覆盖之后被撤销归属，零调用作废 ─────
def _revoke_judgement(settings, material_id: str) -> None:
    """材料"当前归属"被撤销：判定不再 current（另一份判定顶上了，或人撤销了）。"""
    conn = connect(settings.db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE daily_material_judgements SET is_current=0 WHERE material_id=?",
            (material_id,),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()


def test_material_revoked_after_coverage_stops_before_the_model(client, settings):
    """覆盖结论只证明"问的那一刻成立"。

    材料在覆盖跑完、租约释放之后被撤销归属，这一趟的结论就没有落点了：
    再把它写进版本，等于给一条已经作废的材料编来源。**一次模型都不许调。**
    """
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    material = _new_material(client, settings, persona, topic, key="s18",
                             paragraphs=[1, 2, 3], body=BODY_A)
    run_id = _cover(on, settings, persona, topic, {"甲材料": "new"})
    before_digest = _body(settings, topic["id"])

    _revoke_judgement(settings, material)

    calls: list[int] = []
    claimed = _claim(settings, run_id)
    out = synthesis.run_update_synthesis(
        settings, claimed,
        request_model=lambda p, m: calls.append(1) or _update_reply(
            [{"material_id": material, "paragraphs": [1, 2]}]),
    )
    assert calls == []                         # 模型零调用
    assert out["status"] == "aborted", out
    assert out["reason"] == "input_changed", out
    assert material in str(out["detail"])

    run = _run(settings, run_id)
    assert run["status"] == "aborted"
    assert run["artifact_decision"] is None    # 什么都没暂存
    assert run["artifact_body"] is None
    assert _body(settings, topic["id"]) == before_digest
    assert _dispositions(settings, topic["id"], int(run["round_no"])) == []


def test_covered_material_revoked_also_stops_the_whole_run(client, settings):
    """``covered`` 那组不进上下文，但会作为"已覆盖"写进处理记录。

    撤销了还照写 `absorbed`，就是给一条不存在的材料留了张收据。所以两组同等对待。
    """
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    first = _new_material(client, settings, persona, topic, key="s19-a",
                          paragraphs=[1, 2], body=BODY_A)
    _new_material(client, settings, persona, topic, key="s19-b",
                  paragraphs=[1, 2], body=BODY_B)
    run_id = _cover(on, settings, persona, topic,
                    {"甲材料": "covered", "乙材料": "covered"})
    _revoke_judgement(settings, first)

    # 全覆盖本来是一次模型都不调的 NO_CHANGE；现在连这一步都不该发生
    out = _synth(settings, run_id, _boom)
    assert out["status"] == "aborted", out
    assert out["reason"] == "input_changed", out
    assert out["model_calls"] == 0

    run = _run(settings, run_id)
    assert run["status"] == "aborted"
    assert run["artifact_decision"] is None
    assert _dispositions(settings, topic["id"], int(run["round_no"])) == []


def test_round_advanced_after_coverage_stops_before_the_model(client, settings):
    """更新轮已经推进到下一轮：这一趟的结论属于上一轮，写下去就串轮了。"""
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    _new_material(client, settings, persona, topic, key="s19c", paragraphs=[1, 2, 3],
                  body=BODY_A)
    run_id = _cover(on, settings, persona, topic, {"甲材料": "new"})
    run = _run(settings, run_id)
    claimed = _claim(settings, run_id)      # 先领到手里，再让轮次推进

    conn = connect(settings.db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE daily_topics SET current_round_no=? WHERE id=?",
                     (int(run["round_no"]) + 1, topic["id"]))
        conn.execute("COMMIT")
    finally:
        conn.close()

    out = synthesis.run_update_synthesis(settings, claimed, request_model=_boom)
    assert out["status"] == "aborted" and out["reason"] == "round_changed", out
    assert out["model_calls"] == 0
    assert _run(settings, run_id)["artifact_decision"] is None
    assert _dispositions(settings, topic["id"], int(run["round_no"])) == []


# ── S20 容量分支：失去处理权的人不许借"受阻"影响接手者 ──────
def test_capacity_misconfigured_blocks_the_topic_when_the_worker_still_owns_it(
    client, settings, monkeypatch,
):
    """正对照：还握着任务时，容量配错要真的让主题停下来，等人来调配置。"""
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    _new_material(client, settings, persona, topic, key="s20a", paragraphs=[1, 2, 3],
                  body=BODY_A)
    run_id = _cover(on, settings, persona, topic, {"甲材料": "new"})
    monkeypatch.setattr(synthesis, "_capacity", lambda *a: 0)

    out = _synth(settings, run_id, _boom)
    assert out["status"] == "aborted" and out["reason"] == "capacity_misconfigured"
    assert _run(settings, run_id)["status"] == "aborted"
    fresh = _rows(settings, "SELECT * FROM daily_topics WHERE id=?", (topic["id"],))[0]
    assert fresh["synthesis_blocked_at"]
    assert "容量" in fresh["synthesis_blocked_reason"]


@pytest.mark.parametrize(
    ("capacity", "reason"),
    [(0, "capacity_misconfigured"), (5, "capacity_blocked")],
)
def test_lost_worker_cannot_block_the_topic_on_capacity(
    client, settings, monkeypatch, capacity, reason,
):
    """两条容量分支都要过这一关：收任务与标主题必须同一笔。

    若先作废、再无条件标受阻，就会出现"活归了别人、主题却被自己按住了"：
    接手的那位还在正常跑，下一个 tick 谁都领不到。失去处理权 → ``lost``，
    任务、主题、租约、事件一个字节都不动。
    """
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    _new_material(client, settings, persona, topic, key="s20b",
                  paragraphs=[1, 2, 3], body=BODY_A)
    run_id = _cover(on, settings, persona, topic, {"甲材料": "new"})
    claimed = _claim(settings, run_id)      # 领取会刷新租约，所以基线取在它之后
    before_run = _run(settings, run_id)
    before_topic = _rows(settings, "SELECT * FROM daily_topics WHERE id=?",
                         (topic["id"],))[0]

    def capacity_after_stealing(*_args):
        _steal(settings, run_id)
        return capacity

    monkeypatch.setattr(synthesis, "_capacity", capacity_after_stealing)

    out = synthesis.run_update_synthesis(settings, claimed, request_model=_boom)
    assert out["status"] == "lost", out
    assert out["model_calls"] == 0
    # 两条分支各自的原因码都不该被当成这趟的结论报出来：结论只有一个——丢了处理权
    assert out["reason"] != reason, out

    # 任务：仍是别人手里那一份，没有被自己写成 aborted/failed
    after_run = _run(settings, run_id)
    assert after_run["status"] == "synthesizing"
    assert after_run["token"] == "covtoken_other"
    assert after_run["error"] is None
    assert after_run["finished_at"] is None
    assert after_run["lease_until"] == before_run["lease_until"]
    # 主题：没有被自己标成受阻——否则接手的人白跑
    after_topic = _rows(settings, "SELECT * FROM daily_topics WHERE id=?",
                        (topic["id"],))[0]
    assert after_topic["synthesis_blocked_at"] is None
    assert after_topic["synthesis_blocked_reason"] is None
    assert after_topic["updated_at"] == before_topic["updated_at"]
    # 事件：不许留下"这份任务被作废了"的凭据
    assert _aborted_events(settings, run_id) == 0
    assert _aborted_events(settings) == 0
    # 交易记录一条都没有
    assert _dispositions(settings, topic["id"], int(before_run["round_no"])) == []
    # 老 token 也交不出去
    assert synthesis.publish_update(
        settings, run_id, token=str(claimed["token"]))["status"] == "lost"


# ── S21 其余异常分支同样不许误报 aborted ────────────────────
def test_other_abort_branches_report_lost_when_the_token_is_gone(client, settings):
    """接手对账不过也算"异常收尾"：已经丢了处理权就必须报 ``lost``。

    报成 ``aborted`` 会让调用方以为任务被作废了，而它其实在别人手里好好跑着。
    """
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    _new_material(client, settings, persona, topic, key="s21", paragraphs=[1, 2, 3],
                  body=BODY_A)
    run_id = _cover(on, settings, persona, topic, {"甲材料": "new"})
    claimed = _claim(settings, run_id)

    conn = connect(settings.db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "DELETE FROM daily_topic_coverage_items WHERE check_id=("
            "  SELECT id FROM daily_topic_coverage_checks WHERE run_id=?)"
            " AND material_id=("
            "  SELECT material_id FROM daily_topic_coverage_items WHERE check_id=("
            "    SELECT id FROM daily_topic_coverage_checks WHERE run_id=?)"
            "  ORDER BY material_id LIMIT 1)",
            (run_id, run_id),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()
    _steal(settings, run_id)

    out = synthesis.run_update_synthesis(settings, claimed, request_model=_boom)
    assert out["status"] == "lost", out
    assert _aborted_events(settings, run_id) == 0
    assert _run(settings, run_id)["status"] == "synthesizing"


# ── S22 发布中途被接手：连自己的临时文件都不许删 ────────────
def test_publish_abort_after_takeover_keeps_the_file_and_reports_lost(
    client, settings, monkeypatch,
):
    """发布那一步要记原因时，处理权可能已经换人。

    这时报 ``aborted`` 就成了"被接手的人替别人写终态"；顺手删掉的那个文件
    也可能是接手者刚写出来的。只剩 ``lost`` 一个诚实的答案。
    """
    on = _on(settings)
    persona, topic = _active_topic(client, settings)
    fresh = _new_material(client, settings, persona, topic, key="s22",
                          paragraphs=[1, 2, 3], body=BODY_A)
    run_id = _cover(on, settings, persona, topic, {"甲材料": "new"})
    assert _synth(settings, run_id, lambda p, m: _update_reply(
        [{"material_id": fresh, "paragraphs": [1, 2]}]))["status"] == "saved"
    before = _run(settings, run_id)

    real_materialize = digests._materialize_artifact

    def materialize_then_lose(_settings, run):
        real_materialize(_settings, run)          # 真的把文件写出来
        _steal(settings, run_id)                  # 就在这之后被接手
        raise digests._Abort("提交前基准又变了")

    monkeypatch.setattr(digests, "_materialize_artifact", materialize_then_lose)

    out = synthesis.publish_update(settings, run_id)
    assert out["status"] == "lost", out

    after = _run(settings, run_id)
    assert after["status"] == "artifact_ready"    # 一个字都没改
    assert after["token"] == "covtoken_other"
    assert after["error"] is None
    assert after["finished_at"] is None
    assert _aborted_events(settings, run_id) == 0
    # 文件还在：那是接手者接下来要发布的那一份
    written = Path(daily_memories._memory_root(settings)) / str(before["artifact_path"])
    assert written.exists()
    assert _dispositions(settings, topic["id"], int(before["round_no"])) == []
