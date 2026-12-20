"""夜间主题巩固 · Phase 2 审计修复回归（P1 并发/恢复/冻结/处置/查重/跨域）。

覆盖上一轮审计复现的 P1 缺陷，防止回退：
- 旧执行者不能冒用新租约发布（租约令牌一路传递，不重新读库认领）；
- 失败恢复多处断点（当日中断续跑、文件失败不终结、租约过期重领、模型失败重试）；
- 冻结的是模型实际看过的修订（inspect 后修改不能冻结）；
- no_change 分支的完整性与版本校验；
- 未被摘要引用的材料记 considered 而非 absorbed；
- confirm_new 精确核对提案指纹、同请求/本轮新提案向量以数值参与查重；
- 普通域记忆不能跨域归入主题、跨域同名补后缀。
"""

from __future__ import annotations

import hashlib
import json
from contextlib import closing
from dataclasses import replace

import pytest

from app.db import connect, init_db
from app.errors import Conflict, InvalidRequest
from app.services import daily_atomic_memories as atoms
from app.services import daily_nightly as nightly
from app.services import daily_nightly_execution as execution
from app.services import daily_nightly_planning as planning
from app.services import daily_digest_store as digests

from test_daily_nightly_planning import _persona, _domain, _atomic, _topic, _run


@pytest.fixture()
def case(settings, tmp_path, monkeypatch):
    s = replace(settings, db_path=tmp_path / "data" / "audit.db",
                nightly_consolidation_enabled=True)
    init_db(s.db_path)
    c = connect(s.db_path)
    _persona(c)
    _domain(c)
    _atomic(c)
    _run(c)
    c.execute("UPDATE daily_atomic_memory_revisions SET content_sha256=?",
              (hashlib.sha256("记忆内容".encode()).hexdigest(),))
    c.close()
    monkeypatch.setattr(planning, "_embed_text", lambda *_: None)
    return s


def _refs(s, mid="m1"):
    c = connect(s.db_path)
    r = c.execute(
        "SELECT m.current_revision_id, r.content_sha256 FROM daily_atomic_memories m "
        "JOIN daily_atomic_memory_revisions r ON r.id=m.current_revision_id WHERE m.id=?",
        (mid,),
    ).fetchone()
    c.close()
    return [{"atomic_memory_id": mid, "revision_id": r["current_revision_id"],
             "content_sha256": r["content_sha256"]}]


def _plan_item(s, iid="item1", tid="t1", mid="m1", base=None, action="create_topic",
               status="running"):
    # 默认 running + 有效租约，便于 _stage 直接暂存；需要 planned 时显式传并清租约。
    lease = "owner-token" if status in ("running", "artifact_ready") else None
    until = "2099-01-01T00:00:00Z" if status in ("running", "artifact_ready") else None
    c = connect(s.db_path)
    c.execute(
        "INSERT INTO daily_nightly_plan_items(id,run_id,persona_id,domain_id,action,"
        "target_topic_id,proposed_title,atomic_refs_json,base_digest_revision_id,status,"
        "lease_token,lease_until,created_at,updated_at) "
        "VALUES (?,'run1','p1','d1',?,?,'主题',?,?,?,?,?,?,?)",
        (iid, action, tid, json.dumps(_refs(s, mid)), base, status, lease, until, "now", "now"),
    )
    c.close()


def _stage(s, iid="item1", mid="m1", verdict="new", body="当前结论：测试事实。"):
    rs = _refs(s, mid)
    execution.stage_artifact(s, iid, body=body, cited=[mid], scope_desc="范围", new_aliases=[],
                             verdicts=[{**rs[0], "verdict": verdict, "basis": "测试事实",
                                        "conflict_kind": "correction"}])


def _first_digest(s):
    _plan_item(s)
    _stage(s)
    return execution.publish_artifact(s, "item1", run_id="run1", persona_id="p1")["revision_id"]


def _fake_models(monkeypatch, s):
    monkeypatch.setattr(execution, "_model_verdicts",
                        lambda *a: [{**_refs(s)[0], "verdict": "new"}])
    monkeypatch.setattr(execution, "generate_digest_body",
                        lambda *a, **k: dict(body="事实", cited_atomic_ids=["m1"],
                                             scope_desc="", new_aliases=[]))


# ── P1-1：租约令牌一路传递 ────────────────────────────────────────


