"""私密域「暗房信箱」（schema 129）：存储、工具、用户 API、上下文与隔离。

覆盖验收清单：锁定信无正文、到点可拆、GET 不拆封、重复拆封幂等、改锁语义、
跨人格拒绝、归档/删除、自动背景只有元数据、普通链路隔离、历史折叠、迁移。
不调用真实模型，也不发真实网络请求。
"""

from __future__ import annotations

from app.services import daily_tool_dispatch
from app.services import daily_model_io
from app.services import daily_tool_definitions

import json
from pathlib import Path
import sqlite3

import pytest

from app.clock import iso_utc, utcnow
from app.db import connect, init_db, tx
from app.services import daily_builtin_tools
from app.services import daily_context
from app.services import daily_private_letters as dpl
from app.services import daily_recall_retrieval

ROOT = Path(__file__).resolve().parents[2]


def _persona(client, label: str = "暗房测试") -> str:
    response = client.post("/api/daily/personas", json={"label": label, "ai_persona": "安静"})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _tool(settings, persona_id: str, name: str, args: dict, *, turn_id: str = "turn_a") -> dict:
    return daily_tool_dispatch._execute_memory_tool(
        settings, persona_id, turn_id, 1, name, args,
        set(), {"used": 0}, {"used": 0}, {"used": 0}, {"used": 0},
        conversation_id="conv_a",
    )


def _future(minutes: int = 60) -> str:
    from datetime import timedelta
    return iso_utc(utcnow() + timedelta(minutes=minutes))


def _seed(settings, persona_id: str, *, body: str = "我写了一些话。", title: str = "",
          unlock_at: str | None = None, turn_id: str = "turn_seed") -> dict:
    return dpl.create_letter(
        settings, persona_id, body=body, title=title, unlock_at=unlock_at,
        conversation_id="conv_seed", turn_id=turn_id,
        idempotency_key="seed:" + turn_id + ":" + body,
    )


# ─────────────────────────────────────────────────────────────
# 写入与幂等
# ─────────────────────────────────────────────────────────────


def test_write_letter_returns_receipt_without_body(client, settings):
    pid = _persona(client)
    body = "今天想把那句话写下来：谢谢你没有走。"
    result = _tool(settings, pid, "write_private_letter", {"body": body, "title": "留一句"})
    assert result["letter_id"].startswith("letter_")
    assert result["title"] == "留一句"
    assert result["state"] == dpl.STATE_READY
    assert result["status"] == "active"
    # 回执不复述正文：工具返回里不该出现正文原句。
    assert body not in json.dumps(result, ensure_ascii=False)


def test_write_letter_is_idempotent_per_turn(client, settings):
    pid = _persona(client)
    body = "同一回合重试不该写出第二封。"
    first = _tool(settings, pid, "write_private_letter", {"body": body}, turn_id="turn_1")
    again = _tool(settings, pid, "write_private_letter", {"body": body}, turn_id="turn_1")
    assert first["letter_id"] == again["letter_id"]
    assert again["already_saved"] is True
    # 另一个回合写同样的正文是合法的另一封信（不做全局正文哈希去重）。
    other = _tool(settings, pid, "write_private_letter", {"body": body}, turn_id="turn_2")
    assert other["letter_id"] != first["letter_id"]
    assert other["already_saved"] is False


def test_write_letter_rejects_past_or_naive_unlock(client, settings):
    pid = _persona(client)
    with pytest.raises(Exception):
        dpl.create_letter(settings, pid, body="x", unlock_at="2020-01-01T00:00:00+08:00",
                          idempotency_key="k1")
    with pytest.raises(Exception):
        dpl.create_letter(settings, pid, body="x", unlock_at="2026-12-01T09:00:00",
                          idempotency_key="k2")


# ─────────────────────────────────────────────────────────────
# 状态、拆封与改锁
# ─────────────────────────────────────────────────────────────


