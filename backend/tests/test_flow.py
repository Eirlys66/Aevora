"""核心链路测试：讨论 ≠ 执行、确认是原子的、换版即失效、高风险拒绝。"""

from __future__ import annotations

from app.config import get_settings
from worker.main import Worker


def test_project_and_task_start_in_discussion(client, project, task):
    assert project["work_root"].endswith("/projects/demo")
    assert task["phase"] == "discussion"
    assert task["current_proposal_id"] is None

    detail = client.get(f"/api/tasks/{task['id']}").json()
    assert detail["proposals"] == []
    assert detail["latest_job"] is None


def test_discussion_message_does_not_create_job(client, task):
    response = client.post(
        f"/api/tasks/{task['id']}/messages",
        json={"content": "先讨论一下要做啥", "role": "user"},
    )
    assert response.status_code == 201, response.text

    detail = client.get(f"/api/tasks/{task['id']}").json()
    assert detail["phase"] == "discussion"
    assert detail["latest_job"] is None


def test_confirm_creates_authorization_and_job_atomically(client, task, low_risk_proposal):
    response = client.post(f"/api/proposals/{low_risk_proposal['id']}/confirm")
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["authorization"]["kind"] == "proposal_confirm"
    assert body["authorization"]["proposal_version"] == 1
    assert body["job"]["status"] == "queued"
    assert body["job"]["executor"] == "null"
    assert body["idempotent_replay"] is False

    detail = client.get(f"/api/tasks/{task['id']}").json()
    assert detail["phase"] == "authorized"
    assert detail["latest_job"]["id"] == body["job"]["id"]


def test_confirm_is_idempotent(client, low_risk_proposal):
    first = client.post(f"/api/proposals/{low_risk_proposal['id']}/confirm").json()
    second = client.post(f"/api/proposals/{low_risk_proposal['id']}/confirm").json()

    assert second["idempotent_replay"] is True
    assert second["job"]["id"] == first["job"]["id"]


def test_unknown_capability_rejected(client, task):
    response = client.post(
        f"/api/tasks/{task['id']}/proposals",
        json={"goal": "x", "capabilities": ["do_whatever_i_want"]},
    )
    assert response.status_code == 422, response.text


def test_high_risk_capability_cannot_be_confirmed(client, task):
    proposal = client.post(
        f"/api/tasks/{task['id']}/proposals",
        json={
            "goal": "删除目录",
            "capabilities": ["delete_files"],
            "done_criteria": "目录没了",
        },
    ).json()

    response = client.post(f"/api/proposals/{proposal['id']}/confirm")
    assert response.status_code == 403, response.text

    detail = client.get(f"/api/tasks/{task['id']}").json()
    assert detail["phase"] == "proposal"
    assert detail["latest_job"] is None


def test_new_proposal_supersedes_old_one(client, task, low_risk_proposal):
    second = client.post(
        f"/api/tasks/{task['id']}/proposals",
        json={
            "goal": "换个做法",
            "capabilities": ["read_project_files"],
            "done_criteria": "只读检查完成",
        },
    )
    assert second.status_code == 201, second.text
    assert second.json()["version"] == 2

    detail = client.get(f"/api/tasks/{task['id']}").json()
    versions = {p["version"]: p["status"] for p in detail["proposals"]}
    assert versions == {1: "superseded", 2: "pending"}
    assert detail["current_proposal_id"] == second.json()["id"]


def test_new_proposal_blocked_while_job_active(client, task, low_risk_proposal):
    client.post(f"/api/proposals/{low_risk_proposal['id']}/confirm")
    response = client.post(
        f"/api/tasks/{task['id']}/proposals",
        json={"goal": "趁作业没跑完改方案", "capabilities": ["read_project_files"]},
    )
    assert response.status_code == 409, response.text


def test_cancel_then_new_proposal_invalidates_old_authorization(
    client, task, low_risk_proposal
):
    confirmed = client.post(f"/api/proposals/{low_risk_proposal['id']}/confirm").json()
    job_id = confirmed["job"]["id"]

    cancel = client.post(f"/api/tasks/{task['id']}/jobs/{job_id}/cancel")
    assert cancel.status_code == 200
    assert cancel.json()["status"] == "cancelled"

    second = client.post(
        f"/api/tasks/{task['id']}/proposals",
        json={"goal": "换方案重来", "capabilities": ["read_project_files"]},
    )
    assert second.status_code == 201, second.text

    auths = client.get(f"/api/tasks/{task['id']}/authorizations").json()["authorizations"]
    old = next(a for a in auths if a["proposal_version"] == 1)
    assert old["invalidated_reason"] == "proposal_superseded_by_v2"
    assert old["is_active"] is False


def test_worker_marks_job_not_implemented_without_running_code(
    client, task, low_risk_proposal
):
    """首版最重要的断言：作业会被领走，但**不会**执行任何东西。"""
    client.post(f"/api/proposals/{low_risk_proposal['id']}/confirm")

    settings = get_settings()
    worker = Worker(settings)
    assert worker.run_once() is True

    job = client.get(f"/api/tasks/{task['id']}/jobs").json()["jobs"][0]
    assert job["status"] == "not_implemented"
    assert job["attempt"] == 1
    assert "未接入执行器" in job["result_summary"]

    # 项目目录里不该出现任何新文件——执行器没有跑
    project_root = settings.projects_dir / "demo"
    assert list(project_root.rglob("*")) == []


def test_events_are_ordered_and_cursor_readable(client, task, low_risk_proposal):
    client.post(f"/api/proposals/{low_risk_proposal['id']}/confirm")

    page1 = client.get(f"/api/events?task_id={task['id']}&after=0&limit=3").json()
    assert len(page1["events"]) == 3
    seqs = [e["seq"] for e in page1["events"]]
    assert seqs == sorted(seqs)

    cursor = page1["next_cursor"]
    page2 = client.get(f"/api/events?task_id={task['id']}&after={cursor}&limit=100").json()
    assert all(e["seq"] > cursor for e in page2["events"])

    types = {e["type"] for e in page1["events"] + page2["events"]}
    assert "task.created" in types
    assert "job.enqueued" in types
    assert "proposal.confirmed" in types