def test_old_worker_cannot_adopt_replacement_lease(case, monkeypatch):
    _plan_item(case, status="planned")
    _fake_models(monkeypatch, case)
    replacement = []

    def slow_generation(*a, **k):
        c = connect(case.db_path)
        c.execute("UPDATE daily_nightly_plan_items SET lease_until='2000-01-01T00:00:00Z' "
                  "WHERE id='item1'")
        c.close()
        replacement.append(execution._claim(case, "item1")["lease_token"])
        return dict(body="旧执行者的产物", cited_atomic_ids=["m1"], scope_desc="", new_aliases=[])

    monkeypatch.setattr(execution, "generate_digest_body", slow_generation)
    execution.execute_step2(case, "p1", "run1")
    c = connect(case.db_path)
    state = dict(c.execute("SELECT status, lease_token FROM daily_nightly_plan_items "
                           "WHERE id='item1'").fetchone())
    c.close()
    assert state["status"] == "running" and state["lease_token"] == replacement[0]


# ── P1-2：失败恢复断点 ────────────────────────────────────────────


def test_current_day_interrupted_planning_is_resumed(case, monkeypatch):
    c = connect(case.db_path)
    c.execute("UPDATE daily_nightly_runs SET run_date=?", (nightly._nightly_date(case),))
    c.close()
    called = []
    monkeypatch.setattr(nightly, "_plan_step1", lambda *a: called.append("plan") or {})
    monkeypatch.setattr(nightly, "_execute_step2", lambda *a: called.append("execute") or {})
    nightly.run_nightly_round(case, "p1")
    assert called == ["plan", "execute"]


def test_historical_interrupted_planning_is_not_skipped(case, monkeypatch):
    called = []
    monkeypatch.setattr(nightly, "_plan_step1", lambda *a: called.append("plan") or {})
    monkeypatch.setattr(nightly, "_execute_step2", lambda *a: called.append("execute") or {})
    nightly._recover_unfinished(case, "p1")
    assert "plan" in called


def test_model_failure_is_retried_not_terminal(case, monkeypatch):
    _plan_item(case, status="planned")

    def temporary_failure(*a):
        raise RuntimeError("synthetic transient upstream error")

    monkeypatch.setattr(execution, "_model_verdicts", temporary_failure)
    execution.execute_step2(case, "p1", "run1")
    c = connect(case.db_path)
    r = dict(c.execute("SELECT status, attempts FROM daily_nightly_plan_items "
                       "WHERE id='item1'").fetchone())
    c.close()
    assert r["attempts"] < 3 and r["status"] in ("planned", "running")


def test_expired_artifact_is_reclaimed_then_published(case):
    _plan_item(case)  # running
    _stage(case)  # → artifact_ready
    c = connect(case.db_path)
    c.execute("UPDATE daily_nightly_plan_items SET lease_until='2000-01-01T00:00:00Z'")
    c.close()
    out = execution.execute_step2(case, "p1", "run1")
    assert out["results"][0]["status"] == "published"


def test_publication_records_actual_topic_creation_for_activity_summary(case):
    base = _first_digest(case)
    with closing(connect(case.db_path)) as c:
        assert c.execute("SELECT created_topic FROM daily_nightly_plan_items WHERE id='item1'").fetchone()[0] == 1
        _atomic(c, mid='m2', rev='r2')
    _plan_item(case, iid='item2', mid='m2', base=base, action='assign_existing')
    _stage(case, iid='item2', mid='m2')
    execution.publish_artifact(case, 'item2', run_id='run1', persona_id='p1')
    with closing(connect(case.db_path)) as c:
        assert c.execute("SELECT created_topic FROM daily_nightly_plan_items WHERE id='item2'").fetchone()[0] == 0


# ── P1-3：冻结的是模型看过的修订 ──────────────────────────────────


def test_plan_cannot_freeze_new_revision_model_never_saw(case):
    planning.inspect_domain(case, "p1", "run1", "work")
    old = _refs(case)[0]
    atoms.revise_atomic_memory(case, "p1", "m1", content="人工修改后的新事实",
                               expected_revision_id=old["revision_id"],
                               expected_sha256=old["content_sha256"])
    with pytest.raises((InvalidRequest, Conflict)):
        planning.save_domain_plan(case, "p1", "run1", "work",
                                  new_topics=[{"title": "主题", "atomic_ids": ["m1"]}])