def test_sealed_letter_has_no_body_until_unlock(client, settings):
    pid = _persona(client)
    secret = "这封信里有一句只有拆开才能看到的话。"
    letter = _seed(settings, pid, body=secret, title="等雨停", unlock_at=_future())

    listing = client.get(f"/api/daily/personas/{pid}/private-letters").json()
    assert [row["letter_id"] for row in listing["letters"]] == [letter["letter_id"]]
    assert listing["ready_count"] == 0
    assert secret not in json.dumps(listing, ensure_ascii=False)

    detail = client.get(
        f"/api/daily/personas/{pid}/private-letters/{letter['letter_id']}").json()
    assert detail["state"] == "sealed"
    assert "body" not in detail

    refused = client.post(
        f"/api/daily/personas/{pid}/private-letters/{letter['letter_id']}/open")
    assert refused.status_code == 409, refused.text
    assert secret not in refused.text

    # GET 不拆封：再查一次仍然是 sealed、没有 opened_at。
    again = client.get(
        f"/api/daily/personas/{pid}/private-letters/{letter['letter_id']}").json()
    assert again["state"] == "sealed" and again["opened_at"] is None


def test_ai_can_unlock_early_and_reschedule(client, settings):
    pid = _persona(client)
    letter = _seed(settings, pid, body="到点再给你看。", unlock_at=_future(120))
    assert letter["state"] == dpl.STATE_SEALED

    unlocked = _tool(settings, pid, "update_private_letter_lock",
                     {"letter_id": letter["letter_id"], "unlock_now": True})
    assert unlocked["state"] == dpl.STATE_READY
    assert unlocked["unlock_at"] is None

    # ready 可以重新定时，改回去就是 sealed。
    rescheduled = _tool(settings, pid, "update_private_letter_lock",
                        {"letter_id": letter["letter_id"], "unlock_at": _future(30)})
    assert rescheduled["state"] == dpl.STATE_SEALED
    assert rescheduled["unlock_at"]

    opened = client.post(
        f"/api/daily/personas/{pid}/private-letters/{letter['letter_id']}/open")
    assert opened.status_code == 409, "改回 sealed 之后仍不能提前拆"

    _tool(settings, pid, "update_private_letter_lock",
          {"letter_id": letter["letter_id"], "unlock_now": True})
    ok = client.post(f"/api/daily/personas/{pid}/private-letters/{letter['letter_id']}/open")
    assert ok.status_code == 200, ok.text
    assert ok.json()["body"] == "到点再给你看。"

    # 已拆封：禁止重锁与改期。
    relock = client.post(
        f"/api/daily/personas/{pid}/private-letters/{letter['letter_id']}/open")
    assert relock.status_code == 200 and relock.json()["already_opened"] is True
    with pytest.raises(Exception) as exc:
        _tool(settings, pid, "update_private_letter_lock",
              {"letter_id": letter["letter_id"], "unlock_at": _future(10)})
    assert "拆开" in str(exc.value)


def test_lock_arguments_must_be_exclusive(client, settings):
    pid = _persona(client)
    letter = _seed(settings, pid, body="二选一。", unlock_at=_future())
    for args in (
        {"letter_id": letter["letter_id"]},
        {"letter_id": letter["letter_id"], "unlock_now": True, "unlock_at": _future()},
    ):
        with pytest.raises(Exception) as exc:
            _tool(settings, pid, "update_private_letter_lock", args)
        assert "二选一" in str(exc.value)


def test_open_is_idempotent_and_keeps_first_time(client, settings):
    pid = _persona(client)
    letter = _seed(settings, pid, body="拆开就一句话。")
    first = client.post(f"/api/daily/personas/{pid}/private-letters/{letter['letter_id']}/open")
    assert first.status_code == 200, first.text
    opened_at = first.json()["opened_at"]
    second = client.post(f"/api/daily/personas/{pid}/private-letters/{letter['letter_id']}/open")
    assert second.status_code == 200
    assert second.json()["opened_at"] == opened_at
    assert second.json()["already_opened"] is True
    detail = client.get(
        f"/api/daily/personas/{pid}/private-letters/{letter['letter_id']}").json()
    assert detail["state"] == "opened" and detail["body"] == "拆开就一句话。"


