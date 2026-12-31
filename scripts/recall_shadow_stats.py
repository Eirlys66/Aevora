#!/usr/bin/env python3
"""Read-only statistical summary & diff-index tool for V1/V2 surface shadow evaluation.

Opens the SQLite database strictly in read-only mode (``mode=ro``), never writes
to the database, never calls external models, and never prints chat or memory text.

Usage:
  python3 scripts/recall_shadow_stats.py --db /opt/Aevora/data/aevora.db --since 2026-12-23
  python3 scripts/recall_shadow_stats.py --db /opt/Aevora/data/aevora.db --turn-kind user \
      --json-out audit/shadow_summary.json --diff-index-out audit/shadow_diffs.json
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import statistics
import sys
from collections import Counter
from pathlib import Path
from typing import Any


def _pct(num: int, den: int) -> float:
    return round(100.0 * num / den, 2) if den > 0 else 0.0


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(round((len(s) - 1) * p))))
    return round(s[idx], 3)


def analyze_shadow_db(
    db_path: Path,
    *,
    since: str | None = None,
    until: str | None = None,
    persona_id: str | None = None,
    turn_kind: str | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    uri = f"file:{db_path.resolve()}?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    con.row_factory = sqlite3.Row
    try:
        where = ["t.status = 'completed'"]
        params: list[Any] = []
        if since:
            where.append("t.created_at >= ?")
            params.append(since)
        if until:
            where.append("t.created_at < ?")
            params.append(until)
        if persona_id:
            where.append("c.persona_id = ?")
            params.append(persona_id)
        if turn_kind:
            where.append("COALESCE(t.turn_kind, 'user') = ?")
            params.append(turn_kind)

        turn_rows = con.execute(
            f"""
            SELECT t.id AS turn_id, t.conversation_id, COALESCE(t.turn_kind, 'user') AS turn_kind,
                   t.created_at, c.persona_id,
                   a.id AS winning_attempt_id
            FROM daily_turns t
            JOIN daily_conversations c ON c.id = t.conversation_id
            LEFT JOIN daily_turn_attempts a ON a.turn_id = t.id AND a.status = 'completed'
                AND a.attempt_no = (
                    SELECT MAX(a2.attempt_no) FROM daily_turn_attempts a2
                    WHERE a2.turn_id = t.id AND a2.status = 'completed'
                )
            WHERE {' AND '.join(where)}
            ORDER BY t.created_at ASC, t.seq ASC
            """,
            params,
        ).fetchall()

        turn_map = {str(r["turn_id"]): dict(r) for r in turn_rows}
        if not turn_map:
            return _empty_summary(db_path), []

        # Align diagnostics to the winning completed attempt_id per turn_id
        # (falling back to latest diagnostics only when a turn has no attempt rows).
        tids = list(turn_map.keys())
        diag_by_turn_att: dict[tuple[str, str], tuple[dict[str, Any], int]] = {}
        latest_diag: dict[str, tuple[dict[str, Any], int]] = {}
        total_diag_bytes = 0
        total_shadow_bytes = 0

        for i in range(0, len(tids), 500):
            batch = tids[i:i + 500]
            marks = ",".join("?" * len(batch))
            ev_rows = con.execute(
                f"""
                SELECT seq, turn_id, payload
                FROM daily_events
                WHERE turn_id IN ({marks}) AND type = 'daily.memory_recall.diagnostics'
                ORDER BY seq ASC
                """,
                batch,
            ).fetchall()
            for r in ev_rows:
                raw = str(r["payload"] or "")
                raw_bytes = len(raw.encode("utf-8"))
                total_diag_bytes += raw_bytes
                try:
                    pl = json.loads(raw)
                except ValueError:
                    continue
                tid_s = str(r["turn_id"])
                latest_diag[tid_s] = (pl, raw_bytes)
                stages = pl.get("stages") or []
                sh = next((st for st in stages if isinstance(st, dict) and st.get("stage") == "shadow_v2"), None)
                att_id = str((sh or {}).get("attempt_id") or "")
                if att_id:
                    diag_by_turn_att[(tid_s, att_id)] = (pl, raw_bytes)
    finally:
        con.close()

    outcomes = Counter()
    by_query_mode: dict[str, Counter] = {}
    by_turn_kind: dict[str, Counter] = {}
    by_persona: dict[str, Counter] = {}
    by_v1_mode = Counter()
    by_v2_mode = Counter()

    shadow_records = 0
    complete_records = 0
    error_records = 0
    skipped_v2_active = 0
    v1_surfaced_turns = 0
    v1_actually_sent_turns = 0
    v2_surfaced_turns = 0
    v1_total_tokens = 0
    v2_total_tokens = 0
    v1_post_removed_turns = 0
    unaligned_shadow_only = 0
    latest_differed_from_winning = 0
    fallback_no_attempt_rows = 0
    latencies: list[float] = []
    diff_index: list[dict[str, Any]] = []

    for tid, tmeta in turn_map.items():
        watt = str(tmeta.get("winning_attempt_id") or "")
        latest_entry = latest_diag.get(tid)
        if watt:
            diag_entry = diag_by_turn_att.get((tid, watt))
            if not diag_entry:
                if latest_entry:
                    l_stages = latest_entry[0].get("stages") or []
                    if any(isinstance(st, dict) and st.get("stage") == "shadow_v2" for st in l_stages):
                        unaligned_shadow_only += 1
                continue
            if latest_entry:
                l_stages = latest_entry[0].get("stages") or []
                l_sh = next((st for st in l_stages if isinstance(st, dict) and st.get("stage") == "shadow_v2"), None)
                if l_sh and str(l_sh.get("attempt_id") or "") != watt:
                    latest_differed_from_winning += 1
        else:
            diag_entry = latest_entry
            if not diag_entry:
                continue
            fallback_no_attempt_rows += 1
        pl, _ = diag_entry
        stages = pl.get("stages") or []
        shadow = next((st for st in stages if isinstance(st, dict) and st.get("stage") == "shadow_v2"), None)
        if not shadow:
            continue

        shadow_records += 1
        total_shadow_bytes += len(json.dumps(shadow, ensure_ascii=False).encode("utf-8"))
        status = str(shadow.get("status") or "")
        outcome = str(shadow.get("outcome") or "unknown")
        q_mode = str(shadow.get("query_mode") or "unknown")
        tk = str(shadow.get("turn_kind") or tmeta["turn_kind"] or "user")
        pid = str(shadow.get("persona_id") or tmeta["persona_id"] or "unknown")

        if status == "skipped_v2_active":
            skipped_v2_active += 1
            continue
        if status == "error" or outcome == "shadow_error":
            error_records += 1
            outcomes["shadow_error"] += 1
            continue
        if status == "ok":
            complete_records += 1

        outcomes[outcome] += 1
        by_query_mode.setdefault(q_mode, Counter())[outcome] += 1
        by_turn_kind.setdefault(tk, Counter())[outcome] += 1
        by_persona.setdefault(pid, Counter())[outcome] += 1

        v1_ids = list(shadow.get("v1_ids") or [])
        v2_ids = list(shadow.get("v2_ids") or [])
        if v1_ids:
            v1_surfaced_turns += 1
            by_v1_mode[str(shadow.get("v1_mode") or "unknown")] += 1
        if v2_ids:
            v2_surfaced_turns += 1
            by_v2_mode[str(shadow.get("v2_mode") or "unknown")] += 1

        v1_tok = int(shadow.get("v1_tokens") or 0)
        v2_tok = int(shadow.get("v2_tokens") or 0)
        v1_total_tokens += v1_tok
        v2_total_tokens += v2_tok

        if shadow.get("v1_actually_sent_ids"):
            v1_actually_sent_turns += 1
        if shadow.get("v1_post_revalidate_removed"):
            v1_post_removed_turns += 1

        if shadow.get("shadow_elapsed_ms") is not None:
            latencies.append(float(shadow["shadow_elapsed_ms"]))

        if outcome in {"v1_only", "v2_only", "different_selection"}:
            diff_index.append({
                "turn_id": tid,
                "attempt_id": shadow.get("attempt_id"),
                "persona_id": pid,
                "turn_kind": tk,
                "created_at": tmeta["created_at"],
                "query_mode": q_mode,
                "router_recall": shadow.get("router_recall"),
                "outcome": outcome,
                "v1_mode": shadow.get("v1_mode"),
                "v2_mode": shadow.get("v2_mode"),
                "v1_ids": v1_ids,
                "v2_ids": v2_ids,
                "v1_actually_sent_ids": shadow.get("v1_actually_sent_ids") or [],
                "v1_post_revalidate_removed": shadow.get("v1_post_revalidate_removed") or [],
                "token_delta": v2_tok - v1_tok,
                "candidates": shadow.get("candidates") or [],
            })

    evaluated = shadow_records - skipped_v2_active - error_records
    agreed = outcomes["same_selection"] + outcomes["both_empty"]

    summary = {
        "db_path": str(db_path),
        "filters": {"since": since, "until": until, "persona_id": persona_id, "turn_kind": turn_kind},
        "total_valid_completed_turns": len(turn_map),
        "shadow_records_total": shadow_records,
        "alignment": {
            "mode": "winning_completed_attempt_id",
            "unaligned_shadow_only": unaligned_shadow_only,
            "latest_differed_from_winning": latest_differed_from_winning,
            "fallback_no_attempt_rows": fallback_no_attempt_rows,
        },
        "v1_actually_sent_turns": v1_actually_sent_turns,
        "v2_post_revalidate_status": "unknown",
        "shadow_evaluated_turns": evaluated,
        "shadow_complete_records": complete_records,
        "shadow_error_records": error_records,
        "shadow_skipped_v2_active": skipped_v2_active,
        "complete_rate_pct": _pct(complete_records, shadow_records),
        "error_rate_pct": _pct(error_records, shadow_records),
        "v1_surfaced_turns": v1_surfaced_turns,
        "v2_surfaced_turns": v2_surfaced_turns,
        "v1_surface_rate_pct": _pct(v1_surfaced_turns, evaluated),
        "v2_surface_rate_pct": _pct(v2_surfaced_turns, evaluated),
        "agreement_rate_pct": _pct(agreed, evaluated),
        "outcomes": dict(outcomes),
        "v2_filtered_count": outcomes["v1_only"],
        "v2_added_count": outcomes["v2_only"],
        "v2_replaced_count": outcomes["different_selection"],
        "v1_post_revalidate_removed_turns": v1_post_removed_turns,
        "by_v1_mode": dict(by_v1_mode),
        "by_v2_mode": dict(by_v2_mode),
        "by_query_mode": {k: dict(v) for k, v in sorted(by_query_mode.items())},
        "by_turn_kind": {k: dict(v) for k, v in sorted(by_turn_kind.items())},
        "by_persona": {k: dict(v) for k, v in sorted(by_persona.items())},
        "v1_total_tokens_est": v1_total_tokens,
        "v2_total_tokens_est": v2_total_tokens,
        "estimated_token_delta": v2_total_tokens - v1_total_tokens,
        "shadow_elapsed_p50_ms": round(statistics.median(latencies), 3) if latencies else 0.0,
        "shadow_elapsed_p95_ms": _percentile(latencies, 0.95),
        "shadow_payload_bytes": total_shadow_bytes,
        "total_diag_event_bytes": total_diag_bytes,
        "audit_note": (
            "Fewer surfaced memories does NOT automatically equal higher accuracy. "
            "Use --diff-index-out for independent human auditing of relevance and natural association retention."
        ),
    }
    return summary, diff_index


def _empty_summary(db_path: Path) -> dict[str, Any]:
    return {
        "db_path": str(db_path),
        "total_valid_completed_turns": 0,
        "shadow_records_total": 0,
        "shadow_evaluated_turns": 0,
        "complete_rate_pct": 0.0,
        "error_rate_pct": 0.0,
        "v1_surface_rate_pct": 0.0,
        "v2_surface_rate_pct": 0.0,
        "agreement_rate_pct": 0.0,
        "outcomes": {},
        "v2_filtered_count": 0,
        "v2_added_count": 0,
        "v2_replaced_count": 0,
        "estimated_token_delta": 0,
        "shadow_elapsed_p50_ms": 0.0,
        "shadow_elapsed_p95_ms": 0.0,
        "shadow_payload_bytes": 0,
        "total_diag_event_bytes": 0,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only V1/V2 surface shadow evaluation statistics.")
    parser.add_argument("--db", required=True, help="Path to SQLite database (opened strictly read-only).")
    parser.add_argument("--since", help="ISO UTC lower bound on turn created_at (inclusive).")
    parser.add_argument("--until", help="ISO UTC upper bound on turn created_at (exclusive).")
    parser.add_argument("--persona-id", help="Filter by persona_id.")
    parser.add_argument("--turn-kind", help="Filter by turn_kind (e.g. user, autonomous_wake, cognition_introspect).")
    parser.add_argument("--json-out", help="Optional path to write anonymous summary JSON.")
    parser.add_argument("--diff-index-out", help="Optional path to write differing-turn index JSON for human audit.")
    args = parser.parse_args(argv)

    db_path = Path(args.db)
    if not db_path.is_file():
        print(f"Error: database not found: {db_path}", file=sys.stderr)
        return 2

    summary, diff_index = analyze_shadow_db(
        db_path,
        since=args.since,
        until=args.until,
        persona_id=args.persona_id,
        turn_kind=args.turn_kind,
    )

    print("=== V1/V2 Background Surface Shadow Evaluation Summary (Read-Only) ===")
    print(f"  Valid completed turns : {summary['total_valid_completed_turns']}")
    print(f"  Shadow records        : {summary['shadow_records_total']} (evaluated={summary['shadow_evaluated_turns']}, complete={summary['complete_rate_pct']}%, error={summary['error_rate_pct']}%)")
    print(f"  V1 surface rate       : {summary.get('v1_surfaced_turns', 0)}/{summary['shadow_evaluated_turns']} ({summary['v1_surface_rate_pct']}%)")
    print(f"  V2 surface rate       : {summary.get('v2_surfaced_turns', 0)}/{summary['shadow_evaluated_turns']} ({summary['v2_surface_rate_pct']}%)")
    print(f"  V1/V2 agreement rate  : {summary['agreement_rate_pct']}% | outcomes={summary['outcomes']}")
    print(f"  V2 filtered (v1_only) : {summary['v2_filtered_count']} | V2 added (v2_only): {summary['v2_added_count']} | Replaced: {summary['v2_replaced_count']}")
    print(f"  Est. token delta      : {summary['estimated_token_delta']:+d} (V1={summary.get('v1_total_tokens_est', 0)}, V2={summary.get('v2_total_tokens_est', 0)})")
    print(f"  Shadow latency        : P50={summary['shadow_elapsed_p50_ms']} ms, P95={summary['shadow_elapsed_p95_ms']} ms")
    print(f"  Storage footprint     : shadow={summary['shadow_payload_bytes']} B (total diag events={summary['total_diag_event_bytes']} B)")
    if summary.get("by_query_mode"):
        print(f"  By query_mode         : {summary['by_query_mode']}")
    if summary.get("by_v1_mode") or summary.get("by_v2_mode"):
        print(f"  By mode (V1 / V2)     : V1={summary.get('by_v1_mode')} | V2={summary.get('by_v2_mode')}")

    if args.json_out:
        out_p = Path(args.json_out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"  Wrote summary JSON    : {out_p}")
    if args.diff_index_out:
        diff_p = Path(args.diff_index_out)
        diff_p.parent.mkdir(parents=True, exist_ok=True)
        diff_p.write_text(json.dumps(diff_index, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"  Wrote diff index ({len(diff_index)}) : {diff_p}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