def test_staged_foreign_persona_source_cannot_publish(case):
    c = connect(case.db_path)
    try:
        _persona(c, pid='p2')
        _domain(c, pid='p2', did='d2')
        _atomic(c, pid='p2', did='d2', mid='foreign', rev='foreign-revision')
    finally:
        c.close()
    # Recovered JSON can name a real revision, but it still belongs to p2.
    _plan_item(case, mid='foreign')
    _stage(case, mid='foreign')
    with pytest.raises(execution.StaleReference, match='冻结材料已失效'):
        execution.publish_artifact(case, 'item1', run_id='run1', persona_id='p1')
    c = connect(case.db_path)
    try:
        for table in ('daily_topic_digest_revisions', 'daily_topic_digest_atomic_sources',
                      'daily_atomic_topic_dispositions'):
            assert c.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] == 0
        assert c.execute("SELECT triage_status,absorbed_in_revision FROM daily_atomic_memories WHERE id='foreign'").fetchone()[:] == ('pending', None)
    finally:
        c.close()


def test_standalone_update_does_not_close_concurrently_edited_revision(case, monkeypatch):
    c = connect(case.db_path)
    _atomic(c, mid="m2", rev="r2")
    for idx in range(3, 7):
        _atomic(c, mid=f"m{idx}", rev=f"r{idx}")
    c.close()
    edit = []

    def embedding(*a):
        if not edit:
            old = _refs(case, "m2")[0]
            edit.append(atoms.revise_atomic_memory(
                case, "p1", "m2", content="新版本必须保持待审",
                expected_revision_id=old["revision_id"], expected_sha256=old["content_sha256"]))
        return None

    monkeypatch.setattr(planning, "_embed_text", embedding)
    planning.inspect_domain(case, "p1", "run1", "work")
    planning.save_domain_plan(case, "p1", "run1", "work",
                              new_topics=[{"title": "主题", "atomic_ids": ["m1"]}],
                              keep_standalone=["m2"])
    c = connect(case.db_path)
    state = c.execute("SELECT triage_status FROM daily_atomic_memories WHERE id='m2'").fetchone()[0]
    c.close()
    assert state == "pending"


# ── P1-4：no_change 完整性与版本校验 ──────────────────────────────


def test_no_change_does_not_consume_newly_edited_memory(case, monkeypatch):
    base = _first_digest(case)
    c = connect(case.db_path)
    _atomic(c, mid="m2", rev="r2")
    c.close()
    _plan_item(case, iid="item2", mid="m2", base=base, action="assign_existing", status="planned")
    old = _refs(case, "m2")[0]

    def coverage(*a):
        atoms.revise_atomic_memory(case, "p1", "m2", content="更正后的新事实",
                                   expected_revision_id=old["revision_id"],
                                   expected_sha256=old["content_sha256"])
        return [{**old, "verdict": "covered", "basis": "测试事实"}]

    monkeypatch.setattr(execution, "_model_verdicts", coverage)
    execution.execute_step2(case, "p1", "run1")
    c = connect(case.db_path)
    r = dict(c.execute("SELECT triage_status, absorbed_in_revision FROM daily_atomic_memories "
                       "WHERE id='m2'").fetchone())
    c.close()
    assert r["triage_status"] == "pending" and not r["absorbed_in_revision"]


def test_partial_verdicts_do_not_make_whole_plan_no_change(case, monkeypatch):
    base = _first_digest(case)
    c = connect(case.db_path)
    _atomic(c, mid="m2", rev="r2")
    _atomic(c, mid="m3", rev="r3")
    c.close()
    _plan_item(case, iid="item2", mid="m2", base=base, action="assign_existing", status="planned")
    c = connect(case.db_path)
    c.execute("UPDATE daily_nightly_plan_items SET atomic_refs_json=? WHERE id='item2'",
              (json.dumps(_refs(case, "m2") + _refs(case, "m3")),))
    c.close()
    monkeypatch.setattr(execution, "_model_verdicts",
                        lambda *a: [{**_refs(case, "m2")[0], "verdict": "covered",
                                     "basis": "测试事实"}])
    monkeypatch.setattr(execution, "generate_digest_body",
                        lambda *a, **k: dict(body="新增事实", cited_atomic_ids=["m3"],
                                             scope_desc="", new_aliases=[]))
    out = execution.execute_step2(case, "p1", "run1")
    assert out["results"][0]["status"] != "no_change"


# ── P1-5：未引用材料记 considered ─────────────────────────────────


def test_new_but_uncited_memory_remains_considered(case):
    base = _first_digest(case)
    c = connect(case.db_path)
    _atomic(c, mid="m2", rev="r2")
    c.close()
    _plan_item(case, iid="item2", action="assign_existing", base=base, mid="m2")
    execution.stage_artifact(case, "item2", body="摘要没有采用这条材料", cited=[],
                             scope_desc="", new_aliases=[],
                             verdicts=[{**_refs(case, "m2")[0], "verdict": "new"}])
    execution.publish_artifact(case, "item2", run_id="run1", persona_id="p1")
    c = connect(case.db_path)
    out = c.execute("SELECT outcome FROM daily_atomic_topic_dispositions "
                    "WHERE atomic_memory_id='m2' AND plan_item_id='item2'").fetchone()[0]
    c.close()
    assert out == "considered"