def test_reschedule_then_open_follows_commit_order(client, settings):
    """先提交的操作生效：改期后拆封必须重新判到点，改锁不能覆盖已拆封。"""
    pid = _persona(client)
    letter = _seed(settings, pid, body="顺序很重要。")
    _tool(settings, pid, "update_private_letter_lock",
          {"letter_id": letter["letter_id"], "unlock_at": _future(90)})
    blocked = client.post(f"/api/daily/personas/{pid}/private-letters/{letter['letter_id']}/open")
    assert blocked.status_code == 409

    _tool(settings, pid, "update_private_letter_lock",
          {"letter_id": letter["letter_id"], "unlock_now": True})
    assert client.post(
        f"/api/daily/personas/{pid}/private-letters/{letter['letter_id']}/open").status_code == 200
    # 拆封提交之后，改锁必须看到新状态并拒绝（不能用事务外的旧检查写回去）。
    lock_conn = connect(settings.db_path)
    try:
        with tx(lock_conn):
            row = lock_conn.execute(
                "SELECT opened_at FROM daily_private_letters WHERE id=?",
                (letter["letter_id"],)).fetchone()
            assert row["opened_at"]
            cursor = lock_conn.execute(
                "UPDATE daily_private_letters SET unlock_at=? "
                "WHERE id=? AND status='active' AND opened_at IS NULL",
                (_future(5), letter["letter_id"]),
            )
            assert cursor.rowcount == 0, "已拆封的信不能被上锁"
    finally:
        lock_conn.close()


def test_ai_read_does_not_mark_opened(client, settings):
    pid = _persona(client)
    body = "读取只是我看，不等于你拆开了。"
    letter = _seed(settings, pid, body=body, unlock_at=_future())
    read = _tool(settings, pid, "read_private_letter",
                 {"letter_id": letter["letter_id"], "limit_chars": 1000})
    assert read["content"] == body
    assert read["state"] == dpl.STATE_SEALED
    detail = client.get(
        f"/api/daily/personas/{pid}/private-letters/{letter['letter_id']}").json()
    assert detail["opened_at"] is None and "body" not in detail


def test_read_paging(client, settings):
    pid = _persona(client)
    body = "".join(str(i % 10) for i in range(600))
    letter = _seed(settings, pid, body=body)
    head = _tool(settings, pid, "read_private_letter",
                 {"letter_id": letter["letter_id"], "offset_chars": 0, "limit_chars": 250})
    assert head["content"] == body[:250]
    assert head["has_more"] is True and head["total_chars"] == 600
    tail = _tool(settings, pid, "read_private_letter",
                 {"letter_id": letter["letter_id"], "offset_chars": 500, "limit_chars": 250})
    assert tail["content"] == body[500:] and tail["has_more"] is False


# ─────────────────────────────────────────────────────────────
# 跨人格
# ─────────────────────────────────────────────────────────────


def test_cross_persona_is_refused_everywhere(client, settings):
    owner = _persona(client, "写信的人格")
    stranger = _persona(client, "别人格")
    letter = _seed(settings, owner, body="只给这一位看。")
    base = f"/api/daily/personas/{stranger}/private-letters"

    listing = client.get(base).json()
    assert listing["letters"] == [] and listing["ready_count"] == 0
    assert client.get(f"{base}/{letter['letter_id']}").status_code == 404
    assert client.post(f"{base}/{letter['letter_id']}/open").status_code == 404
    assert client.post(f"{base}/{letter['letter_id']}/archive").status_code == 404
    assert client.post(f"{base}/{letter['letter_id']}/delete").status_code == 404
    for name, args in (
        ("read_private_letter", {"letter_id": letter["letter_id"]}),
        ("update_private_letter_lock", {"letter_id": letter["letter_id"], "unlock_now": True}),
    ):
        with pytest.raises(Exception):
            _tool(settings, stranger, name, args)
    archived = _tool(settings, stranger, "list_private_letters", {"include_archived": True})
    assert archived["letters"] == []


# ─────────────────────────────────────────────────────────────
# 归档与删除
# ─────────────────────────────────────────────────────────────


