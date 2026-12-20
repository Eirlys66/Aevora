"""Tests for self-wakeup scheduling, quotas (once=1, daily=2, weekly=3), isolation and tool dispatch."""
from datetime import datetime, timezone
import json

import pytest

from app.clock import utcnow_iso
from app.db import connect, tx
from app.errors import Conflict, InvalidRequest, NotFound
from app.services import (
    daily_autonomy_todos as todos,
    daily_autonomy_wakeups as wakeups,
    daily_tool_definitions,
    daily_tool_dispatch,
)


def _seed(client, settings):
    p1 = client.post("/api/daily/personas", json={"label": "人格A", "ai_persona": "A"}).json()["id"]
    p2 = client.post("/api/daily/personas", json={"label": "人格B", "ai_persona": "B"}).json()["id"]
    c1 = client.post("/api/daily/conversations", json={"persona_id": p1, "title": "会话A"}).json()["id"]
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_turns (id,conversation_id,idempotency_key,request_digest,status,attempt_count,seq,user_message_id,assistant_message_id,created_at,updated_at) "
                "VALUES ('turn_w1',?,'k_w1','d_w1','completed',1,1,'msg_w1',NULL,?,?)",
                (c1, now, now),
            )
            conn.execute(
                "INSERT INTO daily_source_messages (id,conversation_id,turn_id,content,created_at) VALUES ('msg_w1',?,'turn_w1','hi',?)",
                (c1, now),
            )
    finally:
        conn.close()
    return p1, p2, c1, "turn_w1"


def _events(settings, conversation_id):
    conn = connect(settings.db_path)
    try:
        rows = conn.execute(
            "SELECT turn_id,type,payload FROM daily_events WHERE conversation_id=? ORDER BY seq",
            (conversation_id,),
        ).fetchall()
        return [{"turn_id": r["turn_id"], "type": r["type"], "payload": json.loads(r["payload"])} for r in rows]
    finally:
        conn.close()


def test_once_quota_cancel_reschedule_and_after_triggered(client, settings):
    p1, p2, c1, t1 = _seed(client, settings)
    fixed_now = datetime(2026, 12, 6, 10, 0, 0, tzinfo=timezone.utc)

    w1 = wakeups.schedule_self_wakeup(
        settings, p1, reason="两小时后看看书评", repeat_kind="once",
        delay_minutes=120, conversation_id=c1, turn_id=t1, now=fixed_now,
    )
    assert w1["status"] == "scheduled"
    assert w1["next_wake_at"] == "2026-12-06T12:00:00Z"

    # Cannot schedule a second 'once' while one is still scheduled
    with pytest.raises(Conflict, match="单次自唤醒"):
        wakeups.schedule_self_wakeup(
            settings, p1, reason="再定一个单次", repeat_kind="once",
            delay_minutes=30, conversation_id=c1, turn_id=t1, now=fixed_now,
        )

    # Persona B is isolated and can still schedule its own 'once'
    w_p2 = wakeups.schedule_self_wakeup(
        settings, p2, reason="B自己的单次", repeat_kind="once",
        delay_minutes=60, now=fixed_now,
    )
    assert w_p2["persona_id"] == p2
    with pytest.raises(NotFound):
        wakeups.cancel_self_wakeup(settings, p2, w1["id"])

    # Cancel first, then reschedule
    cancelled = wakeups.cancel_self_wakeup(settings, p1, w1["id"], conversation_id=c1, turn_id=t1)
    assert cancelled["status"] == "cancelled"
    cancelled_again = wakeups.cancel_self_wakeup(settings, p1, w1["id"], conversation_id=c1, turn_id=t1)
    assert cancelled_again["already_cancelled"] is True

    w2 = wakeups.schedule_self_wakeup(
        settings, p1, reason="改到三小时后", repeat_kind="once",
        delay_minutes=180, conversation_id=c1, turn_id=t1, now=fixed_now,
    )
    assert w2["status"] == "scheduled"

    # Simulate Phase 2 scheduler marking w2 as triggered -> now persona can schedule next 'once'
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute("UPDATE daily_self_wakeups SET status='triggered' WHERE id=?", (w2["id"],))
    finally:
        conn.close()

    w3 = wakeups.schedule_self_wakeup(
        settings, p1, reason="醒来后预约下一次", repeat_kind="once",
        delay_minutes=60, conversation_id=c1, turn_id=t1, now=fixed_now,
    )
    assert w3["status"] == "scheduled"

    ev_types = [e["type"] for e in _events(settings, c1) if e["type"].startswith("daily.autonomy.")]
    assert ev_types == [
        "daily.autonomy.wakeup_scheduled",
        "daily.autonomy.wakeup_cancelled",
        "daily.autonomy.wakeup_scheduled",
        "daily.autonomy.wakeup_scheduled",
    ]


