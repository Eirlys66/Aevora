"""Phase 1 tests for autonomous thoughts, todos, confirm_todo_today, isolation and tool dispatch."""
import json
import sqlite3

import pytest

from app.clock import utcnow_iso
from app.db import connect, tx
from app.errors import Conflict, NotFound
from app.services import (
    daily_autonomy_thoughts as thoughts,
    daily_autonomy_todos as todos,
    daily_autonomy_tools as autonomy_tools,
    daily_tool_definitions,
    daily_tool_dispatch,
)


def _seed_personas_and_turn(client, settings):
    p1 = client.post("/api/daily/personas", json={"label": "人格A", "ai_persona": "A"}).json()["id"]
    p2 = client.post("/api/daily/personas", json={"label": "人格B", "ai_persona": "B"}).json()["id"]
    c1 = client.post("/api/daily/conversations", json={"persona_id": p1, "title": "会话A"}).json()["id"]
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_turns (id,conversation_id,idempotency_key,request_digest,status,attempt_count,seq,user_message_id,assistant_message_id,created_at,updated_at) "
                "VALUES ('turn_a1',?,'k_a1','d_a1','completed',1,1,'msg_a1',NULL,?,?)",
                (c1, now, now),
            )
            conn.execute(
                "INSERT INTO daily_source_messages (id,conversation_id,turn_id,content,created_at) VALUES ('msg_a1',?,'turn_a1','hello',?)",
                (c1, now),
            )
    finally:
        conn.close()
    return p1, p2, c1, "turn_a1"


def _events(settings, conversation_id):
    conn = connect(settings.db_path)
    try:
        rows = conn.execute(
            "SELECT seq,turn_id,type,payload FROM daily_events WHERE conversation_id=? ORDER BY seq",
            (conversation_id,),
        ).fetchall()
        return [
            {"seq": r["seq"], "turn_id": r["turn_id"], "type": r["type"], "payload": json.loads(r["payload"])}
            for r in rows
        ]
    finally:
        conn.close()


def test_thoughts_crud_isolation_and_read_does_not_refresh_decay(client, settings):
    p1, p2, c1, t1 = _seed_personas_and_turn(client, settings)
    created = thoughts.create_thought(settings, p1, content="想研究一下老式胶片相机", conversation_id=c1, turn_id=t1)
    assert created["status"] == "active"
    tid = created["id"]

    # Persona B cannot read, update, or delete Persona A's thought
    assert thoughts.list_thoughts(settings, p2)["items"] == []
    with pytest.raises(NotFound):
        thoughts.get_thought(settings, p2, tid)
    with pytest.raises(NotFound):
        thoughts.update_thought(settings, p2, tid, content="越权修改")
    with pytest.raises(NotFound):
        thoughts.delete_thought(settings, p2, tid)

    # Reading list & detail must NOT refresh decay_anchor_at or updated_at or emit events
    ev_before = len(_events(settings, c1))
    listed = thoughts.list_thoughts(settings, p1)
    got = thoughts.get_thought(settings, p1, tid)
    assert len(listed["items"]) == 1
    assert got["decay_anchor_at"] == created["decay_anchor_at"]
    assert got["updated_at"] == created["updated_at"]
    assert len(_events(settings, c1)) == ev_before

    # Update & archive
    upd = thoughts.update_thought(settings, p1, tid, content="更想先看双反相机", status="archived", conversation_id=c1, turn_id=t1)
    assert upd["content"] == "更想先看双反相机"
    assert upd["status"] == "archived"
    assert upd["archived_at"] is not None
    assert thoughts.list_thoughts(settings, p1)["items"] == []
    assert len(thoughts.list_thoughts(settings, p1, include_archived=True)["items"]) == 1

    # Delete hides from get/list and is idempotent
    deleted = thoughts.delete_thought(settings, p1, tid, conversation_id=c1, turn_id=t1)
    assert deleted["status"] == "deleted"
    with pytest.raises(NotFound):
        thoughts.get_thought(settings, p1, tid)
    deleted_again = thoughts.delete_thought(settings, p1, tid, conversation_id=c1, turn_id=t1)
    assert deleted_again["already_deleted"] is True

    autonomy_events = [e for e in _events(settings, c1) if e["type"].startswith("daily.autonomy.")]
    assert [e["type"] for e in autonomy_events] == [
        "daily.autonomy.thought_created",
        "daily.autonomy.thought_updated",
        "daily.autonomy.thought_deleted",
    ]
    assert all(e["turn_id"] == t1 for e in autonomy_events)