def test_archive_hides_from_list_badge_and_context_but_ai_can_still_read(client, settings):
    pid = _persona(client)
    body = "归档之后还会想起这一句。"
    letter = _seed(settings, pid, body=body)
    opened = client.post(f"/api/daily/personas/{pid}/private-letters/{letter['letter_id']}/open")
    assert opened.status_code == 200, opened.text
    opened_at = opened.json()["opened_at"]
    assert client.get(f"/api/daily/personas/{pid}/private-letters").json()["ready_count"] == 0

    archived = client.post(
        f"/api/daily/personas/{pid}/private-letters/{letter['letter_id']}/archive")
    assert archived.status_code == 200 and archived.json()["status"] == "archived"
    # 归档保留原有解锁及拆封时间。
    assert archived.json()["opened_at"] == opened_at
    listing = client.get(f"/api/daily/personas/{pid}/private-letters").json()
    assert listing["letters"] == []
    assert dpl.build_context_block(settings, pid) == ""
    # AI 仍能主动查归档目录与正文。
    found = _tool(settings, pid, "list_private_letters", {"include_archived": True})
    assert [row["letter_id"] for row in found["letters"]] == [letter["letter_id"]]
    assert found["letters"][0]["status"] == "archived"
    read = _tool(settings, pid, "read_private_letter", {"letter_id": letter["letter_id"]})
    assert read["content"] == body
    # 归档幂等。
    again = client.post(f"/api/daily/personas/{pid}/private-letters/{letter['letter_id']}/archive")
    assert again.status_code == 200 and again.json()["already_saved"] is True


def test_delete_stops_reads_and_history_replay(client, settings):
    pid = _persona(client)
    body = "删掉之后连历史也不该再出现这句。"
    letter = _seed(settings, pid, body=body, unlock_at=_future())
    rows = _history_rows(letter["letter_id"], body)
    assert body in json.dumps([row["payload"] for row in rows], ensure_ascii=False)

    deleted = client.post(
        f"/api/daily/personas/{pid}/private-letters/{letter['letter_id']}/delete")
    assert deleted.status_code == 200 and deleted.json()["status"] == "deleted"
    assert client.get(
        f"/api/daily/personas/{pid}/private-letters/{letter['letter_id']}").status_code == 404
    with pytest.raises(Exception):
        _tool(settings, pid, "read_private_letter", {"letter_id": letter["letter_id"]})
    # 历史折叠后不再含正文（连标题也不给）。
    folded = daily_context._fold_private_rows(rows, settings, pid)
    assert body not in json.dumps([row["payload"] for row in folded], ensure_ascii=False)
    # 重复删除幂等，且不会把信"复活"。
    again = client.post(
        f"/api/daily/personas/{pid}/private-letters/{letter['letter_id']}/delete")
    assert again.status_code == 200 and again.json()["status"] == "deleted"


def _history_rows(letter_id: str, body: str) -> list[dict]:
    """一条完整历史：写信调用 + 回执、读取调用 + 带正文的结果。"""
    write_payload = {"ok": True, "result": {
        "letter_id": letter_id, "title": "", "status": "active", "state": "sealed"}}
    read_payload = {"ok": True, "result": {
        "letter_id": letter_id, "title": "", "state": "sealed",
        "content": body, "total_chars": len(body)}}
    return [
        {"kind": "tool_call_batch", "attempt_no": 1, "payload": {
            "content": None,
            "tool_calls": [{"id": "call_w", "type": "function", "function": {
                "name": "write_private_letter",
                "arguments": json.dumps({"body": body}, ensure_ascii=False)}}]}},
        {"kind": "tool_result", "attempt_no": 1, "payload": {
            "tool_call_id": "call_w",
            "content": json.dumps(write_payload, ensure_ascii=False)}},
        {"kind": "tool_call_batch", "attempt_no": 1, "payload": {
            "content": None,
            "tool_calls": [{"id": "call_r", "type": "function", "function": {
                "name": "read_private_letter",
                "arguments": json.dumps({"letter_id": letter_id}, ensure_ascii=False)}}]}},
        {"kind": "tool_result", "attempt_no": 1, "payload": {
            "tool_call_id": "call_r",
            "content": json.dumps(read_payload, ensure_ascii=False)}},
    ]


