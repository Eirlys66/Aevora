"""Tests for winning-attempt alignment in recall_shadow_stats.py and Batch B offline evaluator."""
import importlib.util
import json
import sqlite3
from pathlib import Path


def _load_script(name: str):
    repo_root = Path(__file__).resolve().parents[2]
    path = repo_root / "scripts" / name
    spec = importlib.util.spec_from_file_location(name.replace(".py", ""), path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _make_shadow_db(tmp_path: Path) -> Path:
    db = tmp_path / "shadow_align.db"
    con = sqlite3.connect(db)
    con.executescript("""
        CREATE TABLE daily_conversations (id TEXT PRIMARY KEY, persona_id TEXT NOT NULL);
        CREATE TABLE daily_turns (
            id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, status TEXT NOT NULL,
            turn_kind TEXT DEFAULT 'user', seq INTEGER NOT NULL, created_at TEXT NOT NULL
        );
        CREATE TABLE daily_turn_attempts (
            id TEXT PRIMARY KEY, turn_id TEXT NOT NULL, attempt_no INTEGER NOT NULL, status TEXT NOT NULL
        );
        CREATE TABLE daily_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, turn_id TEXT NOT NULL, type TEXT NOT NULL, payload TEXT NOT NULL
        );
        INSERT INTO daily_conversations VALUES ('c1', 'p1');
        INSERT INTO daily_turns VALUES ('t1', 'c1', 'completed', 'user', 1, '2026-12-25T10:00:00Z');
        -- Winning attempt is att_1 (completed); att_2 failed later so latest diagnostics seq belongs to att_2!
        INSERT INTO daily_turn_attempts VALUES ('att_1', 't1', 1, 'completed');
        INSERT INTO daily_turn_attempts VALUES ('att_2', 't1', 2, 'failed');
    """)
    win_diag = {"stages": [{"stage": "shadow_v2", "status": "ok", "attempt_id": "att_1",
                            "outcome": "v1_only", "query_mode": "short", "turn_kind": "user",
                            "persona_id": "p1", "router_recall": False,
                            "v1_ids": ["a1"], "v2_ids": [], "v1_mode": "weak", "v2_mode": "empty",
                            "v1_tokens": 120, "v2_tokens": 0,
                            "v1_actually_sent_ids": [], "v1_post_revalidate_removed": ["a1"],
                            "candidates": []}]}
    stale_diag = {"stages": [{"stage": "shadow_v2", "status": "ok", "attempt_id": "att_2",
                              "outcome": "same_selection", "query_mode": "current", "turn_kind": "user",
                              "persona_id": "p1", "router_recall": False,
                              "v1_ids": ["a2"], "v2_ids": ["a2"], "v1_mode": "weak", "v2_mode": "weak",
                              "v1_tokens": 200, "v2_tokens": 200,
                              "v1_actually_sent_ids": ["a2"], "v1_post_revalidate_removed": [],
                              "candidates": []}]}
    con.execute("INSERT INTO daily_events(turn_id,type,payload) VALUES('t1','daily.memory_recall.diagnostics',?)",
                (json.dumps(win_diag),))
    con.execute("INSERT INTO daily_events(turn_id,type,payload) VALUES('t1','daily.memory_recall.diagnostics',?)",
                (json.dumps(stale_diag),))
    con.commit()
    con.close()
    return db


def test_shadow_stats_aligns_to_winning_completed_attempt(tmp_path):
    mod = _load_script("recall_shadow_stats.py")
    db = _make_shadow_db(tmp_path)
    summary, diffs = mod.analyze_shadow_db(db)
    assert summary["alignment"]["mode"] == "winning_completed_attempt_id"
    assert summary["alignment"]["latest_differed_from_winning"] == 1
    assert summary["outcomes"]["v1_only"] == 1
    assert summary["outcomes"].get("same_selection", 0) == 0
    assert summary["v1_actually_sent_turns"] == 0
    assert summary["v2_post_revalidate_status"] == "unknown"
    assert len(diffs) == 1 and diffs[0]["attempt_id"] == "att_1"


def test_batch_b_eval_strictly_past_history_and_independent_experiments():
    mod = _load_script("recall_batch_b_eval.py")
    turns = [
        # Turn 0: weak_topic rejected by V2, recent_important backfilled -> Exp 2 should filter
        {
            "turn": {"turn_id": "t0", "persona_id": "p1", "created_at": "2026-12-25T10:00:00Z"},
            "shadow": {
                "query_mode": "short", "router_recall": False,
                "v1_ids": ["a_weak"], "v2_ids": ["a_rec"], "v1_actually_sent_ids": ["a_weak"],
                "candidates": [
                    {"atomic_memory_id": "a_weak", "source": "weak_topic", "v2_decision": "rejected", "v2_reason": "short_context_single_signal"},
                    {"atomic_memory_id": "a_rec", "source": "recent_important", "v2_decision": "selected", "v2_reason": "recent_short_dual_support",
                     "passage_score": 0.58, "cue_score": 0.55, "keyword_hit": False},
                ],
            },
        },
        # Turn 1: a_weak delivered in Turn 0 (strictly past) and selected by V2 without kw -> Exp 3 should filter
        {
            "turn": {"turn_id": "t1", "persona_id": "p1", "created_at": "2026-12-25T10:05:00Z"},
            "shadow": {
                "query_mode": "current", "router_recall": False,
                "v1_ids": ["a_weak"], "v2_ids": ["a_weak"], "v1_actually_sent_ids": ["a_weak"],
                "candidates": [
                    {"atomic_memory_id": "a_weak", "source": "weak_topic", "v2_decision": "selected", "v2_reason": "cue_with_passage_support",
                     "passage_score": 0.58, "cue_score": 0.72, "cue_margin": 0.01, "keyword_hit": False},
                ],
            },
        },
    ]
    res_base = mod.evaluate_experiments(turns)
    res_e1 = mod.evaluate_experiments(turns, exp1=True)
    res_e2 = mod.evaluate_experiments(turns, exp2=True)
    res_e3 = mod.evaluate_experiments(turns, exp3_mode="prev50_weak")
    assert res_base["exp_selected"] == 2
    assert res_e1["filtered_vs_v2"] == 1 and res_e1["by_reason"]["exp1_low_passage_generic_cue"] == 1
    assert res_e2["filtered_vs_v2"] == 1 and res_e2["by_reason"]["exp2_no_backfill_after_weak_reject"] == 1
    assert res_e3["filtered_vs_v2"] == 1 and res_e3["by_reason"]["exp3_repeat_prev50_weak"] == 1
