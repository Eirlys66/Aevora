"""暗房信箱复审修复（schema 129）：

1. 经 ``call_internal_tool`` 包装的调用也要折叠——durable transcript 保留的是
   包装名与嵌套参数，只认顶层工具名会让正文继续随历史回放；
2. 订阅连接优先回放的原生 ``response_items`` 同样要折，不能只折 ``tool_calls``；
3. 写信重试先认已完成的同一操作，再校验新写入的解锁时间；
4. 自动目录先按资格筛选再限条数，旧的未拆封信不会被新的已读信挤掉；
5. 目录说明接入全局提示词，可编辑、可回退，标记与校验仍固定在代码里。

不调用真实模型，也不发真实网络请求。
"""

from __future__ import annotations

from app.services import daily_chat_context

import copy
import json
from datetime import datetime, timedelta, timezone

import pytest

from app.services import daily_model_io
from app.db import connect
from app.services import chatgpt_model
from app.services import daily_context
from app.services import daily_private_letters as dpl
from test_private_letters_20261123 import _history_rows, _persona, _seed, _tool


def _wrap(rows: list[dict]) -> list[dict]:
    """把直呼形态改写成真实的包装形态（工具名与嵌套参数都要换）。"""
    out = copy.deepcopy(rows)
    for row in out:
        if row["kind"] != "tool_call_batch":
            continue
        for call in row["payload"]["tool_calls"]:
            function = call["function"]
            function["arguments"] = json.dumps(
                {"tool_name": function["name"],
                 "arguments": json.loads(function["arguments"])},
                ensure_ascii=False)
            function["name"] = "call_internal_tool"
    return out


# ─────────────────────────────────────────────────────────────
# 1. 包装调用
# ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("lifecycle", ["active", "archived", "deleted"])
def test_wrapped_private_call_is_folded_through_the_wrapper(client, settings, lifecycle):
    pid = _persona(client)
    body = "经 call_internal_tool 写入的正文不该回放。"
    letter = _seed(settings, pid, body=body)
    if lifecycle == "archived":
        dpl.archive_letter(settings, pid, letter["letter_id"])
    elif lifecycle == "deleted":
        dpl.delete_letter(settings, pid, letter["letter_id"])

    rows = daily_context._fold_private_rows(
        _wrap(_history_rows(letter["letter_id"], body)), settings, pid)
    blob = json.dumps([row["payload"] for row in rows], ensure_ascii=False)
    assert body not in blob

    # 包装形态保留：模型看到的仍是同一次 call_internal_tool，只是内层换了引用。
    call = rows[0]["payload"]["tool_calls"][0]
    assert call["id"] == "call_w" and call["function"]["name"] == "call_internal_tool"
    inner = json.loads(call["function"]["arguments"])
    assert inner["tool_name"] == "write_private_letter"
    assert letter["letter_id"] in json.dumps(inner["arguments"], ensure_ascii=False)
    assert body not in json.dumps(inner, ensure_ascii=False)

    # 读取结果按当前状态折叠；删除后连标题一起停供。
    read_result = json.loads(rows[3]["payload"]["content"])["result"]
    assert body not in json.dumps(read_result, ensure_ascii=False)
    if lifecycle == "deleted":
        assert read_result["removed"] is True
    else:
        assert read_result["letter_id"] == letter["letter_id"]
        assert "content" not in read_result


def test_wrapped_ordinary_tool_keeps_its_arguments(client, settings):
    pid = _persona(client)
    rows = [{"kind": "tool_call_batch", "attempt_no": 1, "payload": {
        "content": None, "tool_calls": [{
            "id": "c1", "type": "function", "function": {
                "name": "call_internal_tool",
                "arguments": json.dumps(
                    {"tool_name": "list_memories", "arguments": {"limit": 5}})}}]}}]
    assert daily_context._fold_private_rows(rows, settings, pid) == rows


# ─────────────────────────────────────────────────────────────
# 2. 原生 response_items
# ─────────────────────────────────────────────────────────────


