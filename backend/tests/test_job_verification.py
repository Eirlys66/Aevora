"""核实通道（P0b）的测试：``needs_verification`` 必须有出口。

这一批测的是四件事：

1. **有出口**：待核实的作业能被结案，且状态真的落到 ``jobs.status`` 上；
2. **入口收窄**：没跑过的终态（``not_implemented`` / 直接取消的 ``cancelled``）
   不能核实——否则会造出"成功"的假记录，而背后什么都没发生；
3. **留痕而非钉死**：改判是允许的，但每次追加一条不可改记录 + 一条事件；
4. **不改写执行器的陈述**：``result_summary`` 保持原样，人的结论进核实的 note。

全程不注册任何执行器，``_REGISTRY`` 仍只有 ``null``。
"""

from __future__ import annotations

import pytest

from app.services import jobs as jobs_svc

EVIDENCE = [{"kind": "artifact", "ref": "art_demo", "note": "产物已看过"}]


@pytest.fixture()
def queued_job(client, low_risk_proposal):
    body = client.post(f"/api/proposals/{low_risk_proposal['id']}/confirm").json()
    return body["job"]


@pytest.fixture()
def waiting_job(client, queued_job, settings):
    """把作业推到 needs_verification：领走 → 标记待核实。"""
    claimed = jobs_svc.claim_next_job(settings, "worker-verify")
    jobs_svc.finish_job(
        settings, queued_job["id"], "needs_verification", lease_token=claimed["lease_token"], summary="执行完毕，副作用待核实"
    )
    return queued_job


def _post(client, task_id: str, job_id: str, **payload):
    body = {"verdict": "ok", "note": "看过产物，符合预期", "evidence": EVIDENCE}
    body.update(payload)
    return client.post(f"/api/tasks/{task_id}/jobs/{job_id}/verifications", json=body)


def _job(client, task_id: str) -> dict:
    return client.get(f"/api/tasks/{task_id}/jobs").json()["jobs"][0]


# ── 正常出口 ───────────────────────────────────────────────────────────


def test_verify_ok_closes_job_as_succeeded(client, waiting_job, task):
    response = _post(client, task["id"], waiting_job["id"])
    assert response.status_code == 201, response.text

    body = response.json()
    assert body["job"]["status"] == "succeeded"
    assert body["verifications"] == 1
    assert body["revisions"] == 0

    record = body["verification"]
    assert record["verdict"] == "ok"
    assert record["from_status"] == "needs_verification"
    assert record["to_status"] == "succeeded"
    # 首版恒记 local-unverified：没有身份就写 owner，等于把结论提前写进事实字段
    assert record["verifier"] == "local-unverified"
    assert record["evidence"] == EVIDENCE


@pytest.mark.parametrize(
    ("verdict", "expected"),
    [("ok", "succeeded"), ("not_ok", "failed"), ("void", "cancelled")],
)
def test_three_verdicts_map_to_three_terminal_states(
    client, waiting_job, task, verdict, expected
):
    assert _post(client, task["id"], waiting_job["id"], verdict=verdict).status_code == 201
    assert _job(client, task["id"])["status"] == expected


def test_verification_does_not_overwrite_executor_summary(client, waiting_job, task):
    """执行器说"发生了什么"，核实者说"我认为如何"——两者不能互相覆盖。"""
    _post(client, task["id"], waiting_job["id"], note="我看过了，确实没问题")
    job = _job(client, task["id"])
    assert job["result_summary"] == "执行完毕，副作用待核实"


# ── 改判：留痕而不是钉死 ───────────────────────────────────────────────


def test_revision_appends_record_and_event(client, waiting_job, task):
    first = _post(client, task["id"], waiting_job["id"], verdict="ok")
    assert first.status_code == 201

    second = _post(
        client, task["id"], waiting_job["id"], verdict="not_ok", note="再看一遍，产物是坏的"
    )
    assert second.status_code == 201, second.text
    assert second.json()["job"]["status"] == "failed"
    assert second.json()["verifications"] == 2
    assert second.json()["revisions"] == 1

    listing = client.get(
        f"/api/tasks/{task['id']}/jobs/{waiting_job['id']}/verifications"
    ).json()
    assert listing["count"] == 2
    assert listing["revisions"] == 1
    # 两条记录都在，顺序是追加，不是覆盖
    assert [r["verdict"] for r in listing["verifications"]] == ["ok", "not_ok"]
    assert listing["verifications"][0]["id"] != listing["verifications"][1]["id"]
    # 改判那条的 from_status 是上一次核实产生的终态
    assert listing["verifications"][1]["from_status"] == "succeeded"

    events = client.get(f"/api/events?task_id={task['id']}&after=0&limit=200").json()["events"]
    types = [e["type"] for e in events]
    assert "job.verification_recorded" in types
    assert "job.verification_revised" in types
    revised = next(e for e in events if e["type"] == "job.verification_revised")
    assert revised["payload"]["revisions"] == 1
    assert revised["payload"]["to_status"] == "failed"