# ── P1-6：confirm_new 精确核对 + 向量候选池 ────────────────────────


def test_confirm_new_checks_exact_proposal_not_just_presence(case, monkeypatch):
    c = connect(case.db_path)
    _topic(c)
    c.close()
    monkeypatch.setattr(planning, "_vector_dup_check",
                        lambda *a: [{"topic_id": "t1", "raw_cosine": 0.96}])
    planning.inspect_domain(case, "p1", "run1", "work")
    out = planning.save_domain_plan(
        case, "p1", "run1", "work",
        new_topics=[{"title": "另一种叫法", "atomic_ids": ["m1"],
                     "confirm_new": True, "proposal_sha256": "f" * 64}],
    )
    assert not out["saved_plan_items"]


def test_in_request_semantic_duplicate_vectors_are_numeric(case, monkeypatch):
    c = connect(case.db_path)
    _atomic(c, mid="m2", rev="r2")
    for idx in range(3, 7):
        _atomic(c, mid=f"m{idx}", rev=f"r{idx}")
    c.close()
    monkeypatch.setattr(planning, "_embed_text", lambda *a: [[1.0, 0.0]])
    planning.inspect_domain(case, "p1", "run1", "work")
    out = planning.save_domain_plan(
        case, "p1", "run1", "work",
        new_topics=[{"title": "第一标题", "atomic_ids": ["m1"]},
                    {"title": "相似标题", "atomic_ids": ["m2"]}],
    )
    assert out["dup_candidates"]


def test_previously_saved_plans_participate_in_semantic_duplicate_check(case, monkeypatch):
    c = connect(case.db_path)
    _atomic(c, mid="m2", rev="r2")
    for idx in range(3, 7):
        _atomic(c, mid=f"m{idx}", rev=f"r{idx}")
    c.close()
    monkeypatch.setattr(planning, "_embed_text", lambda *a: [[1.0, 0.0]])
    planning.inspect_domain(case, "p1", "run1", "work")
    planning.save_domain_plan(case, "p1", "run1", "work",
                              new_topics=[{"title": "第一标题", "atomic_ids": ["m1"]}])
    out = planning.save_domain_plan(case, "p1", "run1", "work",
                                    new_topics=[{"title": "相似标题", "atomic_ids": ["m2"]}])
    assert out["dup_candidates"]


# ── P1-7：跨域限制与同名消歧 ──────────────────────────────────────


def test_assignment_cannot_cross_domains(case):
    c = connect(case.db_path)
    _domain(c, did="d2", skey="life", name="生活")
    _topic(c, did="d2", tid="life_topic")
    c.close()
    with pytest.raises(InvalidRequest):
        planning.save_domain_plan(case, "p1", "run1", "work",
                                  assign_to_existing=[{"topic_id": "life_topic",
                                                       "atomic_ids": ["m1"]}])


def test_cross_domain_planned_name_gets_disambiguating_suffix(case):
    c = connect(case.db_path)
    _domain(c, did="d2", skey="life", name="生活")
    _atomic(c, did="d2", mid="m2", rev="r2")
    for idx in range(3, 8):
        _atomic(c, did="d1", mid=f"ma{idx}", rev=f"ra{idx}")
        _atomic(c, did="d2", mid=f"mb{idx}", rev=f"rb{idx}")
    c.close()
    planning.inspect_domain(case, "p1", "run1", "work")
    planning.save_domain_plan(case, "p1", "run1", "work",
                              new_topics=[{"title": "同名主题", "atomic_ids": ["m1"]}])
    planning.inspect_domain(case, "p1", "run1", "life")
    out = planning.save_domain_plan(case, "p1", "run1", "life",
                                    new_topics=[{"title": "同名主题", "atomic_ids": ["m2"]}])
    c = connect(case.db_path)
    title = c.execute("SELECT proposed_title FROM daily_nightly_plan_items WHERE id=?",
                      (out["saved_plan_items"][0],)).fetchone()[0]
    c.close()
    assert title != "同名主题"


# ── 第三轮复核：6 项 P1（迟到失败清租约/候选回执/恢复暂存/发布重试/覆盖集合/展示快照）──


