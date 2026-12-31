#!/usr/bin/env python3
"""Read-only offline evaluator for Batch B recall surface experiments (Exp 1 / 2 / 3).

Strictly opens SQLite in read-only mode (``mode=ro``), aligns diagnostics to the
winning completed ``attempt_id``, uses ONLY strictly past delivered turns for
repetition checks (zero future data leakage), and never prints chat or memory text.
Does not modify any online recall behavior or database state.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import sqlite3
from typing import Any


def load_aligned_shadow_turns(
    db_path: Path,
    *,
    since: str | None = None,
    until: str | None = None,
    turn_kind: str = "user",
) -> tuple[list[dict[str, Any]], dict[str, int]]:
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
        if turn_kind:
            where.append("COALESCE(t.turn_kind, 'user') = ?")
            params.append(turn_kind)

        rows = con.execute(
            f"""
            SELECT t.id AS turn_id, t.conversation_id, COALESCE(t.turn_kind, 'user') AS turn_kind,
                   t.created_at, c.persona_id, a.id AS winning_attempt_id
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

        turn_map = {str(r["turn_id"]): dict(r) for r in rows}
        tids = list(turn_map.keys())
        diag_by_att: dict[tuple[str, str], dict[str, Any]] = {}
        latest_diag: dict[str, dict[str, Any]] = {}

        for i in range(0, len(tids), 500):
            batch = tids[i:i + 500]
            marks = ",".join("?" * len(batch))
            for ev in con.execute(
                f"SELECT turn_id, payload FROM daily_events "
                f"WHERE turn_id IN ({marks}) AND type='daily.memory_recall.diagnostics' ORDER BY seq ASC",
                batch,
            ):
                try:
                    pl = json.loads(ev["payload"] or "{}")
                except ValueError:
                    continue
                sh = next((s for s in (pl.get("stages") or []) if isinstance(s, dict) and s.get("stage") == "shadow_v2"), None)
                if not sh:
                    continue
                tid_s = str(ev["turn_id"])
                latest_diag[tid_s] = sh
                att_id = str(sh.get("attempt_id") or "")
                if att_id:
                    diag_by_att[(tid_s, att_id)] = sh
    finally:
        con.close()

    aligned: list[dict[str, Any]] = []
    meta = {"completed_turns": len(turn_map), "aligned_ok": 0, "unaligned": 0, "incomplete": 0}
    for tid, tm in turn_map.items():
        watt = str(tm.get("winning_attempt_id") or "")
        sh = diag_by_att.get((tid, watt)) if watt else latest_diag.get(tid)
        if not sh:
            if tid in latest_diag:
                meta["unaligned"] += 1
            continue
        if sh.get("status") != "ok":
            meta["incomplete"] += 1
            continue
        meta["aligned_ok"] += 1
        aligned.append({"turn": tm, "shadow": sh})
    return aligned, meta