def test_subscription_replay_does_not_carry_the_body(client, settings):
    pid = _persona(client)
    body = "只用于订阅路径的合成私密正文。"
    letter = _seed(settings, pid, body=body)
    rows = _history_rows(letter["letter_id"], body)
    rows[0]["payload"]["response_scope"] = "audit:synthetic"
    rows[0]["payload"]["response_items"] = [{
        "type": "function_call", "id": "fc_audit", "call_id": "call_w",
        "name": "write_private_letter", "namespace": "aevora",
        "arguments": json.dumps({"body": body}, ensure_ascii=False),
        "status": "completed"}]

    folded = daily_context._fold_private_rows(rows, settings, pid)
    assert body not in json.dumps(folded[0]["payload"], ensure_ascii=False)

    messages = []
    for row in folded:
        payload = row["payload"]
        if row["kind"] == "tool_call_batch":
            messages.append({
                "role": "assistant", "content": None,
                "tool_calls": payload["tool_calls"],
                **({"_response_items": payload["response_items"],
                    "_response_scope": payload["response_scope"]}
                   if payload.get("response_items") else {})})
        else:
            messages.append({"role": "tool", "tool_call_id": payload["tool_call_id"],
                             "content": payload["content"]})
    payload = chatgpt_model.request_payload(
        {"account_id": "audit", "model": "synthetic"}, messages)
    assert body not in json.dumps(payload, ensure_ascii=False)


def test_wrapped_response_items_are_folded_too(client, settings):
    pid = _persona(client)
    body = "包装调用在原生记录里也要折。"
    letter = _seed(settings, pid, body=body)
    rows = _history_rows(letter["letter_id"], body)
    rows[0]["payload"]["response_items"] = [{
        "type": "function_call", "id": "fc_wrap", "call_id": "call_w",
        "name": "call_internal_tool", "namespace": "aevora", "status": "completed",
        "arguments": json.dumps({"tool_name": "write_private_letter",
                                 "arguments": {"body": body}}, ensure_ascii=False)}]
    folded = daily_context._fold_private_rows(rows, settings, pid)
    item = folded[0]["payload"]["response_items"][0]
    assert item["name"] == "call_internal_tool"
    assert body not in item["arguments"]
    assert letter["letter_id"] in item["arguments"]


# ─────────────────────────────────────────────────────────────
# 3. 重试顺序
# ─────────────────────────────────────────────────────────────