def test_late_failure_cannot_clear_new_owner_lease(case, monkeypatch):
    """旧执行者迟到失败收尾时，不能清掉新执行者已领取的租约。"""
    import sqlite3
    _plan_item(case, status="planned")
    monkeypatch.setattr(execution, "_model_verdicts",
                        lambda *a, **k: [{**_refs(case)[0], "verdict": "new"}])
    replacement = []

    def late_failure(*a, **k):
        c = connect(case.db_path)
        c.execute("UPDATE daily_nightly_plan_items SET lease_until='2000-01-01T00:00:00Z' "
                  "WHERE id='item1'")
        c.close()
        replacement.append(execution._claim(case, "item1")["lease_token"])
        raise RuntimeError("synthetic late failure from previous owner")

    monkeypatch.setattr(execution, "generate_digest_body", late_failure)
    execution.execute_step2(case, "p1", "run1")
    c = connect(case.db_path)
    r = dict(c.execute("SELECT status, lease_token FROM daily_nightly_plan_items "
                       "WHERE id='item1'").fetchone())
    c.close()
    assert r["status"] == "running" and r["lease_token"] == replacement[0], r


def test_duplicate_candidate_receipt_allows_legitimate_confirmation(case, monkeypatch):
    """候选回执携带稳定 target_topic_id + 提案哈希，模型可据此 confirm_new 成功落库。"""
    c = connect(case.db_path)
    _topic(c)
    c.close()
    planning.inspect_domain(case, "p1", "run1", "work")
    monkeypatch.setattr(planning, "_vector_dup_check",
                        lambda *a, **k: [{"topic_id": "t1", "raw_cosine": 0.9}])
    proposal = {"title": "相似但独立的另一件事", "scope_desc": "另一个对象",
                "atomic_ids": ["m1"]}
    result = planning.save_domain_plan(case, "p1", "run1", "work", new_topics=[proposal])
    receipt = result["dup_candidates"][0]
    assert receipt.get("proposal_sha256") and receipt.get("target_topic_id"), receipt
    confirmed = {**proposal, "confirm_new": True,
                 "proposal_sha256": receipt["proposal_sha256"],
                 "target_topic_id": receipt["target_topic_id"]}
    final = planning.save_domain_plan(case, "p1", "run1", "work", new_topics=[confirmed])
    assert final["saved_plan_items"], {"receipt": receipt, "confirmation_result": final}


def test_third_attempt_staged_result_published_without_new_model(case, monkeypatch):
    """已暂存成功产物（artifact_ready）即使 attempts 达上限，恢复时也应继续发布而非判失败。"""
    _plan_item(case)
    _stage(case)
    c = connect(case.db_path)
    c.execute("UPDATE daily_nightly_plan_items SET attempts=3, "
              "lease_until='2000-01-01T00:00:00Z'")
    c.execute("UPDATE daily_nightly_runs SET status='executing'")
    c.close()
    monkeypatch.setattr(execution, "_model_verdicts",
                        lambda *a, **k: pytest.fail("staged result must be reused"))
    nightly._recover_unfinished(case, "p1")
    c = connect(case.db_path)
    r = dict(c.execute("SELECT status, error_code FROM daily_nightly_plan_items").fetchone())
    c.close()
    assert r["status"] == "succeeded", r


def test_database_publish_retry_reuses_staged_result(case, monkeypatch):
    """发布阶段 DB 失败后，重试应复用已暂存产物，不重新调用模型生成摘要。"""
    import sqlite3
    _plan_item(case, status="planned")
    monkeypatch.setattr(execution, "_model_verdicts",
                        lambda *a, **k: [{**_refs(case)[0], "verdict": "new"}])
    generated = []

    def generation(*a, **k):
        generated.append("call")
        return dict(body="已暂存的事实", cited_atomic_ids=["m1"], scope_desc="", new_aliases=[])

    monkeypatch.setattr(execution, "generate_digest_body", generation)
    original = execution._verify_frozen
    calls = []

    def fail_once(*a, **k):
        calls.append("verify")
        if len(calls) == 1:
            raise sqlite3.OperationalError("synthetic database publish failure")
        return original(*a, **k)

    monkeypatch.setattr(execution, "_verify_frozen", fail_once)
    execution.execute_step2(case, "p1", "run1")
    execution.execute_step2(case, "p1", "run1")
    assert len(generated) == 1, generated