def evaluate_experiments(
    aligned_turns: list[dict[str, Any]],
    *,
    exp1: bool = False,
    exp2: bool = False,
    exp3_mode: str | None = None,
    split_index: int | None = None,
) -> dict[str, Any]:
    """Run offline Batch B experiments on aligned shadow turns (zero future data leakage)."""
    delivered_hist: dict[str, list[set[str]]] = defaultdict(list)
    v1_selected = 0
    v1_sent = 0
    v2_selected = 0
    exp_selected = 0
    filtered: list[dict[str, Any]] = []
    by_reason: Counter[str] = Counter()
    dev_filtered = 0
    holdout_filtered = 0

    for idx, entry in enumerate(aligned_turns):
        tm = entry["turn"]
        sh = entry["shadow"]
        pid = str(tm["persona_id"])
        v1_ids = list(sh.get("v1_ids") or [])
        v2_ids = list(sh.get("v2_ids") or [])
        v1_sent_ids = list(sh.get("v1_actually_sent_ids") or [])
        if v1_ids:
            v1_selected += 1
        if v1_sent_ids:
            v1_sent += 1
        if v2_ids:
            v2_selected += 1

        cands = {c["atomic_memory_id"]: c for c in (sh.get("candidates") or []) if isinstance(c, dict) and c.get("atomic_memory_id")}
        prev50_counts = Counter(aid for s in delivered_hist[pid][-50:] for aid in s)

        if v2_ids:
            aid = v2_ids[0]
            c = cands.get(aid) or {}
            p_sc = c.get("passage_score")
            c_sc = c.get("cue_score")
            c_mg = float(c.get("cue_margin") or 0.0)
            kw = bool(c.get("keyword_hit"))
            q_mode = str(sh.get("query_mode") or "current")
            rtr = bool(sh.get("router_recall"))
            v2_r = str(c.get("v2_reason") or "")
            src = str(c.get("source") or "")
            has_weak_rej = any(
                x.get("source") == "weak_topic" and x.get("v2_decision") == "rejected"
                for x in (sh.get("candidates") or [])
                if isinstance(x, dict)
            )

            reject_reason: str | None = None
            if exp1 and src == "weak_topic" and not kw:
                if v2_r == "cue_with_passage_support" and (p_sc is None or float(p_sc) < 0.60) and c_mg < 0.045:
                    reject_reason = "exp1_low_passage_generic_cue"
                elif v2_r == "short_dual_support" and (p_sc is None or float(p_sc) < 0.68 or c_sc is None or float(c_sc) < 0.62):
                    reject_reason = "exp1_short_generic"
            if reject_reason is None and exp2 and src == "recent_important":
                if has_weak_rej and not (kw and p_sc is not None and float(p_sc) >= 0.62):
                    reject_reason = "exp2_no_backfill_after_weak_reject"
                elif q_mode == "short" and not kw and (p_sc is None or float(p_sc) < 0.65):
                    reject_reason = "exp2_recent_short_weak"
            if reject_reason is None and exp3_mode and not kw and q_mode not in ("anaphora", "anaphoric") and not rtr and prev50_counts[aid] > 0:
                if exp3_mode == "prev50_any":
                    reject_reason = "exp3_repeat_prev50"
                elif exp3_mode == "prev50_weak" and (p_sc is None or float(p_sc) < 0.65):
                    reject_reason = "exp3_repeat_prev50_weak"

            if reject_reason is not None:
                by_reason[reject_reason] += 1
                filtered.append({
                    "index": idx,
                    "created_at": tm["created_at"],
                    "query_mode": q_mode,
                    "router_recall": rtr,
                    "reason": reject_reason,
                    "v2_reason": v2_r,
                    "source": src,
                    "passage_score": p_sc,
                    "cue_score": c_sc,
                })
                if split_index is not None:
                    if idx < split_index:
                        dev_filtered += 1
                    else:
                        holdout_filtered += 1
            else:
                exp_selected += 1

        # Strictly update past history AFTER evaluating current turn
        delivered_hist[pid].append(set(v1_sent_ids))

    return {
        "total_turns": len(aligned_turns),
        "v1_selected": v1_selected,
        "v1_actually_sent": v1_sent,
        "v2_selected": v2_selected,
        "exp_selected": exp_selected,
        "filtered_vs_v2": len(filtered),
        "dev_filtered": dev_filtered if split_index is not None else None,
        "holdout_filtered": holdout_filtered if split_index is not None else None,
        "by_reason": dict(by_reason),
        "v2_post_revalidate_status": "unknown",
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Read-only offline Batch B recall evaluator.")
    ap.add_argument("--db", required=True, type=Path)
    ap.add_argument("--since", default="2026-12-22T00:00:00Z")
    ap.add_argument("--until", default=None)
    ap.add_argument("--split", type=int, default=300)
    ap.add_argument("--json-out", type=Path, default=None)
    args = ap.parse_args()

    aligned, meta = load_aligned_shadow_turns(args.db, since=args.since, until=args.until, turn_kind="user")
    split_idx = args.split if 0 < args.split < len(aligned) else None
    configs = [
        ("v2_baseline", dict()),
        ("exp1_topic_specificity", dict(exp1=True)),
        ("exp2_recent_backfill_guard", dict(exp2=True)),
        ("exp3a_repeat_prev50_any", dict(exp3_mode="prev50_any")),
        ("exp3b_repeat_prev50_weak", dict(exp3_mode="prev50_weak")),
        ("exp1_plus_exp2", dict(exp1=True, exp2=True)),
        ("exp1_plus_exp2_plus_exp3b", dict(exp1=True, exp2=True, exp3_mode="prev50_weak")),
    ]
    out = {
        "alignment": meta,
        "split_index": split_idx,
        "experiments": {name: evaluate_experiments(aligned, split_index=split_idx, **kw) for name, kw in configs},
    }
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