def test_write_retry_after_unlock_time_returns_the_saved_letter(client, settings, monkeypatch):
    pid = _persona(client)
    now = datetime(2026, 11, 25, 1, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(dpl, "utcnow", lambda: now)
    args = {"body": "重试只该返回同一封信。",
            "unlock_at": (now + timedelta(seconds=2)).isoformat()}
    first = _tool(settings, pid, "write_private_letter", args, turn_id="retry-turn")

    # 断线之后原定解锁时间已经过去，重试仍是"这封信早写好了"。
    monkeypatch.setattr(dpl, "utcnow", lambda: now + timedelta(seconds=5))
    again = _tool(settings, pid, "write_private_letter", args, turn_id="retry-turn")
    assert again["letter_id"] == first["letter_id"] and again["already_saved"] is True


def test_new_write_still_rejects_past_unlock_time(client, settings):
    pid = _persona(client)
    with pytest.raises(Exception):
        dpl.create_letter(settings, pid, body="新写入不能回到过去。",
                          unlock_at="2020-01-01T00:00:00+08:00",
                          idempotency_key="fresh-past")


# ─────────────────────────────────────────────────────────────
# 4. 自动目录的资格筛选
# ─────────────────────────────────────────────────────────────


def test_old_unopened_letter_survives_sixty_newer_opened_ones(client, settings):
    pid = _persona(client)
    wanted = _seed(settings, pid, body="旧信正文", title="仍未拆封的旧信")
    now = datetime.now(timezone.utc)

    def stamp(days: int) -> str:
        return (now - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")

    conn = connect(settings.db_path)
    try:
        conn.execute("UPDATE daily_private_letters SET created_at=? WHERE id=?",
                     (stamp(10), wanted["letter_id"]))
        for index in range(60):
            conn.execute(
                "INSERT INTO daily_private_letters "
                "(id,persona_id,title,body,status,idempotency_key,created_at,updated_at,opened_at) "
                "VALUES (?,?,?,'synthetic','active',?,?,?,?)",
                (f"newer_{index}", pid, "已经读过的信", f"k{index}",
                 stamp(5), stamp(4), stamp(4)))
        conn.commit()
    finally:
        conn.close()
    block = dpl.build_context_block(settings, pid)
    assert wanted["letter_id"] in block


# ─────────────────────────────────────────────────────────────
# 5. 目录说明接进全局提示词
# ─────────────────────────────────────────────────────────────


def test_private_letter_context_prompt_is_editable_with_rollback(client, settings):
    pid = _persona(client)
    _seed(settings, pid, body="一封信就好。")
    items = client.get("/api/daily/memory-prompts").json()["items"]
    item = next(row for row in items if row["key"] == dpl._CONTEXT_PROMPT)
    assert "以下是当前私密信箱里的信" in dpl.build_context_block(settings, pid)

    saved = client.put(f"/api/daily/memory-prompts/{dpl._CONTEXT_PROMPT}", json={
        "body": "这是改过的目录说明。", "expected_revision": item["revision"],
        "request_id": "letters-prompt-save"})
    assert saved.status_code == 200, saved.text
    block = dpl.build_context_block(settings, pid)
    assert block.startswith("[暗房信箱目录]") and "这是改过的目录说明。" in block

    back = client.post(f"/api/daily/memory-prompts/{dpl._CONTEXT_PROMPT}/rollback", json={
        "expected_revision": saved.json()["revision"], "request_id": "letters-prompt-back"})
    assert back.status_code == 200, back.text
    assert "以下是当前私密信箱里的信" in dpl.build_context_block(settings, pid)


def test_overlong_prompt_skips_directory_without_replacing_wording(client, settings, caplog):
    pid = _persona(client)
    _seed(settings, pid, body="一封信就好。")
    item = next(row for row in client.get("/api/daily/memory-prompts").json()["items"]
                if row["key"] == dpl._CONTEXT_PROMPT)
    # 说明过长时跳过自动目录，不把用户保存的说明换成系统默认。
    overlong = "很长的目录说明。" * 400
    saved = client.put(f"/api/daily/memory-prompts/{dpl._CONTEXT_PROMPT}", json={
        "body": overlong, "expected_revision": item["revision"],
        "request_id": "letters-prompt-long"})
    assert saved.status_code == 200, saved.text
    block = dpl.build_context_block(settings, pid)
    assert block == ""
    assert "reason=no_envelope_fits" in caplog.text
    assert "injected=0" in caplog.text
    assert overlong not in caplog.text
    assert dpl.ready_count(settings, pid) == 1, "自动目录退出不影响信箱及角标"


# ─────────────────────────────────────────────────────────────
# 真实回合：经聊天 API 走一遍包装调用
# ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("operation,lifecycle", [
    ("write", "active"), ("write", "deleted"), ("read", "active"), ("read", "deleted"),
])
def test_real_turn_does_not_replay_the_body(client, settings, monkeypatch,
                                            operation, lifecycle):
    pid = _persona(client)
    conversation = client.post(
        "/api/daily/conversations", json={"persona_id": pid}).json()["id"]
    profile = client.put(
        "/api/daily/model-profiles/assistant_primary",
        json={"base_url": "https://provider.invalid/v1", "model": "synthetic",
              "api_key": "synthetic"})
    assert profile.status_code == 200, profile.text

    secret = "合成暗房正文：山谷纸船只在星星升起时出发。"
    if operation == "read":
        seeded = _seed(settings, pid, body=secret, title="合成题签")
        args = {"tool_name": "read_private_letter",
                "arguments": {"letter_id": seeded["letter_id"]}}
    else:
        args = {"tool_name": "write_private_letter",
                "arguments": {"body": secret, "title": "合成题签"}}

    calls: list[list[dict]] = []

    def model(profile, messages, tools=None):
        calls.append(copy.deepcopy(messages))
        if len(calls) == 1:
            return {"content": "", "tool_calls": [{
                "id": "call_private_probe", "type": "function", "function": {
                    "name": "call_internal_tool",
                    "arguments": json.dumps(args, ensure_ascii=False)}}]}
        return {"content": "合成回复。", "tool_calls": []}

    async def cognition(*args, **kwargs):
        return {"reviewed": False}

    monkeypatch.setattr(daily_model_io, "_request_model", model)
    monkeypatch.setattr(daily_chat_context, "_cognition_residency_review", cognition)

    first = client.post(f"/api/daily/conversations/{conversation}/turns",
                        json={"content": "执行合成操作。",
                              "idempotency_key": "letters-audit-first"})
    assert first.status_code == 200, first.text
    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            "SELECT id FROM daily_private_letters WHERE persona_id=?", (pid,)).fetchone()
        recorded = conn.execute(
            "SELECT payload_json FROM daily_turn_context_items "
            "WHERE kind='tool_call_batch'").fetchall()
    finally:
        conn.close()
    assert row is not None, "真实工具必须真的执行过"
    assert any("call_internal_tool" in item[0] for item in recorded), \
        "必须走 durable 包装形态"

    if lifecycle == "deleted":
        dpl.delete_letter(settings, pid, row[0])

    second = client.post(f"/api/daily/conversations/{conversation}/turns",
                         json={"content": "继续普通聊天，不读取信件。",
                               "idempotency_key": "letters-audit-second"})
    assert second.status_code == 200, second.text
    replayed = json.dumps(calls[-1], ensure_ascii=False)
    assert secret not in replayed
    # 折叠不拆配对：每个 tool_calls 里的 id 都有对应的 tool 消息。
    ids = [call["id"] for message in calls[-1]
           for call in (message.get("tool_calls") or [])]
    answered = {message.get("tool_call_id") for message in calls[-1]
                if message.get("role") == "tool"}
    assert set(ids) == answered


