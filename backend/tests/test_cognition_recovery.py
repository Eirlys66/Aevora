"""认知整理故障回归：隔离数据库与真实文件存储。"""
import pytest
from app.db import connect
from app.errors import Conflict, InvalidRequest, ServiceUnavailable
from app.services import daily_cognition_review as review
from app.services import daily_cognition_planner as planner
from app.services import daily_self_awareness as awareness
from app.services import daily_memory_store
from test_cognition_review import _persona, _t3, _state, _profile, _enabled, _fake_model


def batch(client, settings, count=2):
    persona = _persona(client)["id"]
    entries = [_t3(settings, persona, f"认知{i}", "我当前的理解", f"recovery-test-{i}") for i in range(count)]
    return persona, entries, review.open_batch(settings, persona)


def plan(settings, opened, decisions):
    return review.record_plan(settings, opened["run_id"], opened["token"], decisions)


def apply(settings, opened, contents=None):
    return review.apply_batch(settings, opened["run_id"], opened["token"], contents)


def keep(entries):
    return [{"t3_id": e["id"], "action": "keep"} for e in entries]


def test_four_member_merge_and_result_links(client, settings):
    persona, entries, opened = batch(client, settings, 4)
    plan(settings, opened, [{"t3_id": e["id"], "action": "merge", "target_t3_id": entries[(i+1)%4]["id"]} for i,e in enumerate(entries)])
    apply(settings, opened, {review._merge_key([e["id"] for e in entries]): {"title": "合并认识", "body": "我综合后的理解"}})
    products = {item["result_id"] for item in review.latest_review(settings, persona)["items"]}
    assert len(products) == 1 and None not in products
    product = products.pop()
    assert awareness.read_self_awareness(settings, product)["status"] == "active"
    assert all(row["resolved_into"] == product for key,row in _state(settings, persona).items() if key != product)