def test_daily_and_weekly_quotas_and_next_time_calculation(client, settings):
    p1, _, c1, t1 = _seed(client, settings)
    fixed_now = datetime(2026, 12, 6, 10, 0, 0, tzinfo=timezone.utc)  # Sunday

    # Daily max = 2
    d1 = wakeups.schedule_self_wakeup(settings, p1, reason="早起看清单", repeat_kind="daily", local_time="08:30", now=fixed_now)
    d2 = wakeups.schedule_self_wakeup(settings, p1, reason="晚上复盘", repeat_kind="daily", local_time="21:00", now=fixed_now)
    assert d1["repeat_kind"] == "daily" and d2["local_time"] == "21:00"
    with pytest.raises(Conflict, match="每天自唤醒最多同时保留 2 条"):
        wakeups.schedule_self_wakeup(settings, p1, reason="第三条每天", repeat_kind="daily", local_time="15:00", now=fixed_now)

    # Weekly max = 3
    for wd, tm, rsn in [(0, "09:00", "周一"), (3, "14:00", "周四"), (6, "20:00", "周日")]:
        w = wakeups.schedule_self_wakeup(settings, p1, reason=rsn, repeat_kind="weekly", weekday=wd, local_time=tm, now=fixed_now)
        assert w["weekday"] == wd
    with pytest.raises(Conflict, match="每周自唤醒最多同时保留 3 条"):
        wakeups.schedule_self_wakeup(settings, p1, reason="第四条每周", repeat_kind="weekly", weekday=2, local_time="10:00", now=fixed_now)

    # Weekly & daily do not block 'once'
    o1 = wakeups.schedule_self_wakeup(settings, p1, reason="临时单次", repeat_kind="once", delay_minutes=45, now=fixed_now)
    assert o1["status"] == "scheduled"
    assert wakeups.list_self_wakeups(settings, p1)["total"] == 6