# ─────────────────────────────────────────────────────────────
# 5b. 目录说明的预算：装得下就用已保存文案，过长要明说
# ─────────────────────────────────────────────────────────────


def test_saved_wording_is_used_whenever_the_block_still_fits(client, settings):
    pid = _persona(client)
    _seed(settings, pid, body="合成信件正文。", title="合成题签")
    item = next(row for row in client.get("/api/daily/memory-prompts").json()["items"]
                if row["key"] == dpl._CONTEXT_PROMPT)
    assert item["warning"] is None

    # 长度超过旧的「整块预算 1/3」门槛（200），但加上一封信仍远低于 600。
    wording = "审计专用写作要求：请保持轻松温柔的语气，只提示信封目录，想看内容时再自行读取。" * 12
    saved = client.put(f"/api/daily/memory-prompts/{dpl._CONTEXT_PROMPT}", json={
        "body": wording, "expected_revision": item["revision"],
        "request_id": "letters-prompt-fits"})
    assert saved.status_code == 200, saved.text
    assert saved.json()["warning"] is None, "整块装得下就不该提示会被替换"
    assert dpl.token_count.estimate_tokens(dpl._header_text(wording)) > 200, \
        "这段文案必须真的超过旧的 1/3 门槛，否则测不到回归"

    block = dpl.build_context_block(settings, pid)
    assert wording in block, "预算装得下就要用已保存的文案，不能静默换回默认"
    assert "以下是当前私密信箱里的信" not in block
    assert dpl.token_count.estimate_tokens(block) <= dpl.CONTEXT_MAX_TOKENS

    listed = next(row for row in client.get("/api/daily/memory-prompts").json()["items"]
                  if row["key"] == dpl._CONTEXT_PROMPT)
    assert listed["warning"] is None


def test_overlong_wording_is_reported_at_save_and_in_the_list(client, settings):
    pid = _persona(client)
    _seed(settings, pid, body="一封信就好。")
    item = next(row for row in client.get("/api/daily/memory-prompts").json()["items"]
                if row["key"] == dpl._CONTEXT_PROMPT)

    saved = client.put(f"/api/daily/memory-prompts/{dpl._CONTEXT_PROMPT}", json={
        "body": "很长的目录说明。" * 400, "expected_revision": item["revision"],
        "request_id": "letters-prompt-too-long"})
    assert saved.status_code == 200, saved.text
    warning = saved.json()["warning"]
    assert warning, "把整块预算吃光时必须明确提示会跳过目录"
    assert "跳过自动目录" in warning and str(dpl.CONTEXT_MAX_TOKENS) in warning
    assert "含固定约束" in warning

    listed = next(row for row in client.get("/api/daily/memory-prompts").json()["items"]
                  if row["key"] == dpl._CONTEXT_PROMPT)
    assert listed["warning"] == warning, "列表里也要能看出这段文案当前不生效"

    block = dpl.build_context_block(settings, pid)
    assert block == ""

    back = client.post(f"/api/daily/memory-prompts/{dpl._CONTEXT_PROMPT}/rollback", json={
        "expected_revision": saved.json()["revision"], "request_id": "letters-prompt-too-long-back"})
    assert back.status_code == 200, back.text
    assert back.json()["warning"] is None, "回退到默认文案后不该继续告警"
    assert "以下是当前私密信箱里的信" in dpl.build_context_block(settings, pid)