def test_history_folding_keeps_pairing_and_drops_body(client, settings):
    pid = _persona(client)
    body = "这段正文不该随着历史每轮自动注入。"
    letter = _seed(settings, pid, body=body)
    rows = daily_context._fold_private_rows(_history_rows(letter["letter_id"], body), settings, pid)
    blob = json.dumps([row["payload"] for row in rows], ensure_ascii=False)
    assert body not in blob
    # 调用与结果仍然配对，call id 不变。
    batch = rows[0]["payload"]["tool_calls"][0]
    assert batch["id"] == "call_w" and batch["function"]["name"] == "write_private_letter"
    assert letter["letter_id"] in batch["function"]["arguments"]
    read_result = json.loads(rows[3]["payload"]["content"])
    assert read_result["result"]["letter_id"] == letter["letter_id"]
    assert "content" not in read_result["result"]
    # 普通工具原样保留。
    plain = [{"kind": "tool_call_batch", "attempt_no": 1, "payload": {
        "content": None, "tool_calls": [{"id": "c9", "type": "function", "function": {
            "name": "list_memories", "arguments": "{}"}}]}}]
    assert daily_context._fold_private_rows(plain, settings, pid) == plain


# ─────────────────────────────────────────────────────────────
# 自动私密背景
# ─────────────────────────────────────────────────────────────


def test_context_block_is_metadata_only_with_limits(client, settings):
    pid = _persona(client)
    secrets = []
    for index in range(5):
        body = f"正文第{index}封，不该出现在自动背景里。"
        secrets.append(body)
        _seed(settings, pid, body=body, title=f"题签{index}",
              turn_id=f"turn_{index}")
    # 拆开一封，让它走"最近三天已拆封"的补充路径。
    newest = dpl.list_letters(settings, pid, limit=1)["letters"][0]
    client.post(f"/api/daily/personas/{pid}/private-letters/{newest['letter_id']}/open")

    block = dpl.build_context_block(settings, pid)
    assert block
    assert block.count("\n1. ") == 1 and "2. " in block
    assert block.count("letter_") <= dpl.CONTEXT_MAX_ITEMS
    for body in secrets:
        assert body not in block
    assert "正文不在这里" in block
    from app.services import token_count
    assert token_count.estimate_tokens(block) <= dpl.CONTEXT_MAX_TOKENS
    # 未拆封优先：第一行必须是没拆的那封。
    first_line = block.splitlines()[2]
    assert "还没拆封" in first_line


def test_context_block_empty_when_no_active_letters(client, settings):
    pid = _persona(client)
    assert dpl.build_context_block(settings, pid) == ""
    letter = _seed(settings, pid, body="会归档。")
    client.post(f"/api/daily/personas/{pid}/private-letters/{letter['letter_id']}/archive")
    assert dpl.build_context_block(settings, pid) == ""


# ─────────────────────────────────────────────────────────────
# 隔离：不进普通记忆链路、事件不带正文
# ─────────────────────────────────────────────────────────────


def test_letters_never_enter_recall_or_fts(client, settings):
    pid = _persona(client)
    token = "暗号紫藤信箱"
    _seed(settings, pid, body=f"这封信里有 {token} 这样的字眼。")
    conn = connect(settings.db_path)
    try:
        snapshot = daily_recall_retrieval.load_snapshot(conn, settings, persona_id=pid)
        assert token not in json.dumps(snapshot, ensure_ascii=False)
        hits = daily_recall_retrieval.keyword_hits(token, snapshot["sources"])
        assert hits == []
        assert conn.execute(
            "SELECT COUNT(*) FROM daily_recall_fts WHERE tokens LIKE ?", (f"%{token}%",)
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM daily_recall_passages WHERE source_kind='private_letter'"
        ).fetchone()[0] == 0
    finally:
        conn.close()