def test_todos_crud_confirm_today_and_status_transitions(client, settings):
    p1, p2, c1, t1 = _seed_personas_and_turn(client, settings)
    todo = todos.create_todo(settings, p1, title="整理书架", detail="按作者分类", conversation_id=c1, turn_id=t1)
    tid = todo["id"]
    assert todo["status"] == "open"
    assert todo["today_confirm_count"] == 0
    assert todo["today_confirmed_at"] is None

    # Isolation
    assert todos.list_todos(settings, p2)["items"] == []
    with pytest.raises(NotFound):
        todos.confirm_todo_today(settings, p2, tid)
    with pytest.raises(NotFound):
        todos.complete_todo(settings, p2, tid)

    # Read-only list/get never refreshes activity
    ev_before = len(_events(settings, c1))
    assert len(todos.list_todos(settings, p1)["items"]) == 1
    got = todos.get_todo(settings, p1, tid)
    assert got["decay_anchor_at"] == todo["decay_anchor_at"]
    assert got["today_confirmed_at"] is None
    assert len(_events(settings, c1)) == ev_before

    # confirm_todo_today refreshes activity & emits event, stays 'open'
    confirmed = todos.confirm_todo_today(settings, p1, tid, conversation_id=c1, turn_id=t1)
    assert confirmed["status"] == "open"
    assert confirmed["today_confirm_count"] == 1
    assert confirmed["today_confirmed_at"] is not None

    # Repeated confirm in same turn is idempotent (no duplicate event, count stays 1)
    confirmed_again = todos.confirm_todo_today(settings, p1, tid, conversation_id=c1, turn_id=t1)
    assert confirmed_again["already_confirmed"] is True
    assert confirmed_again["today_confirm_count"] == 1

    # Complete todo & verify idempotency + conflict with abandon/update
    done = todos.complete_todo(settings, p1, tid, conversation_id=c1, turn_id=t1)
    assert done["status"] == "done" and done["completed_at"] is not None
    done_again = todos.complete_todo(settings, p1, tid, conversation_id=c1, turn_id=t1)
    assert done_again["already_in_status"] is True
    with pytest.raises(Conflict):
        todos.abandon_todo(settings, p1, tid, reason="太晚了")
    with pytest.raises(Conflict):
        todos.update_todo(settings, p1, tid, title="改名")

    # Separate todo for abandon + delete
    t2_item = todos.create_todo(settings, p1, title="去公园写生", conversation_id=c1, turn_id=t1)
    abandoned = todos.abandon_todo(settings, p1, t2_item["id"], reason="下雨了", conversation_id=c1, turn_id=t1)
    assert abandoned["status"] == "abandoned" and abandoned["abandon_reason"] == "下雨了"
    with pytest.raises(Conflict):
        todos.complete_todo(settings, p1, t2_item["id"])
    deleted = todos.delete_todo(settings, p1, t2_item["id"], conversation_id=c1, turn_id=t1)
    assert deleted["status"] == "deleted"
    with pytest.raises(NotFound):
        todos.get_todo(settings, p1, t2_item["id"])

    autonomy_events = [e["type"] for e in _events(settings, c1) if e["type"].startswith("daily.autonomy.")]
    assert autonomy_events == [
        "daily.autonomy.todo_created",
        "daily.autonomy.todo_confirmed_today",
        "daily.autonomy.todo_completed",
        "daily.autonomy.todo_created",
        "daily.autonomy.todo_abandoned",
        "daily.autonomy.todo_deleted",
    ]


def test_duplicate_create_in_same_turn_does_not_duplicate_records_or_events(client, settings):
    p1, _, c1, t1 = _seed_personas_and_turn(client, settings)
    th1 = thoughts.create_thought(settings, p1, content="同一条念头", conversation_id=c1, turn_id=t1)
    th2 = thoughts.create_thought(settings, p1, content="同一条念头", conversation_id=c1, turn_id=t1)
    assert th1["id"] == th2["id"] and th2["already_saved"] is True

    td1 = todos.create_todo(settings, p1, title="同一个待办", detail="细节", conversation_id=c1, turn_id=t1)
    td2 = todos.create_todo(settings, p1, title="同一个待办", detail="细节", conversation_id=c1, turn_id=t1)
    assert td1["id"] == td2["id"] and td2["already_saved"] is True

    ev = [e["type"] for e in _events(settings, c1) if e["type"].startswith("daily.autonomy.")]
    assert ev == ["daily.autonomy.thought_created", "daily.autonomy.todo_created"]


def test_autonomy_tools_registered_and_dispatchable_via_tool_loop_entry(client, settings):
    p1, _, c1, t1 = _seed_personas_and_turn(client, settings)

    # Registered in builtin catalog and exposed under load_internal_tools("autonomy")
    catalog = daily_tool_definitions.builtin_catalog(settings)
    assert autonomy_tools.TOOL_NAMES <= set(catalog.keys())
    resident = daily_tool_definitions.resident_builtin_tools(settings)
    load_def = next(t for t in resident if t["function"]["name"] == "load_internal_tools")
    assert "autonomy=" in load_def["function"]["description"]

    # Dispatch through daily_tool_dispatch._execute_memory_tool just like tool_loop does
    res1 = daily_tool_dispatch._execute_memory_tool(
        settings, p1, t1, 1, "create_todo", {"title": "学一首新曲子"},
        set(), {"used": 0}, conversation_id=c1,
    )
    assert json.loads(json.dumps(res1, ensure_ascii=False))["title"] == "学一首新曲子"

    res2 = daily_tool_dispatch._execute_memory_tool(
        settings, p1, t1, 2, "confirm_todo_today", {"todo_id": res1["id"]},
        set(), {"used": 0}, conversation_id=c1,
    )
    assert res2["today_confirm_count"] == 1 and res2["status"] == "open"
