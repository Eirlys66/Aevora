"""Provider-reported chat usage; missing cache metrics are never treated as zero."""
from __future__ import annotations

import json
from typing import Any


def _number(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def normalize(usage: Any) -> dict[str, Any]:
    usage = usage if isinstance(usage, dict) else {}
    details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
    cached = _number(details.get("cached_tokens")) if isinstance(details, dict) else None
    if cached is None:
        cached = _number(usage.get("prompt_cache_hit_tokens"))
    if cached is None:
        cached = _number(usage.get("cached_tokens"))
    if cached is None:
        cached = _number(usage.get("cachedContentTokenCount"))
    prompt = _number(usage.get("prompt_tokens", usage.get("input_tokens", usage.get("promptTokenCount"))))
    if prompt is not None and cached is not None and cached > prompt:
        cached = None
    uncached = (prompt - cached) if (prompt is not None and cached is not None) else None
    hit_ratio = (cached / prompt) if (prompt and cached is not None) else None
    return {
        "prompt_tokens": prompt,
        "cached_tokens": cached,
        "uncached_tokens": uncached,
        "hit_ratio": hit_ratio,
    }


def _build_request_entry(index: int, ts: str, payload: dict[str, Any]) -> dict[str, Any]:
    norm = normalize(payload)
    raw_prev = payload.get("previous_tools")
    prev_tools = [str(t) for t in raw_prev if isinstance(t, str) and t.strip()] if isinstance(raw_prev, list) else []
    phase = str(payload.get("phase") or "").strip() or None
    model = str(payload.get("model") or "").strip() or None
    effort = str(payload.get("reasoning_effort") or "").strip() or None
    return {
        "index": index,
        "phase": phase,
        "previous_tools": prev_tools,
        "prompt_tokens": norm["prompt_tokens"],
        "cached_tokens": norm["cached_tokens"],
        "uncached_tokens": norm["uncached_tokens"],
        "hit_ratio": norm["hit_ratio"],
        "model": model,
        "reasoning_effort": effort,
        "measured_at": ts,
    }


def aggregate_requests(
    parsed: list[tuple[str, dict[str, Any]]],
    *,
    turn_id: str,
    attempt_id: str | None,
    attempt_no: int,
    is_replacement: bool = False,
) -> dict[str, Any] | None:
    if not parsed:
        return None
    requests = [_build_request_entry(idx, ts, payload) for idx, (ts, payload) in enumerate(parsed, 1)]
    all_prompt = all(r["prompt_tokens"] is not None for r in requests)
    known_cache_count = sum(1 for r in requests if r["cached_tokens"] is not None)
    complete = all_prompt and known_cache_count == len(requests)
    prompt = sum(r["prompt_tokens"] for r in requests) if all_prompt else None
    known_cached = sum(r["cached_tokens"] for r in requests if r["cached_tokens"] is not None) if known_cache_count > 0 else None
    known_hit_ratio = (known_cached / prompt) if (prompt and known_cached is not None) else None
    cached = known_cached if complete else None
    uncached = (prompt - cached) if (prompt is not None and cached is not None) else None
    hit_ratio = (cached / prompt) if (prompt and cached is not None) else None
    if complete:
        cache_status = "known"
    elif known_cache_count > 0:
        cache_status = "partial"
    elif all_prompt:
        cache_status = "missing"
    else:
        cache_status = "unknown"
    last_req = requests[-1]
    model = last_req["model"] or next((r["model"] for r in reversed(requests) if r["model"]), None)
    effort = last_req["reasoning_effort"] or next((r["reasoning_effort"] for r in reversed(requests) if r["reasoning_effort"]), None)
    return {
        "turn_id": turn_id,
        "attempt_id": attempt_id,
        "attempt_no": attempt_no,
        "is_replacement": bool(is_replacement),
        "model": model,
        "reasoning_effort": effort,
        "request_count": len(requests),
        "last_prompt_tokens": last_req["prompt_tokens"],
        "prompt_tokens": prompt,
        "cached_tokens": cached,
        "uncached_tokens": uncached,
        "hit_ratio": hit_ratio,
        "known_cached_tokens": known_cached,
        "known_cache_count": known_cache_count,
        "known_hit_ratio": known_hit_ratio,
        "complete": complete,
        "cache_status": cache_status,
        "requests": requests,
    }


def _filter_attempt_events(
    parsed: list[tuple[str, dict[str, Any]]],
    attempt_id: str | None,
    attempt_no: int,
    total_attempts: int,
) -> list[tuple[str, dict[str, Any]]]:
    if not parsed:
        return []
    if attempt_id and any(p.get("attempt_id") for _, p in parsed):
        return [(ts, p) for ts, p in parsed if p.get("attempt_id") == attempt_id]
    # Legacy events without attempt_id: only attribute when the turn had a single attempt.
    if attempt_no <= 1 and total_attempts <= 1:
        return parsed
    return []


def batch_for_turns(conn, conversation_id: str, turn_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Batch-load per-turn usage summaries for a single page of visible assistant messages (2 SQL queries total)."""
    unique_ids = list(dict.fromkeys(tid for tid in turn_ids if tid))
    if not unique_ids:
        return {}
    marks = ",".join("?" * len(unique_ids))

    # Query 1: winning completed attempt + replacement action + total attempt count per turn
    attempt_rows = conn.execute(
        "SELECT a.id AS attempt_id, a.turn_id, a.attempt_no, a.status, ma.action AS action_kind "
        "FROM daily_turn_attempts a "
        "LEFT JOIN daily_message_actions ma ON ma.attempt_id = a.id "
        f"WHERE a.turn_id IN ({marks}) "
        "ORDER BY a.turn_id, a.attempt_no DESC, a.rowid DESC",
        unique_ids,
    ).fetchall()

    winning: dict[str, dict[str, Any]] = {}
    attempt_counts: dict[str, int] = {}
    for row in attempt_rows:
        tid = str(row["turn_id"])
        attempt_counts[tid] = attempt_counts.get(tid, 0) + 1
        if tid not in winning and row["status"] == "completed":
            winning[tid] = dict(row)

    # Fallback for turns without a completed attempt row (e.g. legacy pre-attempts data)
    for row in attempt_rows:
        tid = str(row["turn_id"])
        if tid not in winning:
            winning[tid] = dict(row)

    # Query 2: all daily.model.usage events for ONLY this conversation and ONLY these turn_ids
    event_rows = conn.execute(
        "SELECT turn_id, created_at, payload FROM daily_events "
        f"WHERE conversation_id=? AND type='daily.model.usage' AND turn_id IN ({marks}) "
        "ORDER BY turn_id, seq",
        [conversation_id, *unique_ids],
    ).fetchall()

    grouped: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for row in event_rows:
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict):
            grouped.setdefault(str(row["turn_id"]), []).append((str(row["created_at"]), payload))

    out: dict[str, dict[str, Any]] = {}
    for tid in unique_ids:
        raw_events = grouped.get(tid)
        if not raw_events:
            continue
        meta = winning.get(tid)
        attempt_id = str(meta["attempt_id"]) if meta and meta.get("attempt_id") else None
        attempt_no = int(meta["attempt_no"]) if meta and meta.get("attempt_no") else 1
        total_attempts = attempt_counts.get(tid, 1)
        filtered = _filter_attempt_events(raw_events, attempt_id, attempt_no, total_attempts)
        if not filtered:
            continue
        action_kind = str(meta.get("action_kind") or "") if meta else ""
        is_replacement = action_kind in {"edit_resend", "regenerate"} or any(
            bool(p.get("is_replacement")) for _, p in filtered
        )
        summary = aggregate_requests(
            filtered,
            turn_id=tid,
            attempt_id=attempt_id,
            attempt_no=attempt_no,
            is_replacement=is_replacement,
        )
        if summary is not None:
            out[tid] = summary
    return out


def attach_messages(conn, conversation_id: str, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Attach batch-loaded usage summaries onto visible assistant messages in-place."""
    turn_ids = [str(m["turn_id"]) for m in messages if m.get("role") == "assistant" and m.get("turn_id")]
    if not turn_ids:
        return messages
    by_turn = batch_for_turns(conn, conversation_id, turn_ids)
    for message in messages:
        if message.get("role") == "assistant":
            usage = by_turn.get(str(message.get("turn_id") or ""))
            if usage is not None:
                message["usage"] = usage
    return messages


def latest(conn, conversation_id: str) -> dict[str, Any] | None:
    turn = conn.execute(
        "SELECT t.id, t.attempt_count, "
        "(SELECT a.id FROM daily_turn_attempts a WHERE a.turn_id=t.id AND a.attempt_no=t.attempt_count "
        " ORDER BY a.rowid DESC LIMIT 1) AS attempt_id "
        "FROM daily_turns t WHERE t.conversation_id=? ORDER BY t.seq DESC LIMIT 1",
        (conversation_id,),
    ).fetchone()
    if turn is None:
        return None
    rows = conn.execute(
        "SELECT created_at, payload FROM daily_events WHERE conversation_id=? AND turn_id=? "
        "AND type='daily.model.usage' ORDER BY seq",
        (conversation_id, turn["id"]),
    ).fetchall()
    if not rows:
        return None
    parsed: list[tuple[str, dict[str, Any]]] = []
    for row in rows:
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict):
            parsed.append((str(row["created_at"]), payload))
    attempt_id = turn["attempt_id"]
    attempt_no = int(turn["attempt_count"] or 1)
    if attempt_id and any(p.get("attempt_id") for _, p in parsed):
        parsed = [(ts, p) for ts, p in parsed if p.get("attempt_id") == attempt_id]
    if not parsed:
        return None
    action_row = None
    if attempt_id:
        action_row = conn.execute(
            "SELECT action FROM daily_message_actions WHERE attempt_id=?", (attempt_id,)
        ).fetchone()
    is_replacement = (action_row is not None and action_row["action"] in {"edit_resend", "regenerate"}) or any(
        bool(p.get("is_replacement")) for _, p in parsed
    )
    return aggregate_requests(
        parsed,
        turn_id=str(turn["id"]),
        attempt_id=attempt_id,
        attempt_no=attempt_no,
        is_replacement=is_replacement,
    )
