"""A2: Per-message usage aggregation, attempt isolation, cache edge cases, and O(1) batch query proof."""
from __future__ import annotations

import json
import httpx


def _sse_response(text: str, usage: dict):
    def _ev(obj):
        return ('data: ' + json.dumps(obj, ensure_ascii=False) + '\r\n\r\n').encode()
    return stream_response([
        _ev({'choices': [{'delta': {'content': text}, 'finish_reason': 'stop'}]}),
        _ev({'choices': [], 'usage': usage}),
        b'data: [DONE]\r\n\r\n',
    ])

import sqlite3
from contextlib import closing

from app.clock import utcnow_iso
from app.db import connect
from app.services import daily_conversations, daily_message_history, daily_usage
from test_daily_message_actions import action, page, response, send
from test_daily_stream import setup, transport, frame, stream_response  # noqa: F401


def test_normalize_supports_openai_deepseek_gemini_and_rejects_abnormal():
    # OpenAI / Gemini OpenAI-compat
    n1 = daily_usage.normalize({"prompt_tokens": 1000, "prompt_tokens_details": {"cached_tokens": 900}})
    assert n1 == {"prompt_tokens": 1000, "cached_tokens": 900, "uncached_tokens": 100, "hit_ratio": 0.9}

    # Gemini native field fallback
    n2 = daily_usage.normalize({"promptTokenCount": 2000, "cachedContentTokenCount": 1500})
    assert n2 == {"prompt_tokens": 2000, "cached_tokens": 1500, "uncached_tokens": 500, "hit_ratio": 0.75}

    # Missing cache is None (never 0)
    n3 = daily_usage.normalize({"prompt_tokens": 1200})
    assert n3["cached_tokens"] is None and n3["hit_ratio"] is None and n3["uncached_tokens"] is None

    # Explicit zero is 0 (0%)
    n4 = daily_usage.normalize({"prompt_tokens": 1200, "prompt_tokens_details": {"cached_tokens": 0}})
    assert n4["cached_tokens"] == 0 and n4["hit_ratio"] == 0.0 and n4["uncached_tokens"] == 1200

    # Abnormal cached > prompt -> unknown (None), never negative or >100%
    n5 = daily_usage.normalize({"prompt_tokens": 500, "cached_tokens": 800})
    assert n5["cached_tokens"] is None and n5["hit_ratio"] is None and n5["uncached_tokens"] is None

    # Negative values rejected
    n6 = daily_usage.normalize({"prompt_tokens": 500, "cached_tokens": -10})
    assert n6["cached_tokens"] is None and n6["hit_ratio"] is None


def test_aggregate_uses_weighted_sum_and_detects_partial_missing():
    # Weighted ratio: (1000 + 9000) / (10000 + 10000) = 0.50 (NOT average of 0.10 and 0.90 if weights differ)
    # Use unequal weights: req1 = 1000 (0 cached -> 0%), req2 = 9000 (9000 cached -> 100%) -> weighted = 90% (avg would be 50%)
    agg = daily_usage.aggregate_requests(
        [
            ("2026-12-22T00:00:01Z", {"prompt_tokens": 1000, "cached_tokens": 0, "model": "m1", "phase": "initial"}),
            ("2026-12-22T00:00:02Z", {"prompt_tokens": 9000, "cached_tokens": 9000, "model": "m1", "phase": "after_tools", "previous_tools": ["list_memories", "list_todos"]}),
        ],
        turn_id="t1", attempt_id="a1", attempt_no=1, is_replacement=False,
    )
    assert agg["prompt_tokens"] == 10000
    assert agg["last_prompt_tokens"] == 9000
    assert agg["cached_tokens"] == 9000
    assert agg["uncached_tokens"] == 1000
    assert agg["hit_ratio"] == 0.9
    assert agg["complete"] is True
    assert agg["cache_status"] == "known"
    assert agg["requests"][1]["previous_tools"] == ["list_memories", "list_todos"]

    # Partial missing: req1 has cache, req2 lacks cache -> complete=False, cache_status='partial', cached_tokens=None
    partial = daily_usage.aggregate_requests(
        [
            ("2026-12-22T00:00:01Z", {"prompt_tokens": 1000, "cached_tokens": 800, "model": "m1"}),
            ("2026-12-22T00:00:02Z", {"prompt_tokens": 2000, "model": "m1"}),
        ],
        turn_id="t1", attempt_id="a1", attempt_no=1,
    )
    assert partial["complete"] is False
    assert partial["cache_status"] == "partial"
    assert partial["cached_tokens"] is None
    assert partial["hit_ratio"] is None
    assert partial["known_cached_tokens"] == 800
    assert partial["known_cache_count"] == 1
    assert partial["known_hit_ratio"] == 800 / 3000
    assert partial["prompt_tokens"] == 3000


