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
        "SELECT id FROM daily_turns WHERE conversation_id=? ORDER BY seq DESC LIMIT 1",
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
    requests = []
    for row in rows:
        payload = json.loads(row["payload"])
        requests.append({**normalize(payload), "measured_at": row["created_at"]})
    complete = all(r["cached_tokens"] is not None and r["prompt_tokens"] is not None for r in requests)
    prompt = sum(r["prompt_tokens"] for r in requests) if all(r["prompt_tokens"] is not None for r in requests) else None
    cached = sum(r["cached_tokens"] for r in requests) if complete else None
    return {"turn_id": turn["id"], "prompt_tokens": prompt, "cached_tokens": cached,
            "hit_ratio": cached / prompt if prompt and cached is not None else None,
            "complete": complete, "requests": requests}