@pytest.mark.parametrize("action", ["promote", "merge"])
def test_storage_failure_rolls_back_products_and_retry_succeeds(client, settings, monkeypatch, action):
    persona, entries, opened = batch(client, settings, 4 if action == "merge" else 2)
    if action == "promote":
        decisions = [{"t3_id": e["id"], "action": "promote"} for e in entries]
        contents = {f"promote:{e['id']}": {"title": "核心认识", "body": "我的核心理解"} for e in entries}
    else:
        decisions = [{"t3_id": e["id"], "action": "merge", "target_t3_id": entries[i ^ 1]["id"]} for i,e in enumerate(entries)]
        contents = {review._merge_key([e["id"] for e in entries[i:i+2]]): {"title": "合并认识", "body": "我的合并理解"} for i in (0, 2)}
    plan(settings, opened, decisions)
    real = daily_memory_store._atomic_write
    calls = []
    def fail_second(*args, **kwargs):
        calls.append(1)
        conn = connect(settings.db_path)
        try:
            # A second writer can acquire the lock while file work happens.
            conn.execute('PRAGMA busy_timeout=0')
            conn.execute('BEGIN IMMEDIATE')
            assert conn.execute("SELECT COUNT(*) FROM daily_core_memories").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM daily_self_awareness").fetchone()[0] == len(entries)
        finally:
            conn.rollback()
            conn.close()
        if len(calls) == 2:
            raise OSError("injected write failure")
        return real(*args, **kwargs)
    monkeypatch.setattr(daily_memory_store, "_atomic_write", fail_second)
    with pytest.raises(OSError, match="injected"):
        apply(settings, opened, contents)
    conn = connect(settings.db_path)
    try:
        for table in ("daily_core_memories", "daily_core_memory_events", "daily_core_residency_state"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM daily_self_awareness").fetchone()[0] == len(entries)
    finally:
        conn.close()
    assert all(row["status"] == "active" for row in _state(settings, persona).values())
    monkeypatch.setattr(daily_memory_store, "_atomic_write", real)
    apply(settings, opened, contents)
    review.close_batch(settings, opened["run_id"], opened["token"])
    assert all(item["result_id"] for item in review.latest_review(settings, persona)["items"])


def test_expired_applied_recovers_once_across_month(client, settings):
    persona, entries, opened = batch(client, settings, 1)
    plan(settings, opened, keep(entries))
    apply(settings, opened)
    conn = connect(settings.db_path)
    try:
        conn.execute("UPDATE daily_cognition_review_runs SET lease_expires_at='2000-01-01T00:00:00Z' WHERE id=?", (opened["run_id"],))
    finally:
        conn.close()
    result = review.open_batch(settings, persona, now="2099-01-02T00:00:00Z")
    assert result["status"] != "batch_pending"
    assert _state(settings, persona)[entries[0]["id"]]["review_miss_count"] == 1
    review.close_batch(settings, opened["run_id"], opened["token"])
    assert _state(settings, persona)[entries[0]["id"]]["review_miss_count"] == 1
    with pytest.raises(Conflict):
        review.abort_batch(settings, opened["run_id"], opened["token"], "cannot abort published actions")


@pytest.mark.parametrize("when", ["before_plan", "before_apply"])
def test_revision_change_rejects_stale_plan(client, settings, when):
    persona, entries, opened = batch(client, settings, 1)
    decision = [{"t3_id": entries[0]["id"], "action": "sink"}]
    if when == "before_apply":
        plan(settings, opened, decision)
    awareness.revise_self_awareness(settings, entries[0]["id"], persona, "更新后的认识", "我修正后的理解",  "recovery-revise-001", entries[0]["revision_id"])
    with pytest.raises(Conflict, match="已变化"):
        if when == "before_apply":
            apply(settings, opened)
        else:
            plan(settings, opened, decision)
    assert _state(settings, persona)[entries[0]["id"]]["status"] == "active"


def test_legacy_plan_without_snapshot_is_rejected(client, settings):
    persona, entries, opened = batch(client, settings, 1)
    plan(settings, opened, keep(entries))
    conn = connect(settings.db_path)
    try:
        conn.execute("UPDATE daily_cognition_review_runs SET summary='{}' WHERE id=?", (opened["run_id"],))
    finally:
        conn.close()
    with pytest.raises(Conflict, match="版本快照"):
        apply(settings, opened)


def test_executor_rejects_incomplete_plan_but_planner_fills_it(client, settings, monkeypatch):
    """执行层不收漏行的动作表；模型漏掉的条目由规划层补成「保留不动」。"""
    persona, entries, opened = batch(client, settings)
    decisions = keep(entries[:1])
    with pytest.raises(InvalidRequest, match="遗漏"):
        plan(settings, opened, decisions)
    assert all(row["review_miss_count"] == 0 for row in _state(settings, persona).values()), \
        "执行层拒收时不动任何计数"

    _profile(settings)
    _fake_model(monkeypatch, decisions)
    planned = planner.plan_batch(settings, opened["run_id"], opened["token"])
    assert planned["planned"] == len(entries)
    assert planned["by_action"] == {"keep": len(entries)}, "漏掉的那条按保留不动补齐"


def test_worker_leaves_applied_batch_for_recovery(client, settings, monkeypatch):
    persona = _persona(client)["id"]
    entry = _t3(settings, persona, "保留认识", "我的理解", "worker-recovery-001")
    _profile(settings)
    _fake_model(monkeypatch, None)
    real = review.close_batch
    def interrupted(*args, **kwargs):
        raise OSError("interrupted before close")
    monkeypatch.setattr(review, "close_batch", interrupted)
    result = planner.run_round(_enabled(settings), persona)
    assert result["aborted"] == 0
    assert result["rounds"][0]["batches"][0]["status"] == "applied"
    monkeypatch.setattr(review, "close_batch", real)
    result = planner.run_round(_enabled(settings), persona)
    assert result["aborted"] == 0
    assert review.latest_review(settings, persona)["run"]["status"] == "done"
    assert _state(settings, persona)[entry["id"]]["review_miss_count"] == 1


def test_revision_between_apply_and_close_cannot_be_demoted(client, settings):
    persona, entries, opened = batch(client, settings, 1)
    plan(settings, opened, keep(entries))
    apply(settings, opened)
    conn = connect(settings.db_path)
    try:
        conn.execute("UPDATE daily_self_awareness SET review_miss_count=1 WHERE id=?", (entries[0]["id"],))
    finally:
        conn.close()
    awareness.revise_self_awareness(settings, entries[0]["id"], persona, "更新后的认识",
                                   "我新的理解",  "after-apply-revision", entries[0]["revision_id"])
    review.close_batch(settings, opened["run_id"], opened["token"])
    row = _state(settings, persona)[entries[0]["id"]]
    assert row["status"] == "active" and row["review_miss_count"] == 1


@pytest.fixture(autouse=True)
def no_retired_schema(client, settings):
    from cleanup_fixtures import without_legacy_tables
    without_legacy_tables(settings)