def test_duplicate_coverage_rows_do_not_hide_unreviewed_material(case, monkeypatch):
    """覆盖判定对同一条材料重复返回多条 covered 时，不能把未审材料误判为全部已覆盖。"""
    c = connect(case.db_path)
    _atomic(c, mid="m2", rev="r2")
    _atomic(c, mid="m3", rev="r3")
    c.close()
    _plan_item(case, iid="item2", mid="m2", action="assign_existing")
    c = connect(case.db_path)
    c.execute("UPDATE daily_nightly_plan_items SET atomic_refs_json=? WHERE id='item2'",
              (json.dumps(_refs(case, "m2") + _refs(case, "m3")),))
    c.close()
    covered = {**_refs(case, "m2")[0], "verdict": "covered", "basis": "测试事实"}
    monkeypatch.setattr(execution, "_model_verdicts",
                        lambda *a, **k: [dict(covered), dict(covered)])
    monkeypatch.setattr(execution, "generate_digest_body",
                        lambda *a, **k: dict(body="新事实", cited_atomic_ids=["m3"],
                                             scope_desc="", new_aliases=[]))
    result = execution.execute_step2(case, "p1", "run1")
    assert result["results"][0]["status"] != "no_change", result


def test_memory_absent_from_inspected_page_cannot_be_planned(case):
    """不在 inspect 展示快照里的材料，不能进入计划（未展示给模型的材料必须被拒绝）。"""
    c = connect(case.db_path)
    _atomic(c, mid="m2", rev="r2")
    c.close()
    shown = planning.inspect_domain(case, "p1", "run1", "work", limit=1)
    assert [r["atomic_memory_id"] for r in shown["materials"]] == ["m1"]
    with pytest.raises((InvalidRequest, Conflict)):
        planning.save_domain_plan(case, "p1", "run1", "work",
                                  new_topics=[{"title": "未看过的材料", "atomic_ids": ["m2"]}])


# ── 第四轮复核：文件错误租约/空快照/别名歧义/跨域后缀 ───────────────


def test_late_file_error_cannot_reopen_new_owner_completed_job(case, monkeypatch):
    """旧执行者迟到的文件落盘错误，不能把新执行者已成功发布的任务改回待发布。"""
    _plan_item(case)
    c = connect(case.db_path)
    c.execute("UPDATE daily_nightly_plan_items SET status='planned', "
              "lease_token=NULL, lease_until=NULL")
    c.close()
    monkeypatch.setattr(execution, "_model_verdicts",
                        lambda *_a: [{**_refs(case)[0], "verdict": "new"}])
    monkeypatch.setattr(execution, "generate_digest_body",
                        lambda *a, **k: dict(body="已暂存的事实", cited_atomic_ids=["m1"],
                                             scope_desc="", new_aliases=[]))
    original = digests._write_digest_file
    started = []
    replacement = []

    def delayed_old_write(s, path, body):
        if started:
            return original(s, path, body)
        started.append(True)
        c = connect(s.db_path)
        c.execute("UPDATE daily_nightly_plan_items SET lease_until='2000-01-01T00:00:00Z' "
                  "WHERE id='item1'")
        c.close()
        token = execution._reclaim(s, "item1")["lease_token"]
        replacement.append(execution.publish_artifact(s, "item1", run_id="run1",
                                                      persona_id="p1", lease_token=token))
        raise OSError("synthetic delayed write failure from old owner")

    monkeypatch.setattr(digests, "_write_digest_file", delayed_old_write)
    execution.execute_step2(case, "p1", "run1")
    assert replacement[0]["status"] == "published", replacement
    c = connect(case.db_path)
    state = c.execute("SELECT status FROM daily_nightly_plan_items WHERE id='item1'").fetchone()[0]
    c.close()
    assert state == "succeeded", state


def test_model_cannot_save_before_any_inspection(case, monkeypatch):
    """模型完全跳过 inspect、直接保存计划时，空快照也应拒绝未展示材料。"""
    monkeypatch.setattr(planning, "get_chat_profile", lambda *_: {})
    calls = iter([
        {"tool": "save_domain_plan",
         "arguments": {"domain": "work",
                       "new_topics": [{"title": "未看材料的计划", "atomic_ids": ["m1"]}]}},
        {"tool": "finish_nightly_planning", "arguments": {}},
    ])
    monkeypatch.setattr(planning, "_request", lambda *_: json.dumps(next(calls)))
    try:
        planning.plan_step1(case, "p1", "run1", "run-owner")
    except (Conflict, InvalidRequest):
        pass
    c = connect(case.db_path)
    n = c.execute("SELECT COUNT(*) FROM daily_nightly_plan_items").fetchone()[0]
    c.close()
    assert n == 0, n