def test_edit_resend_isolates_usage_and_marks_is_replacement_while_retry_does_not(client, setup, transport, settings):
    conv_id = setup
    n = {"c": 0}

    def handler(req):
        n["c"] += 1
        if n["c"] == 1:
            return _sse_response("初次回复", usage={"prompt_tokens": 10000, "prompt_tokens_details": {"cached_tokens": 9000}})
        return _sse_response("编辑后回复", usage={"prompt_tokens": 10500, "prompt_tokens_details": {"cached_tokens": 8400}})

    transport(handler)
    send(client, conv_id, "第一问", "usage-k1-0001")
    msgs1 = page(client, conv_id)
    a1 = [m for m in msgs1 if m["role"] == "assistant"][-1]
    assert a1["usage"]["is_replacement"] is False
    assert a1["usage"]["prompt_tokens"] == 10000
    assert a1["usage"]["cached_tokens"] == 9000
    assert a1["usage"]["request_count"] == 1
    assert all("usage" not in m for m in msgs1 if m["role"] != "assistant")

    u1 = [m for m in msgs1 if m["role"] == "user"][-1]
    send(client, conv_id, "第一问修改", "usage-k1-edit", **action(u1, "edit_resend"))
    msgs2 = page(client, conv_id)
    a2 = [m for m in msgs2 if m["role"] == "assistant"][-1]
    assert a2["usage"]["is_replacement"] is True
    assert a2["usage"]["prompt_tokens"] == 10500
    assert a2["usage"]["cached_tokens"] == 8400
    assert a2["usage"]["request_count"] == 1  # Old attempt NOT mixed in!

    # Now verify ordinary failed retry (attempt_no=2, no edit_resend action) sets is_replacement=False and ignores failed attempt 1
    with closing(connect(settings.db_path)) as conn:
        now = utcnow_iso()
        turn_id = "turn_retry_iso_1"
        conn.execute(
            "INSERT INTO daily_turns (id, conversation_id, seq, status, attempt_count, idempotency_key, request_digest, user_message_id, created_at, updated_at) "
            "VALUES (?, ?, 999, 'completed', 2, 'retry-iso-key', 'digest-retry-1', ?, ?, ?)",
            (turn_id, conv_id, u1["id"], now, now),
        )
        conn.execute(
            "INSERT INTO daily_turn_attempts (id, turn_id, attempt_no, status, created_at, finished_at) VALUES (?,?,?,?,?,?)",
            ("att_fail_1", turn_id, 1, "failed", now, now),
        )
        conn.execute(
            "INSERT INTO daily_turn_attempts (id, turn_id, attempt_no, status, created_at, finished_at) VALUES (?,?,?,?,?,?)",
            ("att_ok_2", turn_id, 2, "completed", now, now),
        )
        conn.execute(
            "INSERT INTO daily_events (conversation_id, turn_id, type, payload, created_at) VALUES (?,?,?,?,?)",
            (conv_id, turn_id, "daily.model.usage", json.dumps({"attempt_id": "att_fail_1", "prompt_tokens": 99999, "cached_tokens": 0}), now),
        )
        conn.execute(
            "INSERT INTO daily_events (conversation_id, turn_id, type, payload, created_at) VALUES (?,?,?,?,?)",
            (conv_id, turn_id, "daily.model.usage", json.dumps({"attempt_id": "att_ok_2", "prompt_tokens": 3000, "cached_tokens": 2400}), now),
        )
        conn.commit()
        res = daily_usage.batch_for_turns(conn, conv_id, [turn_id])
        assert res[turn_id]["is_replacement"] is False
        assert res[turn_id]["attempt_no"] == 2
        assert res[turn_id]["prompt_tokens"] == 3000
        assert res[turn_id]["cached_tokens"] == 2400


def test_history_pagination_uses_o1_batch_queries_not_n_plus_1(client, setup, transport, settings):
    conv_id = setup
    transport(lambda req: _sse_response("短回复", usage={"prompt_tokens": 5000, "prompt_tokens_details": {"cached_tokens": 4500}}))
    for i in range(6):
        send(client, conv_id, f"消息 {i}", f"nplus1-key-{i:04d}")

    # Trace SQL queries executed during daily_usage.attach_messages for 1 turn vs 6 turns
    with closing(connect(settings.db_path)) as conn:
        msgs = daily_message_history.list_page(settings, conv_id, limit=60)["messages"]
        assistants = [m for m in msgs if m["role"] == "assistant"]
        assert len(assistants) == 6
        assert all(m.get("usage", {}).get("prompt_tokens") == 5000 for m in assistants)

        queries: list[str] = []
        conn.set_trace_callback(queries.append)
        daily_usage.batch_for_turns(conn, conv_id, [m["turn_id"] for m in assistants])
        conn.set_trace_callback(None)
        # Strictly 2 SQL queries regardless of page size (6 turns -> still 2 queries, ZERO N+1!)
        assert len(queries) == 2, f"Expected 2 batch queries, got {len(queries)}: {queries}"