@pytest.mark.parametrize("case", ["fixed_suffix", "long_title"])
def test_actual_envelope_over_budget_is_skipped_with_diagnostics(
        client, settings, caplog, case):
    """原反例：保存未告警、实际说明加信封 601 tokens，不能再静默替换文案。"""
    pid = _persona(client)
    title = "独立题签" * 15 if case == "long_title" else ""
    secret = "独立合成正文不应进入日志。"
    letter = _seed(settings, pid, body=secret, title=title)
    conn = connect(settings.db_path)
    try:
        row = dict(conn.execute("SELECT * FROM daily_private_letters WHERE id=?",
                                (letter["letter_id"],)).fetchone())
    finally:
        conn.close()
    estimate = dpl.token_count.estimate_tokens
    now = dpl.utcnow()
    line = "1. " + dpl._context_line(row, now, settings.owner_timezone)
    bare_line = "1. " + dpl._context_line({**row, "title": ""}, now, settings.owner_timezone)
    fixed = dpl.memory_prompts.spec(dpl._CONTEXT_PROMPT)["fixed"]
    for size in range(100, 1100):
        wording = "请保持温柔，不主动剧透。" + "轻" * size
        header = dpl._header_text(wording + fixed)
        # 旧保存检查只算用户正文 + 假设的最短信封，遗漏了固定说明。
        if estimate(dpl._header_text(wording)) + 24 > 600:
            continue
        if estimate(header + line) <= 600:
            continue
        if case == "long_title" and estimate(header + bare_line) > 600:
            continue
        break
    else:
        pytest.fail("未找到预算边界，测试未覆盖原始反例")
    item = next(row for row in client.get("/api/daily/memory-prompts").json()["items"]
                if row["key"] == dpl._CONTEXT_PROMPT)
    saved = client.put(f"/api/daily/memory-prompts/{dpl._CONTEXT_PROMPT}", json={
        "body": wording, "expected_revision": item["revision"],
        "request_id": "letters-boundary-" + case})
    assert saved.status_code == 200, saved.text
    assert saved.json()["warning"] is None  # 保存时未知信件，运行时按实物判断。
    assert dpl.build_context_block(settings, pid) == ""
    assert "reason=no_envelope_fits" in caplog.text
    assert "budget=600" in caplog.text
    assert secret not in caplog.text and wording not in caplog.text
    if title:
        assert title not in caplog.text
    assert dpl.memory_prompts.load(settings, dpl._CONTEXT_PROMPT).body == wording
    assert dpl.ready_count(settings, pid) == 1


def test_budget_warning_includes_fixed_constraints(client, settings):
    """说明本身恰好吃满预算时，保存端必须把固定约束一起算入。"""
    estimate = dpl.token_count.estimate_tokens
    fixed = dpl.memory_prompts.spec(dpl._CONTEXT_PROMPT)["fixed"]
    for size in range(100, 1100):
        wording = "轻" * size
        if estimate(dpl._header_text(wording + fixed)) >= 600:
            break
    assert estimate(dpl._header_text(wording)) < 600
    warning = dpl.prompt_budget_warning(wording)
    assert warning and "含固定约束" in warning and "跳过自动目录" in warning


def test_budget_reduces_envelopes_and_keeps_saved_wording(client, settings, caplog):
    pid = _persona(client)
    for index in range(3):
        _seed(settings, pid, body=f"合成正文{index}", title="合成题签", turn_id=f"budget_{index}")
    item = next(row for row in client.get("/api/daily/memory-prompts").json()["items"]
                if row["key"] == dpl._CONTEXT_PROMPT)
    wording = "只使用这份已保存说明，不替换。"
    saved = client.put(f"/api/daily/memory-prompts/{dpl._CONTEXT_PROMPT}", json={
        "body": wording, "expected_revision": item["revision"], "request_id": "fewer-envelopes"})
    assert saved.status_code == 200, saved.text
    conn = connect(settings.db_path)
    try:
        rows = conn.execute("SELECT * FROM daily_private_letters ORDER BY created_at DESC,id DESC").fetchall()
    finally:
        conn.close()
    header = dpl._header_text(dpl.memory_prompts.load(settings, dpl._CONTEXT_PROMPT).render())
    two_lines = "\n".join(f"{i}. {dpl._context_line(row, dpl.utcnow(), settings.owner_timezone)}"
                          for i, row in enumerate(rows[:2], start=1))
    budget = dpl.token_count.estimate_tokens(header + two_lines)
    block = dpl.build_context_block(settings, pid, max_tokens=budget)
    assert wording in block
    assert all(row["id"] in block for row in rows[:2])
    assert rows[2]["id"] not in block
    assert dpl.token_count.estimate_tokens(block) <= budget
    assert "reason=fewer_envelopes" in caplog.text and "injected=2" in caplog.text