def test_alias_ambiguity_receipt_can_confirm_new_topic(case):
    """多主题共用别名产生同名歧义时，confirm_new 应能新建主题而非反复返回候选。"""
    c = connect(case.db_path)
    _topic(c, tid="t1", name="主题一")
    _topic(c, tid="t2", name="主题二")
    c.execute("UPDATE daily_topics SET aliases_json=?", (json.dumps(["共同别名"]),))
    c.close()
    planning.inspect_domain(case, "p1", "run1", "work")
    proposal = {"title": "共同别名", "scope_desc": "独立的第三件事", "atomic_ids": ["m1"]}
    response = planning.save_domain_plan(case, "p1", "run1", "work", new_topics=[proposal])
    receipt = response["dup_candidates"][0]
    confirmed = {**proposal, "confirm_new": True,
                 "target_topic_id": receipt["target_topic_id"],
                 "proposal_sha256": receipt["proposal_sha256"]}
    result = planning.save_domain_plan(case, "p1", "run1", "work", new_topics=[confirmed])
    assert result["saved_plan_items"], result


def test_cross_domain_name_suffix_survives_confirmation(case, monkeypatch):
    """跨域同名首次加后缀后，确认阶段应保留后缀而非去掉后重新撞名。"""
    c = connect(case.db_path)
    _domain(c, did="d2", skey="life", name="生活")
    _topic(c, did="d2", tid="life_topic", name="租约")
    _topic(c, did="d1", tid="work_topic", name="另一个租约")
    c.close()
    planning.inspect_domain(case, "p1", "run1", "work")
    monkeypatch.setattr(planning, "_vector_dup_check",
                        lambda *_a: [{"topic_id": "work_topic", "raw_cosine": 0.9}])
    proposal = {"title": "租约", "scope_desc": "工作场地租约", "atomic_ids": ["m1"]}
    response = planning.save_domain_plan(case, "p1", "run1", "work", new_topics=[proposal])
    receipt = response["dup_candidates"][0]
    confirmed = {**proposal, "confirm_new": True,
                 "target_topic_id": receipt["target_topic_id"],
                 "proposal_sha256": receipt["proposal_sha256"]}
    result = planning.save_domain_plan(case, "p1", "run1", "work", new_topics=[confirmed])
    assert result["saved_plan_items"], result
    c = connect(case.db_path)
    title = c.execute("SELECT proposed_title FROM daily_nightly_plan_items WHERE id=?",
                      (result["saved_plan_items"][0],)).fetchone()[0]
    c.close()
    assert title != "租约", {"first_receipt": receipt, "saved_title": title}


def test_human_revision_invalidates_staged_artifact_and_settles_run(case, monkeypatch):
    """后台按旧版记忆生成摘要期间人工修改记忆 → 发布发现版本失效，应标 invalidated
    而非反复重试，运行能正常结算为 completed，新版记忆保留 pending。"""
    _first_digest(case)  # t1 已有基准摘要
    c = connect(case.db_path)
    _atomic(c, mid="m2", rev="r2")
    c.close()
    planning.inspect_domain(case, "p1", "run1", "work")
    plan = planning.save_domain_plan(
        case, "p1", "run1", "work",
        assign_to_existing=[{"topic_id": "t1", "atomic_ids": ["m2"]}],
    )
    iid = plan["saved_plan_items"][0]
    frozen = _refs(case, "m2")[0]
    monkeypatch.setattr(execution, "_model_verdicts",
                        lambda *a: [{**frozen, "verdict": "new"}])
    edits = []

    def generation(*args, **kwargs):
        # 生成摘要期间，用户通过真实修订入口修改了这条记忆。
        edits.append(atoms.revise_atomic_memory(
            case, "p1", "m2", content="用户人工更正后的新事实",
            expected_revision_id=frozen["revision_id"],
            expected_sha256=frozen["content_sha256"],
        ))
        return dict(body="仍使用旧事实生成的摘要", cited_atomic_ids=["m2"],
                    scope_desc="测试范围", new_aliases=[])

    monkeypatch.setattr(execution, "generate_digest_body", generation)
    execution.execute_step2(case, "p1", "run1")
    execution.execute_step2(case, "p1", "run1")
    nightly._settle_run(case, "p1", "run1")

    c = connect(case.db_path)
    state = dict(c.execute("SELECT status, attempts FROM daily_nightly_plan_items "
                           "WHERE id=?", (iid,)).fetchone())
    run = c.execute("SELECT status FROM daily_nightly_runs WHERE id='run1'").fetchone()[0]
    memory = dict(c.execute("SELECT current_revision_id, triage_status "
                            "FROM daily_atomic_memories WHERE id='m2'").fetchone())
    c.close()
    assert len(edits) == 1
    assert memory["current_revision_id"] != frozen["revision_id"]
    assert memory["triage_status"] == "pending"
    assert state["status"] == "invalidated", {"item": state, "run": run, "memory": memory}
    assert run == "completed"


