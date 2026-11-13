"""默认同意与「每日首次确认」测试。

对应设计文档 §8「授权交互」的最后一条：
勾选状态下发消息时每个自然日首次弹窗，取消则不发送。

2026-10-21 修订两条：
1. 每日确认是**全局**的——整个 Aevora 每天一次，不是每个任务各一次；
2. 公共消息接口只接受 ``user``，否则传 ``role="assistant"`` 就能绕过确认。
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from app.clock import local_today, utcnow
from app.config import get_settings
from app.db import connect, tx
from app.errors import InvalidRequest
from app.services import messages as messages_svc


def grant(client, proposal_id: str) -> dict:
    response = client.post(f"/api/proposals/{proposal_id}/default-consent")
    assert response.status_code == 200, response.text
    return response.json()


def test_default_consent_only_covers_low_risk(client, task):
    proposal = client.post(
        f"/api/tasks/{task['id']}/proposals",
        json={
            "goal": "混合能力",
            "capabilities": ["read_project_files", "delete_files"],
            "done_criteria": "x",
        },
    ).json()

    result = grant(client, proposal["id"])
    assert result["covered_capabilities"] == ["read_project_files"]
    assert result["excluded_high_risk"] == ["delete_files"]
    assert result["authorization"]["kind"] == "default_consent"
    assert result["authorization"]["capabilities"] == ["read_project_files"]


def test_default_consent_requires_low_risk_capability(client, task):
    proposal = client.post(
        f"/api/tasks/{task['id']}/proposals",
        json={"goal": "只有高风险", "capabilities": ["delete_files"]},
    ).json()
    response = client.post(f"/api/proposals/{proposal['id']}/default-consent")
    assert response.status_code == 422, response.text


def test_daily_ack_blocks_first_message_then_allows(client, task, low_risk_proposal):
    consent = grant(client, low_risk_proposal["id"])["authorization"]

    # 第一次：不带确认凭据 → 409，且**消息不落库**
    first = client.post(
        f"/api/tasks/{task['id']}/messages",
        json={"content": "按默认同意继续", "role": "user"},
    )
    assert first.status_code == 409, first.text
    body = first.json()
    assert body["error"]["code"] == "daily_ack_required"
    assert body["error"]["detail"]["authorization_id"] == consent["id"]
    assert body["error"]["detail"]["prompt"] == "当前已勾选默认同意授权，是否继续？"

    messages = client.get(f"/api/tasks/{task['id']}/messages").json()["messages"]
    assert messages == [], "取消/未确认时不能留下消息"

    # 带上确认凭据 → 发送成功
    second = client.post(
        f"/api/tasks/{task['id']}/messages",
        json={
            "content": "按默认同意继续",
            "role": "user",
            "daily_ack_authorization_id": consent["id"],
        },
    )
    assert second.status_code == 201, second.text
    assert second.json()["daily_ack_auth"] == consent["id"]

    # 当日第二条：不再提示
    third = client.post(
        f"/api/tasks/{task['id']}/messages",
        json={"content": "继续下一步", "role": "user"},
    )
    assert third.status_code == 201, third.text
    assert third.json()["daily_ack_auth"] is None


def test_daily_ack_rejects_wrong_authorization(client, task, low_risk_proposal):
    grant(client, low_risk_proposal["id"])
    response = client.post(
        f"/api/tasks/{task['id']}/messages",
        json={
            "content": "拿错凭据",
            "role": "user",
            "daily_ack_authorization_id": "auth_not_the_current_one",
        },
    )
    assert response.status_code == 403, response.text


def test_daily_ack_reappears_on_next_day(client, task, low_risk_proposal):
    consent = grant(client, low_risk_proposal["id"])["authorization"]
    client.post(
        f"/api/tasks/{task['id']}/messages",
        json={
            "content": "今天第一条",
            "role": "user",
            "daily_ack_authorization_id": consent["id"],
        },
    )

    # 把全局确认记录挪到昨天，模拟跨自然日
    settings = get_settings()
    yesterday = (local_today(settings.owner_timezone) - timedelta(days=1)).isoformat()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute("UPDATE daily_acks SET day = ?", (yesterday,))
    finally:
        conn.close()

    response = client.post(
        f"/api/tasks/{task['id']}/messages",
        json={"content": "第二天第一条", "role": "user"},
    )
    assert response.status_code == 409, response.text
    assert response.json()["error"]["detail"]["day"] == local_today(
        settings.owner_timezone
    ).isoformat()


def test_daily_ack_is_global_across_tasks(client, project, task, low_risk_proposal):
    """核心回归（2026-10-21）：同一天里换个任务不能再弹一次。

    原实现把确认记在任务级授权行上，于是 A 任务确认完，B 任务当天照样 409。
    """
    consent_a = grant(client, low_risk_proposal["id"])["authorization"]

    first = client.post(
        f"/api/tasks/{task['id']}/messages",
        json={"content": "任务 A 第一条", "role": "user"},
    )
    assert first.status_code == 409, first.text

    confirmed = client.post(
        f"/api/tasks/{task['id']}/messages",
        json={
            "content": "任务 A 第一条",
            "role": "user",
            "daily_ack_authorization_id": consent_a["id"],
        },
    )
    assert confirmed.status_code == 201, confirmed.text

    # 同项目下第二个任务，各自有独立的默认同意
    task_b = client.post(
        f"/api/projects/{project['id']}/tasks", json={"title": "第二个任务"}
    ).json()
    proposal_b = client.post(
        f"/api/tasks/{task_b['id']}/proposals",
        json={"goal": "任务 B 的方案", "capabilities": ["read_project_files"]},
    ).json()
    consent_b = grant(client, proposal_b["id"])["authorization"]

    # 任务 B 当天第一条：**不再弹**，直接落库
    msg_b = client.post(
        f"/api/tasks/{task_b['id']}/messages",
        json={"content": "任务 B 第一条", "role": "user"},
    )
    assert msg_b.status_code == 201, msg_b.text
    assert msg_b.json()["daily_ack_auth"] is None

    # 即使带着 B 的凭据（前端重放），也仍然只是普通发送，不会重复记录
    again = client.post(
        f"/api/tasks/{task_b['id']}/messages",
        json={
            "content": "任务 B 第二条",
            "role": "user",
            "daily_ack_authorization_id": consent_b["id"],
        },
    )
    assert again.status_code == 201, again.text
    assert again.json()["daily_ack_auth"] is None


def test_daily_ack_recorded_once_per_day(client, task, low_risk_proposal):
    """同一天多次确认只留一行记录、只记一条事件。"""
    consent = grant(client, low_risk_proposal["id"])["authorization"]
    for text in ("第一条", "第二条"):
        response = client.post(
            f"/api/tasks/{task['id']}/messages",
            json={
                "content": text,
                "role": "user",
                "daily_ack_authorization_id": consent["id"],
            },
        )
        assert response.status_code == 201, response.text

    settings = get_settings()
    conn = connect(settings.db_path)
    try:
        rows = conn.execute("SELECT COUNT(*) AS c FROM daily_acks").fetchone()["c"]
        events = conn.execute(
            "SELECT COUNT(*) AS c FROM events WHERE type = 'authorization.default_consent_daily_ack'"
        ).fetchone()["c"]
    finally:
        conn.close()
    assert rows == 1, "每日确认是全局状态，一天只能有一行"
    assert events == 1, "重复确认不应重复记事件"


def test_public_api_rejects_non_user_roles(client, task, low_risk_proposal):
    """首版无鉴权，客户端不能自选角色绕过每日确认。"""
    grant(client, low_risk_proposal["id"])

    for role in ("assistant", "system"):
        response = client.post(
            f"/api/tasks/{task['id']}/messages",
            json={"content": "试图以别的角色跳过确认", "role": role},
        )
        assert response.status_code == 422, (role, response.text)

    messages = client.get(f"/api/tasks/{task['id']}/messages").json()["messages"]
    assert messages == [], "被拒绝的请求不能留下任何消息"

    # 用户消息仍然要走每日确认——说明角色确实绕不过去
    still_blocked = client.post(
        f"/api/tasks/{task['id']}/messages",
        json={"content": "正常用户发言", "role": "user"},
    )
    assert still_blocked.status_code == 409, still_blocked.text


def test_internal_message_writes_without_consuming_daily_ack(
    client, settings, task, low_risk_proposal
):
    """服务端内部写 assistant/system 消息，不触发也不消耗每日确认。"""
    grant(client, low_risk_proposal["id"])

    for role in ("assistant", "system"):
        msg = messages_svc.create_internal_message(
            settings, task["id"], role=role, content=f"{role} 的内部消息"
        )
        assert msg["role"] == role
        assert msg["daily_ack_auth"] is None

    # 内部消息没有替用户"确认"过，用户发言依然要 409
    blocked = client.post(
        f"/api/tasks/{task['id']}/messages",
        json={"content": "用户第一条", "role": "user"},
    )
    assert blocked.status_code == 409, blocked.text


def test_internal_message_rejects_user_role(settings, task):
    with pytest.raises(InvalidRequest):
        messages_svc.create_internal_message(
            settings, task["id"], role="user", content="不该走内部通道"
        )


def test_new_proposal_invalidates_default_consent(client, task, low_risk_proposal):
    grant(client, low_risk_proposal["id"])

    second = client.post(
        f"/api/tasks/{task['id']}/proposals",
        json={"goal": "范围变了", "capabilities": ["read_project_files"]},
    ).json()

    detail = client.get(f"/api/tasks/{task['id']}").json()
    assert detail["default_consent"] is None, "换版后旧默认同意必须失效"

    ok = client.post(
        f"/api/tasks/{task['id']}/messages",
        json={"content": "换版后应该不用再确认", "role": "user"},
    )
    assert ok.status_code == 201, ok.text
    assert second["version"] == 2


def test_manual_revoke_default_consent(client, task, low_risk_proposal):
    consent = grant(client, low_risk_proposal["id"])["authorization"]
    response = client.delete(f"/api/authorizations/{consent['id']}")
    assert response.status_code == 200
    assert response.json()["is_active"] is False

    # 撤销后发消息不再触发每日确认
    sent = client.post(
        f"/api/tasks/{task['id']}/messages",
        json={"content": "撤销后直接发", "role": "user"},
    )
    assert sent.status_code == 201, sent.text
    assert sent.json()["daily_ack_auth"] is None


def test_utc_now_is_aware():
    assert utcnow().tzinfo is not None
