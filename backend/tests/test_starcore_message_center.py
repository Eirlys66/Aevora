"""Tests for unified Starcore Message Center (wakes, silent process, attention, health, extra activities)."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json

import pytest

from app.clock import utcnow_iso
import hashlib
from app.db import connect, tx
from app.services import daily_tool_approvals
from app.services import worker_heartbeat


def _seed_turn(conn, conv, *, turn_id, status="completed", turn_kind="autonomous_wake",
               assistant_message_id=None, error_code=None, wake_reason="", now=None):
    now = now or utcnow_iso()
    user_msg_id = f"u_{turn_id}"
    conn.execute(
        "INSERT INTO daily_turns (id, conversation_id, idempotency_key, request_digest, status, attempt_count, "
        "user_message_id, assistant_message_id, error_code, turn_kind, wake_meta_json, created_at, updated_at) "
        "VALUES (?, ?, ?, 'd', ?, 1, ?, NULL, ?, ?, ?, ?, ?)",
        (
            turn_id, conv["id"], f"idem_{turn_id}", status, user_msg_id,
            error_code, turn_kind, json.dumps({"reason": wake_reason}), now, now,
        ),
    )
    conn.execute(
        "INSERT INTO daily_source_messages (id, conversation_id, turn_id, content, created_at) "
        "VALUES (?, ?, ?, '[wake]', ?)",
        (user_msg_id, conv["id"], turn_id, now),
    )
    if assistant_message_id:
        conn.execute(
            "INSERT INTO daily_messages (id, conversation_id, turn_id, role, content, source_kind, created_at) "
            "VALUES (?, ?, ?, 'assistant', '你好', 'model_output', ?)",
            (assistant_message_id, conv["id"], turn_id, now),
        )
        conn.execute("UPDATE daily_turns SET assistant_message_id=? WHERE id=?", (assistant_message_id, turn_id))
    attempt_id = f"att_{turn_id}"
    att_status = "completed" if status == "completed" else ("failed" if status == "failed" else "running")
    conn.execute(
        "INSERT INTO daily_turn_attempts (id, turn_id, attempt_no, status, context_schema_version, created_at, finished_at, error_code) "
        "VALUES (?, ?, 1, ?, '1', ?, ?, ?)",
        (attempt_id, turn_id, att_status, now, now if status != "pending" else None, error_code),
    )
    return attempt_id


def test_silent_wake_with_tools_and_process_timeline(client, settings):
    p = client.post("/api/daily/personas", json={"label": "阿青"}).json()
    conv = client.post("/api/daily/conversations", json={"persona_id": p["id"], "title": "日常"}).json()
    now = utcnow_iso()

    with closing(connect(settings.db_path)) as conn, tx(conn):
        att_id = _seed_turn(conn, conv, turn_id="turn_silent_1", status="completed", wake_reason="检查帖子回复", now=now)
        conn.execute(
            "INSERT INTO daily_autonomous_wake_claims (conversation_id, idempotency_key, persona_id, source, reason, status, turn_id, created_at, updated_at) "
            "VALUES (?, 'wake_1', ?, 'scheduled', '检查帖子回复', 'completed', 'turn_silent_1', ?, ?)",
            (conv["id"], p["id"], now, now),
        )
        conn.execute(
            "INSERT INTO daily_tool_executions (id, turn_id, attempt_id, model_call_id, persona_id, tool_name, args_json, args_sha256, status, result_excerpt, started_at, finished_at, created_at) "
            "VALUES ('tex_1', 'turn_silent_1', ?, 'call_1', ?, 'check_posts', '{\"limit\":5}', 'a', 'succeeded', '发现 2 条新回复', ?, ?, ?)",
            (att_id, p["id"], now, now, now),
        )
        conn.execute(
            "INSERT INTO daily_todos (id, persona_id, conversation_id, source_turn_id, title, detail, status, idempotency_key, decay_anchor_at, created_at, updated_at) "
            "VALUES ('todo_1', ?, ?, 'turn_silent_1', '检查帖子回复', '', 'done', 'tk_1', ?, ?, ?)",
            (p["id"], conv["id"], now, now, now),
        )

    res = client.get("/api/starcore/activities", params={"kind": "wake"}).json()
    assert len(res["items"]) == 1
    card = res["items"][0]
    assert card["kind"] == "wake"
    assert card["persona_name"] == "阿青"
    assert card["stats"]["unified_status"] == "completed"
    assert card["stats"]["has_reply"] is False
    assert card["stats"]["no_other_action"] is False
    assert card["stats"]["tool_counts"]["succeeded"] == 1
    assert card["stats"]["autonomy"]["todos_completed"] == 1
    assert "没有发送聊天消息" in card["stats"]["summary"]

    # Process timeline works strictly by turn_id without assistant_message_id.
    proc = client.get(f"/api/starcore/activities/{card['id']}/process").json()
    assert proc["turn"]["id"] == "turn_silent_1"
    assert proc["turn"]["has_reply"] is False
    assert len(proc["tools"]) == 1
    assert proc["tools"][0]["tool_name"] == "check_posts"
    assert proc["tools"][0]["status"] == "succeeded"
    assert len(proc["autonomy_changes"]["todos"]) == 1

    # Marking wake activity read succeeds.
    assert client.post("/api/starcore/activities/read", json={"ids": [card["id"]]}).status_code == 200


def test_silent_wake_no_tools_no_reply_reports_no_other_action(client, settings):
    p = client.post("/api/daily/personas", json={"label": "阿青"}).json()
    conv = client.post("/api/daily/conversations", json={"persona_id": p["id"]}).json()
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        _seed_turn(conn, conv, turn_id="turn_noop_wake", status="completed", now=now)
        conn.execute(
            "INSERT INTO daily_autonomous_wake_claims (conversation_id, idempotency_key, persona_id, source, reason, status, turn_id, created_at, updated_at) "
            "VALUES (?, 'wake_noop', ?, 'natural', '', 'completed', 'turn_noop_wake', ?, ?)",
            (conv["id"], p["id"], now, now),
        )
    card = client.get("/api/starcore/activities", params={"kind": "wake"}).json()["items"][0]
    assert card["stats"]["no_other_action"] is True
    assert "本次未记录其他行动" in card["stats"]["summary"]


def test_succeeded_tool_preserved_when_subsequent_model_fails_and_waiting_approval(client, settings):
    p = client.post("/api/daily/personas", json={"label": "阿青"}).json()
    conv = client.post("/api/daily/conversations", json={"persona_id": p["id"]}).json()
    now = utcnow_iso()

    with closing(connect(settings.db_path)) as conn, tx(conn):
        # 1. Wake where tool succeeded but turn later failed.
        att1 = _seed_turn(conn, conv, turn_id="turn_fail_after_tool", status="failed", error_code="model_provider_failed", now=now)
        conn.execute(
            "INSERT INTO daily_autonomous_wake_claims (conversation_id, idempotency_key, persona_id, source, reason, status, turn_id, created_at, updated_at) "
            "VALUES (?, 'wake_fail', ?, 'natural', '', 'failed', 'turn_fail_after_tool', ?, ?)",
            (conv["id"], p["id"], now, now),
        )
        conn.execute(
            "INSERT INTO daily_tool_executions (id, turn_id, attempt_id, persona_id, tool_name, args_json, args_sha256, status, result_excerpt, started_at, finished_at, created_at) "
            "VALUES ('tex_ok', 'turn_fail_after_tool', ?, ?, 'read_file', '{}', 'a', 'succeeded', 'ok', ?, ?, ?)",
            (att1, p["id"], now, now, now),
        )

        # 2. Wake waiting for confirmation must NOT show as completed.
        # 真实形态：暂停待审的回合状态是 completed，审批行带可核验的冻结参数
        # 与所属尝试（否则资格判断会正确地按历史处理，不计入待办）。
        _seed_turn(conn, conv, turn_id="turn_wait_confirm", status="completed", now=now)
        # _seed_turn 已按状态建好 att_turn_wait_confirm（completed）。
        conn.execute(
            "INSERT INTO daily_autonomous_wake_claims (conversation_id, idempotency_key, persona_id, source, reason, status, turn_id, created_at, updated_at) "
            "VALUES (?, 'wake_wait', ?, 'scheduled', '发帖', 'claimed', 'turn_wait_confirm', ?, ?)",
            (conv["id"], p["id"], now, now),
        )
        ext_args = {"reply": "收到，这就去处理"}
        ext_scope = {
            "package_id": "pkg_forum", "tool": "post_reply",
            "args_sha256": hashlib.sha256(json.dumps(
                ext_args, ensure_ascii=False, sort_keys=True,
                separators=(",", ":")).encode()).hexdigest(),  # 与 frozen_display 同口径
        }
        appr_row = daily_tool_approvals.request(
            conn, persona_id=p["id"], tool_id="tool_ext", scope=ext_scope,
            conversation_id=conv["id"], turn_id="turn_wait_confirm", uses_allowed=1,
            display={"tool_name": "post_reply", "package_id": "pkg_forum",
                     "arguments": ext_args, "call_id": "call_ext", "attempt_id": "att_turn_wait_confirm"})

        # 3. Cancelled turn must NOT appear as an active exception.
        _seed_turn(conn, conv, turn_id="turn_cancelled", status="failed", error_code="cancelled", turn_kind="user", now=now)
        # 明确时序（真实流程 seq 由应用写入）：待审回合是最新回合，否则资格
        # 判断会正确地把它当被新消息取代的旧请求。
        conn.execute("UPDATE daily_turns SET seq=1 WHERE id='turn_fail_after_tool'")
        conn.execute("UPDATE daily_turns SET seq=2 WHERE id='turn_cancelled'")
        conn.execute("UPDATE daily_turns SET seq=3 WHERE id='turn_wait_confirm'")

    acts = {i["source_id"]: i["stats"] for i in client.get("/api/starcore/activities", params={"kind": "wake"}).json()["items"]}
    assert acts["wake_fail"]["unified_status"] == "failed"
    assert acts["wake_fail"]["tool_counts"]["succeeded"] == 1
    assert acts["wake_wait"]["unified_status"] == "waiting_confirmation"

    att = client.get("/api/starcore/attention").json()
    ids = {it["id"]: it for it in att["items"]}
    appr_key = f"attention:approval:{appr_row['id']}"
    assert appr_key in ids
    appr_card = ids[appr_key]
    assert appr_card["status"] == "waiting_confirmation"
    # UI-A04：外部工具批准仅登记授权，文案不得承诺自动继续。
    assert appr_card["diagnostics"]["approval_kind"] == "external"
    assert "登记" in appr_card["next_step"] and "不会自动执行" in appr_card["next_step"]
    assert "回合才会继续或结束" not in appr_card["next_step"]
    assert "attention:turn:turn_fail_after_tool" in ids
    assert "1 次工具结果已保留" in ids["attention:turn:turn_fail_after_tool"]["preserved"]
    assert "attention:turn:turn_cancelled" not in ids

    # Marking attention item read does NOT resolve or remove it.
    assert client.post("/api/starcore/attention/read", json={"ids": ["attention:turn:turn_fail_after_tool"]}).status_code == 200
    att_after = client.get("/api/starcore/attention").json()
    item_after = next(i for i in att_after["items"] if i["id"] == "attention:turn:turn_fail_after_tool")
    assert item_after["read_at"] is not None
    assert item_after["resolved"] is False


def test_global_user_profile_noop_folding_and_letter_envelope_only_and_persona_filter(client, settings):
    p1 = client.post("/api/daily/personas", json={"label": "人格甲"}).json()
    p2 = client.post("/api/daily/personas", json={"label": "人格乙"}).json()
    now = utcnow_iso()

    with closing(connect(settings.db_path)) as conn, tx(conn):
        # Unchanged message profile job (should fold by default)
        conn.execute(
            "INSERT INTO daily_user_profile_jobs (job_key, kind, epoch, payload, result_json, status, attempts, created_at, updated_at) "
            "VALUES ('pj_noop', 'message', 1, '{}', '{\"changed\":false,\"change_count\":0}', 'done', 1, ?, ?)",
            (now, now),
        )
        # Changed profile job (should show as 全局)
        conn.execute(
            "INSERT INTO daily_user_profile_jobs (job_key, kind, epoch, payload, result_json, status, attempts, created_at, updated_at) "
            "VALUES ('pj_upd', 'message', 1, '{}', '{\"changed\":true,\"change_count\":2}', 'done', 1, ?, ?)",
            (now, now),
        )
        # Private letter for p1 — body MUST NOT leak into activities API
        conn.execute(
            "INSERT INTO daily_private_letters (id, persona_id, title, body, status, idempotency_key, created_at, updated_at) "
            "VALUES ('let_1', ?, '秘密标题', '绝密信件正文不可泄露', 'active', 'lk_1', ?, ?)",
            (p1["id"], now, now),
        )

    default_res = client.get("/api/starcore/activities").json()
    assert default_res["folded_noop_count"] == 1
    assert "绝密信件正文不可泄露" not in json.dumps(default_res, ensure_ascii=False)
    prof_cards = [i for i in default_res["items"] if i["kind"] == "user_profile"]
    assert len(prof_cards) == 1
    assert prof_cards[0]["persona_id"] is None
    assert prof_cards[0]["persona_name"] == "全局"

    all_res = client.get("/api/starcore/activities", params={"include_noop": "true", "persona_id": "__global__"}).json()
    assert len(all_res["items"]) == 2

    # Persona filter isolates p2 from p1's letter
    p2_res = client.get("/api/starcore/activities", params={"persona_id": p2["id"]}).json()
    assert p2_res["items"] == []


def test_runtime_health_distinguishes_worker_and_stalled_tasks(client, settings):
    p = client.post("/api/daily/personas", json={"label": "阿青"}).json()
    conv = client.post("/api/daily/conversations", json={"persona_id": p["id"]}).json()
    old_ts = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")

    worker_heartbeat.beat(settings, loops={"autonomous_wake": True, "nightly_consolidation": False, "user_profile": True}, running=True)
    with closing(connect(settings.db_path)) as conn, tx(conn):
        conn.execute(
            "INSERT INTO daily_autonomous_wake_claims (conversation_id, idempotency_key, persona_id, source, reason, status, created_at, updated_at) "
            "VALUES (?, 'wake_stalled', ?, 'natural', '', 'claimed', ?, ?)",
            (conv["id"], p["id"], old_ts, old_ts),
        )

    health = client.get("/api/starcore/health").json()
    assert health["worker"]["running"] is True
    mods = {m["key"]: m for m in health["modules"]}
    assert mods["autonomous_wake"]["stalled"] is True
    assert mods["nightly_consolidation"]["loop_active"] is False