def test_long_first_envelope_does_not_hide_a_shorter_one(client, settings, caplog):
    pid = _persona(client)
    long = _seed(settings, pid, body="长信的正文", title="长题签" * 20, turn_id="long")
    short = _seed(settings, pid, body="短信的正文", turn_id="short")
    conn = connect(settings.db_path)
    try:
        conn.execute("UPDATE daily_private_letters SET created_at='2026-01-02T00:00:00Z' WHERE id=?",
                     (long["letter_id"],))
        conn.execute("UPDATE daily_private_letters SET created_at='2026-01-01T00:00:00Z' WHERE id=?",
                     (short["letter_id"],))
        conn.commit()
        short_row = conn.execute("SELECT * FROM daily_private_letters WHERE id=?",
                                 (short["letter_id"],)).fetchone()
    finally:
        conn.close()
    header = dpl._header_text(dpl.memory_prompts.load(settings, dpl._CONTEXT_PROMPT).render())
    line = "1. " + dpl._context_line(short_row, dpl.utcnow(), settings.owner_timezone)
    budget = dpl.token_count.estimate_tokens(header + line)
    block = dpl.build_context_block(settings, pid, max_tokens=budget)
    assert short["letter_id"] in block and long["letter_id"] not in block
    assert "\n1. " in block and "\n2. " not in block
    assert dpl.token_count.estimate_tokens(block) <= budget
    assert "reason=fewer_envelopes" in caplog.text


def test_prompt_read_failure_skips_directory_without_leaking_error(client, settings, caplog, monkeypatch):
    pid = _persona(client)
    _seed(settings, pid, body="合成正文")

    def unavailable(*args, **kwargs):
        raise RuntimeError("错误正文也不应进日志")

    monkeypatch.setattr(dpl.memory_prompts, "load", unavailable)
    assert dpl.build_context_block(settings, pid) == ""
    assert "reason=prompt_unavailable" in caplog.text
    assert "错误正文" not in caplog.text


def test_chat_continues_when_private_directory_cannot_fit(client, settings, monkeypatch, caplog):
    pid = _persona(client)
    conv = client.post("/api/daily/conversations", json={"persona_id": pid}).json()["id"]
    profile = client.put("/api/daily/model-profiles/assistant_primary", json={
        "base_url": "https://provider.invalid/v1", "model": "synthetic", "api_key": "synthetic"})
    assert profile.status_code == 200, profile.text
    letter = _seed(settings, pid, body="这封信不能在自动目录出现正文", title="合成题签")
    item = next(row for row in client.get("/api/daily/memory-prompts").json()["items"]
                if row["key"] == dpl._CONTEXT_PROMPT)
    saved = client.put(f"/api/daily/memory-prompts/{dpl._CONTEXT_PROMPT}", json={
        "body": "很长的目录说明。" * 400, "expected_revision": item["revision"],
        "request_id": "chat-overlong-directory"})
    assert saved.status_code == 200, saved.text
    captured = []

    def model(profile, messages, tools=None):
        captured.append(copy.deepcopy(messages))
        return {"content": "照常聊天。", "tool_calls": []}

    async def cognition(*args, **kwargs):
        return {"reviewed": False}

    monkeypatch.setattr(daily_model_io, "_request_model", model)
    monkeypatch.setattr(daily_chat_context, "_cognition_residency_review", cognition)
    response = client.post(f"/api/daily/conversations/{conv}/turns", json={
        "content": "继续普通聊天。", "idempotency_key": "chat-overlong-directory"})
    assert response.status_code == 200, response.text
    assert captured and "照常聊天。" in response.text
    assert "[暗房信箱目录]" not in json.dumps(captured[-1], ensure_ascii=False)
    assert "reason=no_envelope_fits" in caplog.text
    assert dpl.get_letter(settings, pid, letter["letter_id"])["state"] == "ready"
