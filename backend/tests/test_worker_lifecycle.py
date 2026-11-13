"""Worker 生命周期补丁的测试：终态守卫、心跳续租、取消转发。

对应接线的三条前置（P0-3 / P0-4 / P0-5）：

- ``finish_job`` 不得把 ``needs_verification`` 改写成任何状态；
- 执行期间心跳要真能把租约往后推，否则多 Worker 时跑着的作业会被判"丢了"；
- 取消请求要能真的传到执行器，而不只是落在库里。

这些测试**不注册任何执行器**，``_REGISTRY`` 保持只有 ``null``。
需要"执行中"的场景一律直接构造线程类或打桩，不碰执行器注册表。
"""

from __future__ import annotations

import threading
import time

import pytest

from app.errors import Conflict
from app.services import jobs as jobs_svc
from worker.main import CancelWatch, Heartbeat, Worker


@pytest.fixture()
def queued_job(client, task, low_risk_proposal):
    """确认提案 → 得到一条 queued 作业。"""
    body = client.post(f"/api/proposals/{low_risk_proposal['id']}/confirm").json()
    return body["job"]


def _claim(settings, job_id: str, worker_id: str = "worker-test") -> dict:
    claimed = jobs_svc.claim_next_job(settings, worker_id)
    assert claimed is not None, "队列里应当有一条待领作业"
    assert claimed["id"] == job_id
    return claimed


# ── P0-5：终态守卫 ──────────────────────────────────────────────────────


def test_finish_job_refuses_to_overwrite_needs_verification(
    client, queued_job, settings
):
    """待核实不是终态，但也不能被 finish_job 改写——它只能由核实流程结案。"""
    claimed = _claim(settings, queued_job["id"])
    jobs_svc.finish_job(settings, queued_job["id"], "needs_verification", lease_token=claimed["lease_token"], summary="等她看")

    with pytest.raises(Conflict):
        jobs_svc.finish_job(settings, queued_job["id"], "succeeded", lease_token=claimed["lease_token"], summary="偷偷改成成功")

    # 抛错之后状态必须原封不动，且不能留下"成功"的痕迹
    jobs = jobs_svc.list_jobs(settings, queued_job["task_id"])
    current = jobs[0]
    assert current["status"] == "needs_verification"
    assert current["result_summary"] == "等她看"


def test_finish_job_refuses_even_same_status_again(client, queued_job, settings):
    """连"再写一次 needs_verification"也拒：否则摘要和 recovery_point 会被悄悄覆盖。"""
    claimed = _claim(settings, queued_job["id"])
    jobs_svc.finish_job(settings, queued_job["id"], "needs_verification", lease_token=claimed["lease_token"], summary="第一次")

    with pytest.raises(Conflict):
        jobs_svc.finish_job(settings, queued_job["id"], "needs_verification", lease_token=claimed["lease_token"], summary="第二次")


def test_finish_job_rejects_closed_lease(client, queued_job, settings):
    """关闭的租约拒绝重复收尾，已记录的结果保持不变。"""
    claimed = _claim(settings, queued_job["id"])
    first = jobs_svc.finish_job(settings, queued_job["id"], "not_implemented", lease_token=claimed["lease_token"], summary="未接入")
    with pytest.raises(Conflict):
        jobs_svc.finish_job(settings, queued_job["id"], "failed", lease_token=claimed["lease_token"], summary="想覆盖")

    assert first["status"] == "not_implemented"
    current = jobs_svc.list_jobs(settings, queued_job["task_id"])[0]
    assert current["status"] == "not_implemented"
    assert current["result_summary"] == "未接入"


# ── P0-3：心跳续租 ──────────────────────────────────────────────────────


def test_heartbeat_extends_lease(client, queued_job, settings):
    claimed = _claim(settings, queued_job["id"], "worker-hb")
    lease_before = claimed["lease_until"]

    # lease 传小值，让 interval = lease/3 落到秒内，测试才跑得动
    beat = Heartbeat(settings, queued_job["id"], "worker-hb", lease_seconds=0.9, lease_token=claimed["lease_token"])
    beat.start()
    try:
        time.sleep(1.2)
    finally:
        beat.stop()

    after = jobs_svc.list_jobs(settings, queued_job["task_id"])[0]
    assert after["lease_until"] > lease_before, "心跳没有把租约往后推"
    assert after["lease_owner"] == "worker-hb"


def test_heartbeat_failures_downgrade_to_needs_verification(
    client, queued_job, settings, monkeypatch
):
    """连续失败就认输：把作业降级，而不是继续假装自己还握着租约。"""
    claimed = _claim(settings, queued_job["id"], "worker-bad")

    def _boom(*_args, **_kwargs):
        raise RuntimeError("数据库连不上")

    monkeypatch.setattr(jobs_svc, "heartbeat", _boom)

    beat = Heartbeat(settings, queued_job["id"], "worker-bad", lease_seconds=0.6, max_failures=2, lease_token=claimed["lease_token"])
    beat.start()
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            status = jobs_svc.list_jobs(settings, queued_job["task_id"])[0]["status"]
            if status == "needs_verification":
                break
            time.sleep(0.1)
    finally:
        beat.stop()

    job = jobs_svc.list_jobs(settings, queued_job["task_id"])[0]
    assert job["status"] == "needs_verification"
    assert "心跳连续" in job["result_summary"]
    assert beat.lost_reason


# ── P0-4：取消转发 ──────────────────────────────────────────────────────


def test_cancel_watch_forwards_request_to_executor(client, queued_job, task, settings):
    _claim(settings, queued_job["id"], "worker-cancel")

    hit = threading.Event()
    calls: list[int] = []

    def _on_cancel() -> None:
        calls.append(1)
        hit.set()

    watch = CancelWatch(settings, queued_job["id"], _on_cancel, interval=0.1)
    watch.start()
    try:
        response = client.post(f"/api/tasks/{task['id']}/jobs/{queued_job['id']}/cancel")
        assert response.status_code == 200, response.text
        assert hit.wait(5), "取消请求没有转发到执行器"
    finally:
        watch.stop()

    assert watch.forwarded is True
    assert len(calls) == 1, "取消只该转发一次"


def test_cancel_watch_does_not_fire_without_request(client, queued_job, settings):
    _claim(settings, queued_job["id"], "worker-idle")

    hit = threading.Event()
    watch = CancelWatch(settings, queued_job["id"], hit.set, interval=0.1)
    watch.start()
    try:
        assert not hit.wait(0.6), "没有任何人请求取消，监视线程不该动"
    finally:
        watch.stop()


# ── 整体：NullExecutor 仍然不跑任何东西 ────────────────────────────────


def test_worker_still_marks_not_implemented(client, queued_job, task, settings):
    """接线前后这条断言都不许变：首版执行器仍然什么都不执行。"""
    worker = Worker(settings)
    assert worker.run_once() is True

    job = client.get(f"/api/tasks/{task['id']}/jobs").json()["jobs"][0]
    assert job["status"] == "not_implemented"
    assert "未接入执行器" in job["result_summary"]
