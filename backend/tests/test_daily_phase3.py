"""阶段三：均匀分批、超大回合边界、多份 T1 注入、窗口优先级、观测。

全部用可控 fake 模型与临时库验证；不调用真实模型，不碰线上数据。
"""
from __future__ import annotations

import json

import pytest

from app.services import daily_model_io
from app.db import connect, tx
from app.errors import InvalidRequest
from app.services import daily_context, daily_distillation as dd
from app.services import daily_recall_engine

from test_daily_distillation import (
    _chat_calls, _configure, _conversation, _make_model, _persona, _send,
)


# ── 1. 均匀分批 ──────────────────────────────────────────────

def _turn_messages(turn_count: int, tokens_per_turn: int, chars: int = 10):
    messages = []
    for index in range(turn_count):
        turn_id = f"t{index:02d}"
        messages.append({"turn_id": turn_id, "kind": "user", "turn_seq": index,
                         "content": "字" * chars, "tokens": tokens_per_turn // 2})
        messages.append({"turn_id": turn_id, "kind": "assistant", "turn_seq": index,
                         "content": "字" * chars, "tokens": tokens_per_turn // 2})
    return messages


def test_plan_even_prefix_splits_uniformly_not_greedy():
    """总量 60000、目标 30000 → 第一批应是约一半，而不是贪心吃满 60000。"""
    messages = _turn_messages(6, tokens_per_turn=10_000)
    picked, rest, problem = dd.plan_even_prefix(
        messages, target_tokens=dd.DISTILL_TARGET_BATCH_TOKENS,
        hard_cap=dd.DISTILL_MAX_SOURCE_TOKENS, request_limit=10**9, address="你",
        request_cost=lambda candidate: 0)
    assert problem is None
    picked_tokens = sum(m["tokens"] for m in picked)
    # 均匀分 2 批：第一批 3 个回合（30000 tokens），不是贪心的 6 个。
    assert picked_tokens == 30_000
    assert {m["turn_id"] for m in picked} == {"t00", "t01", "t02"}
    assert len(rest) == 6


def test_plan_even_prefix_never_splits_turns():
    """问答对与同一回合的边界完整：批次永远按整回合切。"""
    messages = _turn_messages(7, tokens_per_turn=9_000)
    picked, rest, problem = dd.plan_even_prefix(
        messages, target_tokens=20_000, hard_cap=60_000,
        request_limit=10**9, address="你", request_cost=lambda candidate: 0)
    assert problem is None
    batch_ids = {m["turn_id"] for m in picked}
    rest_ids = {m["turn_id"] for m in rest}
    assert not (batch_ids & rest_ids)
    # 每个回合的两条消息待在一起。
    for group in (picked, rest):
        counts = {tid: sum(1 for m in group if m["turn_id"] == tid) for tid in batch_ids & {m["turn_id"] for m in group}}
        assert all(count == 2 for count in counts.values())


def test_plan_even_prefix_reports_oversized_single_turn():
    messages = _turn_messages(3, tokens_per_turn=70_000)
    picked, rest, problem = dd.plan_even_prefix(
        messages, target_tokens=30_000, hard_cap=60_000,
        request_limit=10**9, address="你", request_cost=lambda candidate: 0)
    assert problem == "single_turn_too_large"
    assert picked == [] and len(rest) == 6


def test_plan_even_prefix_batches_do_not_run_away():
    """回归 2026-12-05 事故：112 条 / 56 回合，旧实现从 3 批一路追到 17 批。

    现在批数由条数一次算清（ceil(112/50)=3），第一批取均分后较大的 38 条；
    串行重新规划后应稳定在三批，每批不超过 50 条，既不膨胀也不只剩尾批。
    """
    messages = _turn_messages(56, tokens_per_turn=366)
    assert sum(m["tokens"] for m in messages) == 20496
    sizes = []
    remain = messages
    while remain:
        picked, rest, problem = dd.plan_even_prefix(
            remain, target_tokens=7000, hard_cap=dd.DISTILL_MAX_SOURCE_TOKENS,
            request_limit=10**9, address="你", request_cost=lambda candidate: 0,
            max_messages=50)
        assert problem is None
        sizes.append(len(picked))
        if not rest:
            break
        remain = rest
    assert sizes == [38, 38, 36], sizes


def test_plan_even_prefix_ignores_lumpy_turn_sizes_when_counting():
    """批数只看条数，不因前面几个回合很重就提前封批（旧实现第二回合就封）。"""
    messages = []
    for index in range(20):
        turn_id = f"t{index:02d}"
        tokens = 3000 if index < 3 else 100
        for kind in ("user", "assistant"):
            messages.append({"turn_id": turn_id, "kind": kind, "turn_seq": index,
                             "content": "字" * 10, "tokens": tokens // 2})
    picked, rest, problem = dd.plan_even_prefix(
        messages, target_tokens=7000, hard_cap=dd.DISTILL_MAX_SOURCE_TOKENS,
        request_limit=10**9, address="你", request_cost=lambda candidate: 0,
        max_messages=50)
    assert problem is None
    assert len(picked) == 20, len(picked)
    assert {m["turn_id"] for m in picked} == {f"t{i:02d}" for i in range(10)}


def test_plan_even_prefix_halves_first_batch_until_it_fits():
    """第一批超硬顶时按整回合对半回退，最终不超硬顶且剩余完整。"""
    messages = []
    for index in range(8):
        turn_id = f"t{index:02d}"
        tokens = 25_000 if index < 2 else 100
        for kind in ("user", "assistant"):
            messages.append({"turn_id": turn_id, "kind": kind, "turn_seq": index,
                             "content": "字" * 10, "tokens": tokens // 2})
    picked, rest, problem = dd.plan_even_prefix(
        messages, target_tokens=30_000, hard_cap=40_000,
        request_limit=10**9, address="你", request_cost=lambda candidate: 0)
    assert problem is None
    assert sum(m["tokens"] for m in picked) <= 40_000
    assert {m["turn_id"] for m in picked} == {"t00"}
    assert len(rest) == 14


# ── 0b/0c. 窗口取值优先级与不拒绝启动 ────────────────────────

def test_model_window_priority(monkeypatch):
    from app import model_profiles as mp
    # 手动值优先：不打网络（base_url 故意不可达）。
    window, source = mp.resolve_model_window({
        "model_context_tokens": 123_456, "model": "m",
        "base_url": "https://unreachable.invalid/v1"})
    assert window == 123_456 and source == "manual"
    with pytest.raises(InvalidRequest):
        mp.resolve_model_window({"model_context_tokens": -5})
    monkeypatch.setattr(mp, "fetch_provider_window", lambda profile: 999)
    assert mp.resolve_model_window({"model": "m", "base_url": "https://x.invalid"}) == (999, "provider")
    def _unavailable(profile):
        raise InvalidRequest("无法核验")
    monkeypatch.setattr(mp, "fetch_provider_window", _unavailable)
    assert mp.resolve_model_window({"model": "m", "base_url": "https://x.invalid"}) == (
        None, "hard_fallback")


def test_save_profile_window_fallback_does_not_refuse(client, monkeypatch):
    """/models 不可达：保存照常成功，返回硬墙兜底提示；手动值优先。"""
    from app import model_profiles as mp
    def _unavailable(profile):
        raise InvalidRequest("无法核验")
    monkeypatch.setattr(mp, "fetch_provider_window", _unavailable)
    body = {"base_url": "https://provider.invalid/v1", "model": "m", "api_key": "k",
            "hard_input_tokens": 900_000}
    response = client.put("/api/daily/model-profiles/assistant_primary", json=body)
    assert response.status_code == 200, response.text
    saved = response.json()
    assert saved["window_source"] == "hard_fallback"
    assert saved["window_notice"] == mp.WINDOW_FALLBACK_NOTICE
    # 手动窗口：优先于 /models；与硬墙冲突时仍然拒绝（0c 不等式保留）。
    response = client.put("/api/daily/model-profiles/assistant_primary",
                          json={**body, "model_context_tokens": 1_000_000})
    assert response.status_code == 200, response.text
    assert response.json()["window_source"] == "manual"
    assert response.json()["window_notice"] is None
    response = client.put("/api/daily/model-profiles/assistant_primary",
                          json={**body, "model_context_tokens": 100_000,
                                "hard_input_tokens": 900_000})
    # 手动窗口 100000 − 16000 = 84000 < 900000 → 必须拒绝（0c 保留）。
    assert response.status_code == 422, response.text
    # 非法手动值拒绝。
    response = client.put("/api/daily/model-profiles/assistant_primary",
                          json={**body, "model_context_tokens": -1})
    assert response.status_code == 422, response.text
    # 启动不因窗口未知被拒绝（0b）：当前保存的是 hard_fallback 档案。
    from app.main import create_app
    create_app()


# ── 前置修正 v2 遗留：API 校验上限与 v119 CHECK/前端一致 ────

def test_retain_count_api_bound_matches_schema(client):
    """v119 把 CHECK 放宽到 500 后，PATCH 校验必须同步（第一部分 E 项漏改）。"""
    _configure(client, "assistant_primary")
    _configure(client, "memory_processing")
    persona = _persona(client, label="上限测试人格")
    conv = _conversation(client, persona["id"])
    ok = client.patch(f"/api/daily/conversations/{conv['id']}", json={"retain_count": 500})
    assert ok.status_code == 200, ok.text
    bad = client.patch(f"/api/daily/conversations/{conv['id']}", json={"retain_count": 501})
    assert bad.status_code == 422, bad.text


# ── 2/4. 观测事件 + 线上行为（小规模端到端）──────────────────

def test_batch_stats_event_written(client, settings, monkeypatch):
    _configure(client, "assistant_primary")
    _configure(client, "memory_processing")
    monkeypatch.setattr(daily_model_io, "_request_model", _make_model())
    persona = _persona(client, label="观测测试人格")
    conv = _conversation(client, persona["id"])
    response = client.patch(f"/api/daily/conversations/{conv['id']}",
                            json={"retain_count": 10})
    assert response.status_code == 200, response.text
    for index in range(7):
        assert _send(client, conv["id"], f"观测消息 {index}", key=f"obs-key-{index}").status_code == 200
    response = client.post(f"/api/daily/conversations/{conv['id']}/distillations",
                           json={"intent": "manual"})
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "succeeded"
    conn = connect(settings.db_path)
    try:
        rows = conn.execute(
            "SELECT payload FROM daily_events WHERE type='daily.distillation.batch_stats' "
            "ORDER BY seq").fetchall()
    finally:
        conn.close()
    assert rows, "缺 batch_stats 观测事件"
    payload = json.loads(rows[0][0])
    for key in ("batch_id", "batch_index", "message_count", "output_kind", "atomic_count", "elapsed_ms"):
        assert key in payload, key
    assert payload["batch_index"] == 1 and payload["output_kind"] == "atomic"


# ── 3. 多份 T1 注入：排序、预算、排除、失效不注入 ────────────


# ── 1b. 工具记录不计入整理输入（空闲 / 手动模式验收）─────────

def _conn_first_turn(settings, conversation_id: str) -> str:
    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            "SELECT id FROM daily_turns WHERE conversation_id=? ORDER BY seq LIMIT 1",
            (conversation_id,)).fetchone()
        assert row is not None
        return str(row[0])
    finally:
        conn.close()


def _seed_tool_records(settings, turn_id: str, count: int, content_chars: int) -> None:
    from app.services import daily_turn_context as dtc
    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            "SELECT id FROM daily_turn_attempts WHERE turn_id=? "
            "ORDER BY attempt_no DESC LIMIT 1", (turn_id,)).fetchone()
        attempt_id = str(row[0])
        ordinal = dtc.next_ordinal(conn, turn_id, attempt_id)
        with tx(conn):
            dtc.record_item(
                conn, turn_id=turn_id, attempt_id=attempt_id, ordinal=ordinal,
                kind="tool_call_batch",
                payload={"content": None, "tool_calls": [
                    {"id": f"call-{i}", "type": "function",
                     "function": {"name": "save_memory",
                                  "arguments": json.dumps({"query": str(i)})}}
                    for i in range(count)]},
                trust_class="assistant_output", material_role="execution_state")
            for i in range(count):
                ordinal += 1
                dtc.record_item(
                    conn, turn_id=turn_id, attempt_id=attempt_id, ordinal=ordinal,
                    kind="tool_result",
                    payload={"tool_call_id": f"call-{i}", "content": "字" * content_chars},
                    trust_class="tool_data", material_role="execution_state",
                    call_id=f"call-{i}")
    finally:
        conn.close()


@pytest.mark.parametrize("mode", ["idle", "manual"])
def test_large_tool_transcript_does_not_consume_distillation_capacity(client, settings, monkeypatch, mode):
    """220 次工具调用继续留档，但不消耗T1请求容量。"""
    _configure(client, "assistant_primary")
    _configure(client, "memory_processing")
    monkeypatch.setattr(daily_model_io, "_request_model", _make_model())
    persona = _persona(client, label=f"压缩{mode}人格")
    conv = _conversation(client, persona["id"])
    body = {"distill_mode": mode, "retain_count": 10}
    if mode == "idle":
        body.update({"distill_idle_minutes": 10, "distill_idle_min_messages": 5})
    response = client.patch(f"/api/daily/conversations/{conv['id']}", json=body)
    assert response.status_code == 200, response.text
    for index in range(6):
        assert _send(client, conv["id"],
                     ("字" * 20000 if index == 0 else f"普通消息 {index}"),
                     key=f"cmp-key-{index}").status_code == 200
    turn_id = _conn_first_turn(settings, conv["id"])
    _seed_tool_records(settings, turn_id, count=220, content_chars=2000)
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            if mode == "idle":
                conn.execute(
                    "UPDATE daily_conversations SET distill_idle_anchor_at="
                    "strftime('%Y-%m-%dT%H:%M:%SZ','now','-30 minutes') WHERE id=?", (conv["id"],))
    finally:
        conn.close()
    response = client.post(f"/api/daily/conversations/{conv['id']}/distillations",
                           json={"intent": "auto" if mode == "idle" else "manual"})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["status"] == "succeeded", result
    # 工具记录不再计入输入，无须压缩；旧观测字段保留为False。
    conn = connect(settings.db_path)
    try:
        rows = conn.execute(
            "SELECT payload FROM daily_events WHERE type='daily.distillation.batch_stats' "
            "ORDER BY seq").fetchall()
    finally:
        conn.close()
    payloads = [json.loads(row[0]) for row in rows]
    assert all(item["output_kind"] == "atomic" for item in payloads), payloads


# ── 1c. 模型在中文正文里裸写双引号时的兜底解析 ───────────

def test_json_object_repairs_unescaped_quotes_in_chinese_text():
    # 2026-12-05 线上真实坏法：正文里直接写了英文双引号，字符串被提前截断。
    raw = (
        '```json\n'
        '{"items": [{"content": "她写词面匹配("惊醒"搜不到"吓醒")，还说了\\"这条哪句话\\"。", "domain": "work"}]}\n'
        '```'
    )
    parsed = dd._json_object(raw)
    assert parsed["items"][0]["content"] == '她写词面匹配("惊醒"搜不到"吓醒")，还说了"这条哪句话"。'


def test_json_object_keeps_valid_json_untouched():
    payload = {"items": [{"content": '他说"好"就走了', "domain": "life"}]}
    raw = "```json\n" + json.dumps(payload, ensure_ascii=False) + "\n```"
    assert dd._json_object(raw) == payload


def test_json_object_rejects_structurally_broken_output():
    with pytest.raises(json.JSONDecodeError):
        dd._json_object('{"items": [{"content": "好"}]')