def _real_turn(settings, conversation_id: str, turn_id: str = "turn_events") -> str:
    """事件表要求 turn 真实存在（外键），这里只插一行占位回合。"""
    from app.clock import utcnow_iso
    message_id = turn_id + "_msg"
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_turns "
                "(id,conversation_id,idempotency_key,request_digest,status,attempt_count,"
                "seq,user_message_id,assistant_message_id,created_at,updated_at) "
                "VALUES (?,?,?,?,'completed',1,1,?,NULL,?,?)",
                (turn_id, conversation_id, turn_id, turn_id, message_id,
                 utcnow_iso(), utcnow_iso()),
            )
            conn.execute(
                "INSERT INTO daily_source_messages "
                "(id,conversation_id,turn_id,content,created_at) VALUES (?,?,?,?,?)",
                (message_id, conversation_id, turn_id, "占位", utcnow_iso()),
            )
    finally:
        conn.close()
    return turn_id


def test_tool_events_carry_no_body(client, settings):
    pid = _persona(client)
    conv = client.post("/api/daily/conversations", json={"persona_id": pid})
    assert conv.status_code == 201, conv.text
    conversation_id = conv.json()["id"]
    turn_id = _real_turn(settings, conversation_id)
    body = "事件表里不该出现这段正文。"
    call = {"id": "call_1", "function": {
        "name": "write_private_letter",
        "arguments": json.dumps({"body": body, "title": "题"}, ensure_ascii=False)}}
    out = daily_tool_dispatch._run_memory_tool(
        settings, pid, conversation_id, turn_id, 1, call,
        set(), set(), set(), {"used": 0}, {"used": 0}, {"used": 0}, {"used": 0},
    )
    assert json.loads(out)["ok"] is True
    conn = connect(settings.db_path)
    try:
        payloads = [row[0] for row in conn.execute(
            "SELECT payload FROM daily_events WHERE type LIKE 'daily.memory_tool%'")]
    finally:
        conn.close()
    assert payloads
    assert body not in json.dumps(payloads, ensure_ascii=False)
    assert "题" not in json.dumps(payloads, ensure_ascii=False)


def test_private_group_is_discoverable(client, settings):
    names = daily_builtin_tools.GROUPS["private_letters"][1]
    assert names == dpl.TOOL_NAMES
    catalog = daily_tool_definitions.builtin_catalog(settings)
    assert dpl.TOOL_NAMES <= catalog.keys()
    described = daily_builtin_tools.describe(catalog, "private_letters")
    assert {tool["function"]["name"] for tool in described["tools"]} == dpl.TOOL_NAMES
    resident = json.dumps(daily_tool_definitions.resident_builtin_tools(settings), ensure_ascii=False)
    assert "private_letters" in resident


def test_init_db_creates_letters_table(settings):
    init_db(settings.db_path)
    conn = connect(settings.db_path)
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
            "AND name='daily_private_letters'").fetchone()[0] == 1
    finally:
        conn.close()


def test_turn_context_carries_private_block_without_body(client, settings, monkeypatch):
    """真实装配：私密目录进系统提示，正文不进；块只占固定预算。"""
    for role in ("assistant_primary", "memory_processing"):
        response = client.put(f"/api/daily/model-profiles/{role}", json={
            "base_url": "https://provider.invalid/v1", "model": f"test-{role}",
            "api_key": "secret",
        })
        assert response.status_code == 200, response.text
    pid = _persona(client)
    conv = client.post("/api/daily/conversations", json={"persona_id": pid}).json()
    body = "这封信的正文不该出现在系统提示里。"
    _seed(settings, pid, body=body, title="等雨")

    captured: list[list[dict]] = []

    def fake_model(profile, messages, tools=None):
        captured.append(messages)
        return {"content": "好。", "tool_calls": []}

    monkeypatch.setattr(daily_model_io, "_request_model", fake_model)
    response = client.post(
        f"/api/daily/conversations/{conv['id']}/turns",
        json={"content": "在吗", "idempotency_key": "turn-private-block"},
    )
    assert response.status_code == 200, response.text
    system = "\n".join(
        str(item["content"]) for item in captured[-1]
        if item["role"] == "system" and isinstance(item.get("content"), str))
    assert "[暗房信箱目录]" in system
    assert "等雨" in system
    assert body not in system
