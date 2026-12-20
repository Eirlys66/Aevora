"""Provider-reported chat usage; missing cache metrics are never treated as zero."""
import json


def _number(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def normalize(usage):
    usage = usage if isinstance(usage, dict) else {}
    details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
    cached = _number(details.get("cached_tokens")) if isinstance(details, dict) else None
    if cached is None:
        cached = _number(usage.get("prompt_cache_hit_tokens"))
    if cached is None:
        cached = _number(usage.get("cached_tokens"))
    prompt = _number(usage.get("prompt_tokens", usage.get("input_tokens")))
    if prompt is not None and cached is not None and cached > prompt:
        cached = None
    return {"prompt_tokens": prompt, "cached_tokens": cached,
            "hit_ratio": cached / prompt if prompt and cached is not None else None}


def latest(conn, conversation_id):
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
        "SELECT created_at,payload FROM daily_events WHERE conversation_id=? AND turn_id=? "
        "AND type='daily.model.usage' ORDER BY seq", (conversation_id, turn["id"]),
    ).fetchall()
    if not rows:
        return None
    parsed = [(row["created_at"], json.loads(row["payload"])) for row in rows]
    attempt_id = turn["attempt_id"]
    if attempt_id and any(p.get("attempt_id") for _, p in parsed):
        parsed = [(ts, p) for ts, p in parsed if p.get("attempt_id") == attempt_id]
        if not parsed:
            return None
    requests = [{**normalize(payload), "measured_at": ts} for ts, payload in parsed]
    complete = all(r["cached_tokens"] is not None and r["prompt_tokens"] is not None for r in requests)
    prompt = sum(r["prompt_tokens"] for r in requests) if all(r["prompt_tokens"] is not None for r in requests) else None
    cached = sum(r["cached_tokens"] for r in requests) if complete else None
    return {"turn_id": turn["id"], "attempt_id": attempt_id, "attempt_no": int(turn["attempt_count"] or 1),
            "prompt_tokens": prompt, "cached_tokens": cached,
            "hit_ratio": cached / prompt if prompt and cached is not None else None,
            "complete": complete, "requests": requests}