def test_revisions_counts_reversals_not_records(client, waiting_job, task):
    _post(client, task["id"], waiting_job["id"], verdict="ok")
    _post(client, task["id"], waiting_job["id"], verdict="not_ok")
    last = _post(client, task["id"], waiting_job["id"], verdict="ok", note="确认是我看错了")
    assert last.status_code == 201
    assert last.json()["verifications"] == 3
    assert last.json()["revisions"] == 2


# ── 入口收窄 ───────────────────────────────────────────────────────────


def test_job_that_never_ran_cannot_be_verified(client, queued_job, task, settings):
    """``not_implemented`` 是"压根没跑"，把它核实成成功就是造假记录。"""
    claimed = jobs_svc.claim_next_job(settings, "worker-null")
    jobs_svc.finish_job(settings, queued_job["id"], "not_implemented", lease_token=claimed["lease_token"], summary="未接入执行器")

    response = _post(client, task["id"], queued_job["id"])
    assert response.status_code == 409, response.text
    assert _job(client, task["id"])["status"] == "not_implemented"

    listing = client.get(
        f"/api/tasks/{task['id']}/jobs/{queued_job['id']}/verifications"
    ).json()
    assert listing["count"] == 0, "被拒的核实不许留下任何记录"


def test_cancelled_job_cannot_be_verified(client, queued_job, task):
    client.post(f"/api/tasks/{task['id']}/jobs/{queued_job['id']}/cancel")
    assert _job(client, task["id"])["status"] == "cancelled"

    assert _post(client, task["id"], queued_job["id"]).status_code == 409


def test_still_queued_job_cannot_be_verified(client, queued_job, task):
    assert _post(client, task["id"], queued_job["id"]).status_code == 409


# ── 输入校验 ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("note", ["", "   ", " 好 ", "a"])
def test_blank_note_rejected(client, waiting_job, task, note):
    response = _post(client, task["id"], waiting_job["id"], note=note)
    assert response.status_code == 422, response.text
    assert _job(client, task["id"])["status"] == "needs_verification"


def test_note_is_stripped_before_storing(client, waiting_job, task):
    body = _post(client, task["id"], waiting_job["id"], note="   确实没问题   ").json()
    assert body["verification"]["note"] == "确实没问题"


@pytest.mark.parametrize("evidence", [[], [{}], [{"kind": "  "}]])
def test_evidence_required(client, waiting_job, task, evidence):
    response = _post(client, task["id"], waiting_job["id"], evidence=evidence)
    assert response.status_code == 422, response.text
    assert _job(client, task["id"])["status"] == "needs_verification"


def test_unknown_verdict_rejected(client, waiting_job, task):
    assert _post(client, task["id"], waiting_job["id"], verdict="maybe").status_code == 422


def test_job_must_belong_to_task(client, waiting_job, project):
    other = client.post(
        f"/api/projects/{project['id']}/tasks",
        json={"title": "另一个任务", "goal": "x", "done_criteria": "y"},
    ).json()
    response = _post(client, other["id"], waiting_job["id"])
    assert response.status_code == 409, response.text


def test_unknown_job_is_404(client, task):
    assert _post(client, task["id"], "job_doesnotexist").status_code == 404


# ── 记录只可追加 ───────────────────────────────────────────────────────


@pytest.mark.parametrize("method", ["PUT", "DELETE", "PATCH"])
def test_verification_records_cannot_be_modified(client, waiting_job, task, method):
    """没有改写/删除的路径：核实是审计记录，不是可编辑的便签。"""
    url = f"/api/tasks/{task['id']}/jobs/{waiting_job['id']}/verifications"
    response = client.request(method, url, json={"verdict": "ok"})
    assert response.status_code in {405, 404}, response.status_code