# ── prompt_version 记录生成时提示词修订 ──────────────────────────


def test_prompt_version_records_generation_time_revision(case):
    from app.services import memory_prompts
    _plan_item(case)
    snapshot = memory_prompts.load(case, "nightly_digest")
    rs = _refs(case)
    execution.stage_artifact(case, "item1", body="当前结论：测试事实。", cited=["m1"],
                             scope_desc="范围", new_aliases=[],
                             verdicts=[{**rs[0], "verdict": "new", "basis": "测试事实",
                                        "conflict_kind": "correction"}],
                             prompt_revision=snapshot.revision)
    # 生成后修改提示词再恢复：发布仍记生成时版本，不是保存/回退后的版本。
    saved = memory_prompts.change(case, "nightly_digest", expected_revision=snapshot.revision,
                                  request_id="save-after-generate-0001", body="新写作要求。")
    memory_prompts.change(case, "nightly_digest", expected_revision=saved["revision"],
                          request_id="rollback-after-generate-0001", rollback=True)
    execution.publish_artifact(case, "item1", run_id="run1", persona_id="p1")
    c = connect(case.db_path)
    row = c.execute(
        "SELECT prompt_version FROM daily_topic_digest_revisions WHERE digest_id IN "
        "(SELECT id FROM daily_topic_digests WHERE topic_id='t1')").fetchone()
    c.close()
    assert row["prompt_version"] == snapshot.revision


def test_legacy_staged_artifact_publishes_with_old_marker(case):
    # 恢复旧产物（没有 prompt_revision 字段的暂存 JSON）沿用旧标识，旧行不回填。
    _plan_item(case)
    _stage(case)
    c = connect(case.db_path)
    staged = json.loads(c.execute(
        "SELECT staged_artifact_json FROM daily_nightly_plan_items WHERE id='item1'").fetchone()[0])
    staged.pop("prompt_revision", None)
    staged["sha256"] = execution.hashlib.sha256(staged["body"].encode()).hexdigest()
    c.execute("UPDATE daily_nightly_plan_items SET staged_artifact_json=? WHERE id='item1'",
              (json.dumps(staged, ensure_ascii=False),))
    c.close()
    execution.publish_artifact(case, "item1", run_id="run1", persona_id="p1")
    c = connect(case.db_path)
    row = c.execute(
        "SELECT prompt_version FROM daily_topic_digest_revisions WHERE digest_id IN "
        "(SELECT id FROM daily_topic_digests WHERE topic_id='t1')").fetchone()
    c.close()
    assert row["prompt_version"] == "nightly-v1"


@pytest.mark.parametrize("revision", [12345, "wrong-revision", None])
def test_staged_artifact_with_invalid_prompt_revision_is_rejected(case, revision):
    _plan_item(case)
    _stage(case)
    c = connect(case.db_path)
    staged = json.loads(c.execute(
        "SELECT staged_artifact_json FROM daily_nightly_plan_items WHERE id='item1'").fetchone()[0])
    if revision is None:
        del staged["prompt_revision"]
    else:
        staged["prompt_revision"] = revision
    c.execute("UPDATE daily_nightly_plan_items SET staged_artifact_json=? WHERE id='item1'",
              (json.dumps(staged, ensure_ascii=False),))
    c.close()
    with pytest.raises(execution.InvalidArtifact):
        execution.publish_artifact(case, "item1", run_id="run1", persona_id="p1")


def test_generate_digest_body_returns_prompt_revision(case, monkeypatch):
    from app import model_profiles
    from app.services import memory_prompts
    model_profiles.save_profile(case, "nightly_processing",
                                {"provider": "openai_compatible",
                                 "base_url": "https://provider.invalid/v1",
                                 "model": "test-model", "api_key": "test-key"})
    rs = _refs(case)
    payload = json.dumps({"body": "新摘要正文。", "cited_atomic_ids": ["m1"],
                          "scope_desc": "", "new_aliases": []})
    monkeypatch.setattr(execution, "_request", lambda *a, **k: payload)
    ref = {**rs[0], "content": "记忆内容", "event_date": None,
           "event_date_precision": None, "epistemic_status": "reported"}
    out = execution.generate_digest_body(case, "p1", "主题",
                                         atomic_refs=[ref], base_body="", verdicts=[])
    assert out["prompt_revision"] == memory_prompts.load(case, "nightly_digest").revision