def test_wakeup_todo_link_isolation_idempotency_and_tool_dispatch(client, settings):
    p1, p2, c1, t1 = _seed(client, settings)
    todo_p1 = todos.create_todo(settings, p1, title="写读书笔记", conversation_id=c1, turn_id=t1)
    todo_p2 = todos.create_todo(settings, p2, title="别人家的待办")

    # Cannot link another persona's todo
    with pytest.raises(NotFound):
        wakeups.schedule_self_wakeup(settings, p1, reason="越权关联", repeat_kind="once", delay_minutes=30, todo_id=todo_p2["id"])

    # Invalid past wake_at rejected
    with pytest.raises(InvalidRequest, match="晚于当前时间"):
        wakeups.schedule_self_wakeup(settings, p1, reason="过去时间", repeat_kind="once", wake_at="2020-01-01T00:00:00Z")

    # Tool dispatch end-to-end + same-turn idempotency
    catalog = daily_tool_definitions.builtin_catalog(settings)
    assert {"schedule_self_wakeup", "list_self_wakeups", "cancel_self_wakeup"} <= set(catalog.keys())

    r1 = daily_tool_dispatch._execute_memory_tool(
        settings, p1, t1, 1, "schedule_self_wakeup",
        {"repeat_kind": "once", "delay_minutes": 90, "reason": "继续写读书笔记", "todo_id": todo_p1["id"]},
        set(), {"used": 0}, conversation_id=c1,
    )
    r2 = daily_tool_dispatch._execute_memory_tool(
        settings, p1, t1, 2, "schedule_self_wakeup",
        {"repeat_kind": "once", "delay_minutes": 90, "reason": "继续写读书笔记", "todo_id": todo_p1["id"]},
        set(), {"used": 0}, conversation_id=c1,
    )
    assert r1["id"] == r2["id"] and r2["already_saved"] is True

    listed = daily_tool_dispatch._execute_memory_tool(
        settings, p1, t1, 3, "list_self_wakeups", {}, set(), {"used": 0}, conversation_id=c1,
    )
    assert listed["total"] == 1 and listed["items"][0]["todo_id"] == todo_p1["id"]
    assert listed["quota"]["scheduled_limit"] == 20 and listed["quota"]["scheduled_used"] == 0

    cancelled = daily_tool_dispatch._execute_memory_tool(
        settings, p1, t1, 4, "cancel_self_wakeup", {"wakeup_id": r1["id"]}, set(), {"used": 0}, conversation_id=c1,
    )
    assert cancelled["status"] == "cancelled"

    ev_types = [e["type"] for e in _events(settings, c1) if e["type"].startswith("daily.autonomy.wakeup_")]
    assert ev_types == ["daily.autonomy.wakeup_scheduled", "daily.autonomy.wakeup_cancelled"]


def test_quota_notice_when_today_exhausted(client, settings):
    """当日唤醒额度用满时，设今天到点的预约要返回 quota_notice；改约明天或额度未满则不返回。"""
    p1, p2, c1, t1 = _seed(client, settings)
    fixed_now = datetime(2026, 12, 6, 10, 0, 0, tzinfo=timezone.utc)

    def _set_count(count):
        conn = connect(settings.db_path)
        try:
            with tx(conn):
                conn.execute(
                    "INSERT INTO daily_autonomous_state (persona_id, daily_wake_date, daily_scheduled_count, updated_at) "
                    "VALUES (?,?,?,?) ON CONFLICT(persona_id) DO UPDATE SET "
                    "daily_wake_date=excluded.daily_wake_date, daily_scheduled_count=excluded.daily_scheduled_count, "
                    "updated_at=excluded.updated_at",
                    (p1, "2026-12-06", count, utcnow_iso()),
                )
        finally:
            conn.close()

    _set_count(20)
    w1 = wakeups.schedule_self_wakeup(
        settings, p1, reason="等一局结束回去看结果", repeat_kind="once",
        delay_minutes=30, conversation_id=c1, turn_id=t1, now=fixed_now,
    )
    assert w1["status"] == "scheduled"
    assert "额度已用满" in w1["quota_notice"]
    assert "改约明天" in w1["quota_notice"]
    assert w1["quota"]["scheduled_used"] == 20 and w1["quota"]["scheduled_remaining"] == 0

    # 改约明天：跨日不提示
    wakeups.cancel_self_wakeup(settings, p1, w1["id"], conversation_id=c1, turn_id=t1)
    w2 = wakeups.schedule_self_wakeup(
        settings, p1, reason="明天早上看结果", repeat_kind="once",
        wake_at="2026-12-07T10:00:00Z", conversation_id=c1, turn_id=t1, now=fixed_now,
    )
    assert "quota_notice" not in w2

    # 额度未满：同日也不提示
    wakeups.cancel_self_wakeup(settings, p1, w2["id"], conversation_id=c1, turn_id=t1)
    _set_count(3)
    w3 = wakeups.schedule_self_wakeup(
        settings, p1, reason="半小时后回来看", repeat_kind="once",
        delay_minutes=30, conversation_id=c1, turn_id=t1, now=fixed_now,
    )
    assert "quota_notice" not in w3
