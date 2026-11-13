"""人工恢复入口：重开一轮 / 人工接受逾期产物。

这一批只验机制，不验文案：租约该拒的必须拒、旧任务必须收干净、材料错一份就
整笔不落地、同一个 key 不许开两轮或发两份、接受逾期产物不许再调模型。
时间全用 ``now=`` 推，不真等 14 天；模型全是假响应，不连网。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from app.db import connect
from app.errors import Conflict, InvalidRequest
from app.services import daily_materials, daily_topic_digests, daily_topic_recovery

from test_topic_digests import (  # noqa: F401 — 复用同一套造数据工具
    FIVE_PARAGRAPHS,
    THREE_PARAGRAPHS,
    _configure,
    _counter_reply,
    _calls,
    _create_reply,
    _judge_all,
    _later,
    _material_id,
    _memory,
    _persona,
    _register,
    _rows,
    _topic,
)


# ── 造数据 ──────────────────────────────────────────────────
# 一段话的材料：判定只覆盖 1 段，低于阈值（3 段）——这样到期才会被**释放**，
# 而不是像"达标但还没跑过"的候选那样停在 blocked。
ONE_PARAGRAPH = "买了鱼。"


def _candidate(client, settings, *, body: str = FIVE_PARAGRAPHS,
               key: str = "recovery") -> tuple[dict, str, dict]:
    """一个人格、一份材料、一个候选（判定覆盖全部段落）。"""
    persona = _persona(client)
    _configure(client, "material_judge")
    _configure(client, "topic_digest")
    memory = _memory(client, settings, persona["id"], body, key)
    _register(settings, persona["id"], memory)
    _judge_all(settings, persona["id"], "周末买菜")
    return persona, _material_id(settings, memory), _topic(settings, persona["id"])


def _expired(client, settings) -> tuple[dict, str, dict]:
    """到期释放后的候选：archived + 材料一条 released_expired。"""
    persona, material, topic = _candidate(client, settings, body=ONE_PARAGRAPH,
                                          key="expired")
    result = daily_topic_digests.expire_candidates(settings, now=_later(15))
    assert topic["id"] in result["released"], result
    return persona, material, _topic(settings, persona["id"])


def _inject_run(
    settings, topic: dict, *, status: str, lease_until: str, attempt_no: int,
    round_no: int | None = None, artifact: dict | None = None,
) -> str:
    """直接插一次 run：模拟"进程被杀了但租约还没到"这种没人收的遗留任务。"""
    run_id = f"digestrun_injected_{status}_{attempt_no}"
    snapshot = {"config": {}, "materials": []}
    conn = connect(settings.db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO daily_topic_synthesis_runs "
            "(id,persona_id,topic_id,round_no,attempt_no,trigger,input_digest,"
            "input_snapshot,material_count,model_role,model_name,prompt_version,status,"
            "token,lease_until,artifact_decision,artifact_json,started_at) "
            "VALUES (?,?,?,?,?,'manual',?,?,0,'topic_digest','m','v1',?,?,?,?,?,?)",
            (run_id, str(topic["persona_id"]), str(topic["id"]),
             int(round_no if round_no is not None else topic["current_round_no"]),
             attempt_no, "0" * 64, json.dumps(snapshot), status, f"token_{run_id}",
             lease_until, (artifact or {}).get("decision"),
             json.dumps(artifact) if artifact else None, _later(0)),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()
    return run_id


def _expired_pending_run(client, settings, monkeypatch) -> tuple[dict, str, dict, str]:
    """跑出一次"模型返回时已过期"的产物：真实链路，不是直接插行。"""
    persona, material, topic = _candidate(client, settings)
    base = datetime.now(timezone.utc).replace(microsecond=0)
    clock = {"value": base}

    monkeypatch.setattr(
        daily_topic_digests, "utcnow_iso",
        lambda: clock["value"].isoformat().replace("+00:00", "Z"),
    )
    expiry = (base + timedelta(seconds=30)).isoformat().replace("+00:00", "Z")
    conn = connect(settings.db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE daily_topics SET round_expires_at=? WHERE id=?",
                     (expiry, topic["id"]))
        conn.execute("COMMIT")
    finally:
        conn.close()

    def slow_model(profile, messages):
        clock["value"] = base + timedelta(seconds=60)
        return _create_reply([{"material_id": material, "paragraphs": [1, 2, 3]}])

    out = daily_topic_digests.run_synthesis(
        settings, persona_id=persona["id"], request_model=slow_model,
    )
    assert out["status"] == "expired_pending", out
    run_id = str(_rows(settings, "SELECT id FROM daily_topic_synthesis_runs")[0]["id"])
    return persona, material, _topic(settings, persona["id"]), run_id


# ── 1 重开成功：新轮、新期限、点名材料，之后真能跑出摘要 ─────
def test_reopen_round_opens_a_fresh_round_with_named_materials(client, settings):
    persona, material, topic = _expired(client, settings)

    view = daily_topic_recovery.preview_reopen(
        settings, persona_id=persona["id"], topic_id=topic["id"], now=_later(16),
    )
    assert view["can_reopen"] is True, view["blockers"]
    assert [item["material_id"] for item in view["available_materials"]] == [material]
    # 默认一份都不带：预览里"实际可纳入"是 0，阈值未达。
    assert view["selected"] == [] and view["threshold"]["met"] is False
    # 旧轮已经记进账本，并且写明是怎么结束的。
    assert len(view["rounds"]) == 1
    assert view["rounds"][0]["close_reason"] == "released_expired"
    # 预览只读：看完不该多出操作记录或账本行。
    assert _rows(settings, "SELECT * FROM daily_topic_manual_ops") == []
    assert len(_rows(settings, "SELECT * FROM daily_topic_rounds")) == 1

    result = daily_topic_recovery.reopen_round(
        settings, persona_id=persona["id"], topic_id=topic["id"],
        material_ids=[material], include_released=True, idempotency_key="reopen-1",
        note="材料够了，重开一轮", operator="test", now=_later(16),
    )
    assert result["status"] == "reopened", result
    assert result["previous_round"] == 1 and result["round_no"] == 2
    assert result["included"] == [material]
    assert result["released_reincluded"] == [material]
    # 只有一段旧材料：新轮不会替人凑数，阈值仍未达，等新材料自己进来。
    assert result["threshold"]["met"] is False

    after = _topic(settings, persona["id"])
    assert after["status"] == "candidate" and after["current_round_no"] == 2
    assert after["synthesis_blocked_at"] is None
    assert after["round_started_at"] == result["round_started_at"]
    assert after["round_expires_at"] == result["round_expires_at"]
    # 14 天是新的 14 天（人工授权），不是给旧轮续命。
    started = datetime.fromisoformat(after["round_started_at"].replace("Z", "+00:00"))
    expires = datetime.fromisoformat(after["round_expires_at"].replace("Z", "+00:00"))
    assert (expires - started).days == 14

    rounds = _rows(settings, "SELECT * FROM daily_topic_rounds ORDER BY round_no")
    assert [row["round_no"] for row in rounds] == [1, 2]
    # 第 1 轮**当初**是按到期释放结束的：这个原因不被重开覆盖（重开是新轮的起点，
    # 记在新轮的 opened_op_id 与操作记录里，不改写旧轮的结束原因）。
    assert rounds[0]["close_reason"] == "released_expired"
    assert rounds[0]["closed_at"] is not None and rounds[0]["member_count"] == 1
    assert rounds[1]["closed_at"] is None and rounds[1]["opened_op_id"] == result["op_id"]

    # 新轮确实拿到了执行机会：新材料按"当前轮"自动登记进来，凑够阈值就能跑，
    # 3 次额度也按轮号重算（上一轮的账不跟过来）。
    second = _memory(client, settings, persona["id"], THREE_PARAGRAPHS, "reopen-second")
    _register(settings, persona["id"], second)
    _judge_all(settings, persona["id"], "周末买菜")
    members = _rows(settings, "SELECT * FROM daily_topic_round_materials WHERE round_no=2")
    assert len(members) == 2

    store = _calls()
    second_id = _material_id(settings, second)
    reply = _create_reply([{"material_id": second_id, "paragraphs": [1, 2, 3]}])
    out = daily_topic_digests.run_synthesis(
        settings, persona_id=persona["id"], request_model=_counter_reply(store, reply),
        now=_later(17),
    )
    assert out["status"] == "published", out
    assert store["count"] == 1
    assert _topic(settings, persona["id"])["status"] == "active"
    rounds = _rows(settings, "SELECT * FROM daily_topic_rounds ORDER BY round_no")
    assert rounds[1]["close_reason"] == "published"
    assert rounds[1]["closed_at"] is not None


# ── 2 有效租约：拒绝重开，一格不动 ──────────────────────────
def test_reopen_refused_while_a_run_still_holds_a_lease(client, settings):
    persona, material, topic = _expired(client, settings)
    lease = (datetime.now(timezone.utc) + timedelta(days=17)).replace(
        microsecond=0).isoformat().replace("+00:00", "Z")
    run_id = _inject_run(
        settings, topic, status="running", lease_until=lease, attempt_no=2,
    )

    view = daily_topic_recovery.preview_reopen(
        settings, persona_id=persona["id"], topic_id=topic["id"], now=_later(16),
    )
    assert view["can_reopen"] is False
    assert any("租约" in reason for reason in view["blockers"]), view["blockers"]

    with pytest.raises(Conflict):
        daily_topic_recovery.reopen_round(
            settings, persona_id=persona["id"], topic_id=topic["id"],
            material_ids=[material], include_released=True,
            idempotency_key="reopen-lease", now=_later(16),
        )

    after = _topic(settings, persona["id"])
    assert after["current_round_no"] == 1 and after["status"] == "archived"
    assert _rows(settings, "SELECT * FROM daily_topic_manual_ops") == []
    assert [row["round_no"] for row in _rows(
        settings, "SELECT * FROM daily_topic_rounds")] == [1]
    # 那个任务没被动过：还在跑，还占着执行位置。
    assert _rows(settings, "SELECT * FROM daily_topic_synthesis_runs WHERE id=?",
                 (run_id,))[0]["status"] == "running"


# ── 3 旧任务隔离：遗留任务收成 discarded，旧产物不能再发 ─────
def test_reopen_closes_leftover_runs_and_old_artifact_stays_isolated(
    client, settings, monkeypatch,
):
    persona, material, topic, run_id = _expired_pending_run(client, settings, monkeypatch)
    run_before = _rows(settings, "SELECT * FROM daily_topic_synthesis_runs WHERE id=?",
                       (run_id,))[0]
    assert run_before["status"] == "expired_pending" and run_before["artifact_body"]

    result = daily_topic_recovery.reopen_round(
        settings, persona_id=persona["id"], topic_id=topic["id"],
        material_ids=[material], idempotency_key="reopen-leftover",
        note="不再等这份逾期产物", now=_later(1),
    )
    assert result["status"] == "reopened", result
    assert [row["run_id"] for row in result["discarded_runs"]] == [run_id]
    assert result["discarded_runs"][0]["artifact_kept"] is True

    run_after = _rows(settings, "SELECT * FROM daily_topic_synthesis_runs WHERE id=?",
                      (run_id,))[0]
    assert run_after["status"] == "discarded"
    assert run_after["error"] == "round_reopened"
    # 证据留着：正文、路径、sha 都还在，文件没删。
    assert run_after["artifact_body"] == run_before["artifact_body"]
    assert run_after["artifact_path"] == run_before["artifact_path"]
    assert run_after["artifact_sha256"] == run_before["artifact_sha256"]
    # 这一轮当初没有关（只是 blocked），是这次人工重开把它关掉的。
    rounds = _rows(settings, "SELECT * FROM daily_topic_rounds ORDER BY round_no")
    assert rounds[0]["close_reason"] == "reopened_manually"
    assert rounds[0]["closed_op_id"] == result["op_id"]

    # 旧任务不能借尸还魂：它的 token 已经发不出东西了。
    stale = daily_topic_digests.publish_artifact(
        settings, run_id, token=str(run_after["token"]), now=_later(1),
        allow_expired=True,
    )
    assert stale["status"] == "not_publishable", stale
    assert _rows(settings, "SELECT * FROM daily_topic_digest_revisions") == []

    # 新轮照常跑，不被旧任务挡住（部分唯一索引已被释放）。
    store = _calls()
    reply = _create_reply([{"material_id": material, "paragraphs": [1, 2, 3]}])
    out = daily_topic_digests.run_synthesis(
        settings, persona_id=persona["id"], request_model=_counter_reply(store, reply),
        now=_later(2),
    )
    assert out["status"] == "published", out
    assert _rows(settings, "SELECT * FROM daily_topic_synthesis_runs WHERE status='discarded'")
    assert len(_rows(settings, "SELECT * FROM daily_topic_digest_revisions")) == 1


# ── 4 无效材料：整笔回滚，同一个 key 还能重试 ────────────────
def test_invalid_material_rolls_back_the_whole_reopen(client, settings):
    persona, material, topic = _expired(client, settings)
    before_rounds = _rows(settings, "SELECT * FROM daily_topic_rounds")

    with pytest.raises(InvalidRequest) as error:
        daily_topic_recovery.reopen_round(
            settings, persona_id=persona["id"], topic_id=topic["id"],
            material_ids=[material, "material_does_not_exist"],
            include_released=True, idempotency_key="reopen-bad", now=_later(16),
        )
    assert "material_does_not_exist" in error.value.message

    after = _topic(settings, persona["id"])
    assert after["current_round_no"] == 1 and after["status"] == "archived"
    assert _rows(settings, "SELECT * FROM daily_topic_manual_ops") == []
    assert _rows(settings, "SELECT * FROM daily_topic_rounds") == before_rounds
    assert _rows(settings, "SELECT * FROM daily_topic_round_materials WHERE round_no=2") == []
    # 旧轮的释放记录没被这次失败动过。
    dispositions = _rows(settings, "SELECT * FROM daily_material_dispositions")
    assert [row["outcome"] for row in dispositions] == ["released_expired"]

    # 同一个 key 还能用：失败没有烧掉幂等键。
    result = daily_topic_recovery.reopen_round(
        settings, persona_id=persona["id"], topic_id=topic["id"],
        material_ids=[material], include_released=True,
        idempotency_key="reopen-bad", now=_later(16),
    )
    assert result["status"] == "reopened", result
    assert _topic(settings, persona["id"])["current_round_no"] == 2


# ── 5 幂等：同一个 key 不连续开轮 ───────────────────────────
def test_reopen_is_idempotent_on_the_same_key(client, settings):
    persona, material, topic = _expired(client, settings)
    first = daily_topic_recovery.reopen_round(
        settings, persona_id=persona["id"], topic_id=topic["id"],
        material_ids=[material], include_released=True,
        idempotency_key="reopen-dup", now=_later(16),
    )
    assert first["status"] == "reopened"

    second = daily_topic_recovery.reopen_round(
        settings, persona_id=persona["id"], topic_id=topic["id"],
        material_ids=[], idempotency_key="reopen-dup", now=_later(17),
    )
    assert second["status"] == "duplicate", second
    assert second["op_id"] == first["op_id"]
    assert second["result"]["round_no"] == 2

    after = _topic(settings, persona["id"])
    assert after["current_round_no"] == 2
    assert len(_rows(settings, "SELECT * FROM daily_topic_manual_ops")) == 1
    assert [row["round_no"] for row in _rows(
        settings, "SELECT * FROM daily_topic_rounds")] == [1, 2]
    assert len(_rows(
        settings, "SELECT * FROM daily_topic_round_materials WHERE round_no=2")) == 1

    # 换个 key 也不行：这一轮才刚开、没到期也没受阻，不需要重开。
    with pytest.raises(Conflict):
        daily_topic_recovery.reopen_round(
            settings, persona_id=persona["id"], topic_id=topic["id"],
            material_ids=[], idempotency_key="reopen-dup-2", now=_later(17),
        )
    assert _topic(settings, persona["id"])["current_round_no"] == 2


# ── 6 人工接受逾期产物：零模型调用，只豁免期限 ───────────────
def test_manual_accept_publishes_without_calling_the_model(
    client, settings, monkeypatch,
):
    persona, material, topic, run_id = _expired_pending_run(client, settings, monkeypatch)

    view = daily_topic_recovery.preview_accept(
        settings, persona_id=persona["id"], topic_id=topic["id"], run_id=run_id,
    )
    assert view["can_accept"] is True, view["blockers"]
    assert view["artifact"]["body"]
    assert [item["material_id"] for item in view["artifact"]["sources"]] == [material]
    assert view["artifact"]["sources"][0]["cited_paragraphs"] == [1, 2, 3]
    assert view["expired_by_seconds"] >= 30
    assert view["waived_checks"] == ["期限（round_expires_at）"]

    def explode(profile, messages):
        raise AssertionError("人工接受不允许再调模型")

    monkeypatch.setattr(daily_topic_digests, "request_digest_model", explode)

    result = daily_topic_recovery.accept_expired_artifact(
        settings, persona_id=persona["id"], topic_id=topic["id"], run_id=run_id,
        idempotency_key="accept-1", note="产物可用，接受", operator="test",
    )
    assert result["status"] == "accepted", result
    assert result["outcome"]["status"] == "published"
    assert result["outcome"]["sources"] == 1

    run = _rows(settings, "SELECT * FROM daily_topic_synthesis_runs")[0]
    assert run["status"] == "published" and run["result_digest_revision_id"]
    assert run["artifact_decision"] == "CREATE"
    revisions = _rows(settings, "SELECT * FROM daily_topic_digest_revisions")
    assert len(revisions) == 1 and revisions[0]["id"] == run["result_digest_revision_id"]
    assert len(_rows(settings, "SELECT * FROM daily_topic_digest_sources")) == 1
    assert _topic(settings, persona["id"])["status"] == "active"
    # 这一轮以"发布"结束，账本写了终点。
    rounds = _rows(settings, "SELECT * FROM daily_topic_rounds")
    assert rounds[0]["close_reason"] == "published"

    op = _rows(settings, "SELECT * FROM daily_topic_manual_ops")[0]
    assert op["state"] == "done" and op["kind"] == "accept_expired_artifact"

    # 再接受一次：已经发布，拒绝（不是再发一份）。
    with pytest.raises(Conflict):
        daily_topic_recovery.accept_expired_artifact(
            settings, persona_id=persona["id"], topic_id=topic["id"], run_id=run_id,
            idempotency_key="accept-2", now=_later(1),
        )
    assert len(_rows(settings, "SELECT * FROM daily_topic_digest_revisions")) == 1
    assert len(_rows(settings, "SELECT * FROM daily_topic_manual_ops")) == 1


# ── 7 已释放材料：只能显式纳入，旧记录不改 ──────────────────
def test_released_material_returns_only_when_explicitly_included(client, settings):
    persona, material, topic = _expired(client, settings)

    # 没给 include_released：拒绝，并说清它在第几轮被释放过。
    with pytest.raises(InvalidRequest) as error:
        daily_topic_recovery.reopen_round(
            settings, persona_id=persona["id"], topic_id=topic["id"],
            material_ids=[material], idempotency_key="reopen-implicit", now=_later(16),
        )
    assert "已按到期释放" in error.value.message
    assert _topic(settings, persona["id"])["current_round_no"] == 1

    # 显式确认之后才回来；旧释放记录一条不少、一个字不改。
    result = daily_topic_recovery.reopen_round(
        settings, persona_id=persona["id"], topic_id=topic["id"],
        material_ids=[material], include_released=True,
        idempotency_key="reopen-explicit", now=_later(16),
    )
    assert result["released_reincluded"] == [material]
    dispositions = _rows(settings, "SELECT * FROM daily_material_dispositions")
    assert len(dispositions) == 1
    assert dispositions[0]["outcome"] == "released_expired"
    assert dispositions[0]["topic_round_no"] == 1


# ── 8 零材料重开：不会把旧材料自动带回来 ────────────────────
def test_reopen_with_no_materials_does_not_bring_released_ones_back(
    client, settings,
):
    persona, material, topic = _expired(client, settings)
    result = daily_topic_recovery.reopen_round(
        settings, persona_id=persona["id"], topic_id=topic["id"], material_ids=[],
        idempotency_key="reopen-empty", now=_later(16),
    )
    assert result["status"] == "reopened" and result["included"] == []
    assert result["threshold"]["met"] is False

    # 新轮 0 份成员：自动流程不会因为"旧材料还挂着判定"就把它算进来。
    members = _rows(settings, "SELECT * FROM daily_topic_round_materials WHERE round_no=2")
    assert members == []

    store = _calls()
    reply = _create_reply([{"material_id": material, "paragraphs": [1, 2]}])
    out = daily_topic_digests.run_synthesis(
        settings, persona_id=persona["id"], request_model=_counter_reply(store, reply),
        now=_later(17),
    )
    assert out["status"] == "idle", out
    assert store["count"] == 0
    assert _rows(settings, "SELECT * FROM daily_topic_synthesis_runs") == []

    # 要它回来，只能再明确点一次名（走公开的显式纳入）。
    included = daily_materials.include_material_in_round(
        settings, persona_id=persona["id"], topic_id=topic["id"], material_id=material,
    )
    assert included["round_no"] == 2
    assert len(_rows(
        settings, "SELECT * FROM daily_topic_round_materials WHERE round_no=2")) == 1


# ── 9 接受逾期产物时另有任务在跑：拒绝 ──────────────────────
def test_accept_refused_while_another_run_holds_the_lease(
    client, settings, monkeypatch,
):
    persona, material, topic, run_id = _expired_pending_run(client, settings, monkeypatch)
    lease = (datetime.now(timezone.utc) + timedelta(days=15)).replace(
        microsecond=0).isoformat().replace("+00:00", "Z")
    _inject_run(settings, topic, status="running", lease_until=lease, attempt_no=2,
                round_no=1)

    view = daily_topic_recovery.preview_accept(
        settings, persona_id=persona["id"], topic_id=topic["id"], run_id=run_id,
    )
    assert view["can_accept"] is False
    assert any("租约" in reason for reason in view["blockers"]), view["blockers"]

    with pytest.raises(Conflict):
        daily_topic_recovery.accept_expired_artifact(
            settings, persona_id=persona["id"], topic_id=topic["id"], run_id=run_id,
            idempotency_key="accept-lease",
        )
    run = _rows(settings, "SELECT * FROM daily_topic_synthesis_runs WHERE id=?",
                (run_id,))[0]
    assert run["status"] == "expired_pending"
    assert _rows(settings, "SELECT * FROM daily_topic_digest_revisions") == []
    assert _rows(settings, "SELECT * FROM daily_topic_manual_ops") == []

# ── 10 成功与 DECLINE 之后都不再重开 ────────────────────────
def test_reopen_stops_after_publish_or_explicit_decline(client, settings):
    """口径：新轮不是"再来一次"的无限续命，成功或明确 DECLINE 就停。"""
    # A. 已经建成摘要：主题是 active，重开入口不适用。
    persona, material, topic = _candidate(client, settings, key="stop-publish")
    reply = _create_reply([{"material_id": material, "paragraphs": [1, 2, 3]}])
    out = daily_topic_digests.run_synthesis(
        settings, persona_id=persona["id"], request_model=lambda p, m: reply,
        now=_later(0),
    )
    assert out["status"] == "published", out
    view = daily_topic_recovery.preview_reopen(
        settings, persona_id=persona["id"], topic_id=topic["id"], now=_later(1),
    )
    assert view["can_reopen"] is False
    assert any("摘要" in reason for reason in view["blockers"]), view["blockers"]
    with pytest.raises(Conflict):
        daily_topic_recovery.reopen_round(
            settings, persona_id=persona["id"], topic_id=topic["id"],
            material_ids=[material], idempotency_key="stop-1", now=_later(1),
        )

    # B. 明确 DECLINE 之后到期释放：这一轮已经问过了，答的是"暂不建"。
    other = _persona(client)
    _configure(client, "material_judge")
    _configure(client, "topic_digest")
    memory = _memory(client, settings, other["id"], FIVE_PARAGRAPHS, "stop-decline")
    _register(settings, other["id"], memory)
    _judge_all(settings, other["id"], "周末买菜")
    decline = json.dumps({"decision": "DECLINE", "reason": "还太碎"},
                         ensure_ascii=False)
    second = daily_topic_digests.run_synthesis(
        settings, persona_id=other["id"], request_model=lambda p, m: decline,
        now=_later(0),
    )
    assert second["status"] == "declined", second
    released = daily_topic_digests.expire_candidates(settings, now=_later(15))
    assert released["released"], released
    topic2 = _topic(settings, other["id"])
    assert topic2["status"] == "archived"
    rounds = _rows(settings, "SELECT * FROM daily_topic_rounds WHERE topic_id=?",
                   (topic2["id"],))
    assert rounds[0]["close_reason"] == "declined"

    view = daily_topic_recovery.preview_reopen(
        settings, persona_id=other["id"], topic_id=topic2["id"], now=_later(16),
    )
    assert view["can_reopen"] is False
    assert any("DECLINE" in reason for reason in view["blockers"]), view["blockers"]
    with pytest.raises(Conflict):
        daily_topic_recovery.reopen_round(
            settings, persona_id=other["id"], topic_id=topic2["id"],
            material_ids=[_material_id(settings, memory)], include_released=True,
            idempotency_key="stop-2", now=_later(16),
        )


# ── 11 发布已提交、回执未回填：同键重试必须补齐，而不是被"已发布"挡回去 ──
ACCEPT_EVENT = daily_topic_recovery.ACCEPT_EVENT


def _accept_events(settings) -> list[dict]:
    return _rows(settings, "SELECT * FROM daily_memory_events WHERE type=?", (ACCEPT_EVENT,))


def test_retry_completes_receipt_when_publication_committed_first(
    client, settings, monkeypatch,
):
    """崩在"发布已提交、回执未写"之间：同键重试只补账，不重发、不调模型。"""
    persona, material, topic, run_id = _expired_pending_run(client, settings, monkeypatch)
    original = daily_topic_digests.publish_artifact
    calls = {"publish": 0}

    def publish_then_crash(*args, **kwargs):
        calls["publish"] += 1
        outcome = original(*args, **kwargs)
        assert outcome["status"] == "published", outcome
        raise RuntimeError("进程在发布提交之后、回执写入之前退出")

    def explode(profile, messages):
        raise AssertionError("补回执不允许再调模型")

    monkeypatch.setattr(daily_topic_digests, "publish_artifact", publish_then_crash)
    monkeypatch.setattr(daily_topic_digests, "request_digest_model", explode)

    kwargs = dict(persona_id=persona["id"], topic_id=topic["id"], run_id=run_id,
                  idempotency_key="accept-crash", note="产物可用", operator="ling")
    with pytest.raises(RuntimeError):
        daily_topic_recovery.accept_expired_artifact(settings, **kwargs)

    # 现场：发布成了，回执停在 claimed，审计里还没有这一笔。
    op = _rows(settings, "SELECT * FROM daily_topic_manual_ops")[0]
    assert op["state"] == "claimed" and op["finished_at"] is None
    assert _accept_events(settings) == []
    run = _rows(settings, "SELECT * FROM daily_topic_synthesis_runs WHERE id=?", (run_id,))[0]
    assert run["status"] == "published"
    revision_id = str(run["result_digest_revision_id"])
    assert revision_id

    # 同键重试。publish_artifact 还挂着"发完就崩"的版本：真去重发就会再抛一次。
    retried = daily_topic_recovery.accept_expired_artifact(settings, **kwargs)
    assert retried["status"] == "accepted", retried
    assert retried["recovered"] is True
    assert retried["op_id"] == op["id"]
    assert retried["outcome"]["status"] == "published"
    assert retried["outcome"]["revision_id"] == revision_id
    assert retried["outcome"]["sources"] == 1
    assert calls["publish"] == 1, "补回执不该再发布一次"

    op_after = _rows(settings, "SELECT * FROM daily_topic_manual_ops WHERE id=?",
                     (op["id"],))[0]
    assert op_after["state"] == "done" and op_after["finished_at"]
    stored = json.loads(op_after["result"])
    assert stored["recovered"] is True and stored["outcome"]["revision_id"] == revision_id

    # 没有第二份摘要、没有第二条人工接受事件。
    assert len(_rows(settings, "SELECT * FROM daily_topic_digest_revisions")) == 1
    assert len(_rows(settings, "SELECT * FROM daily_topic_digest_sources")) == 1
    events = _accept_events(settings)
    assert len(events) == 1
    payload = json.loads(events[0]["payload"])
    assert payload["op_id"] == op["id"] and payload["revision_id"] == revision_id
    assert payload["recovered"] is True

    # 再来一次同一个键：幂等回放，什么都不再写。
    again = daily_topic_recovery.accept_expired_artifact(settings, **kwargs)
    assert again["status"] == "duplicate", again
    assert again["result"]["outcome"]["revision_id"] == revision_id
    assert len(_rows(settings, "SELECT * FROM daily_topic_manual_ops")) == 1
    assert len(_accept_events(settings)) == 1


# ── 12 未完成的键不能被指向另一份产物 ──────────────────────
def test_unfinished_key_cannot_be_pointed_at_another_run(client, settings, monkeypatch):
    persona, material, topic, run_id = _expired_pending_run(client, settings, monkeypatch)
    other_run = _inject_run(
        settings, topic, status="expired_pending", lease_until=_later(-1), attempt_no=9,
        artifact={"decision": "CREATE"},
    )
    conn = connect(settings.db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO daily_topic_manual_ops "
            "(id,persona_id,topic_id,kind,idempotency_key,state,request,result,note,"
            "created_at) VALUES (?,?,?,?,?,'claimed',?,'','认领了另一个任务',?)",
            ("manualop_claimed_other", persona["id"], topic["id"],
             daily_topic_recovery.KIND_ACCEPT, "accept-mixed",
             json.dumps({"run_id": other_run, "operator": "ling"}), _later(0)),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()

    with pytest.raises(Conflict):
        daily_topic_recovery.accept_expired_artifact(
            settings, persona_id=persona["id"], topic_id=topic["id"], run_id=run_id,
            idempotency_key="accept-mixed", note="想换个目标", operator="ling",
        )

    # 那条认领行一字未动：既没替别人的目标发布，也没把自己写成完成。
    op = _rows(settings, "SELECT * FROM daily_topic_manual_ops WHERE id=?",
               ("manualop_claimed_other",))[0]
    assert op["state"] == "claimed" and op["finished_at"] is None
    assert _rows(settings, "SELECT * FROM daily_topic_digest_revisions") == []
    assert _rows(settings, "SELECT * FROM daily_topic_synthesis_runs WHERE id=?",
                 (run_id,))[0]["status"] == "expired_pending"
