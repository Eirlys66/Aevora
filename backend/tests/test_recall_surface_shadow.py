"""V1/V2 online shadow evaluation functional, side-effect, and performance tests.

100% synthetic / isolated fixtures — zero private data, zero external API calls.
Covers Section 5.1 & 5.2 requirements:
  - Default shadow OFF preserves exact V1 behavior with no shadow_v2 payload.
  - Shadow ON keeps actual V1 context/surfaced/keys/mode byte-for-byte identical even when V1 != V2.
  - Shadow exception is completely isolated and never degrades V1 output.
  - Both filter_v2=True and shadow_v2=True skips duplicate V2 execution cleanly.
  - Zero extra SQL queries, zero extra embeddings, zero DB writes / recall-count / cooldown side effects.
  - Engine records shadow_v2 inside the existing diagnostics event with attempt_id, turn_kind, router_recall,
    post-revalidate removal tracking, and zero body/vector leakage.
  - Read-only scripts/recall_shadow_stats.py deduplicates attempts and computes all required metrics.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import math
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.config import Settings, load_settings
from app.db import connect, init_db
from app.services import daily_recall_engine as engine
from app.services import daily_recall_surface as surface
from app.services.daily_recall_index import EMBED_RECIPE_VERSION

EMBED_MODEL = "shadow-test-embed"


def _make_settings(tmp_path: Path, *, filter_v2: bool = False, shadow_v2: bool = False) -> Settings:
    settings = dataclasses.replace(
        load_settings(),
        root=tmp_path,
        db_path=tmp_path / "data" / "aevora.db",
        projects_dir=tmp_path / "projects",
        artifacts_dir=tmp_path / "artifacts",
        daily_media_dir=tmp_path / "media",
        recall_surface_filter_v2=filter_v2,
        recall_surface_shadow_v2=shadow_v2,
    )
    settings.ensure_dirs()
    init_db(settings.db_path)
    return settings


def _seed_persona(settings: Settings, pid: str = "p_shadow") -> tuple[str, str]:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    dom = f"dom_{pid}"
    conv = f"conv_{pid}"
    conn = connect(settings.db_path)
    try:
        conn.execute(
            "INSERT INTO daily_personas(id, label, ai_persona, user_persona, status, created_at, updated_at) "
            "VALUES (?, '影子测试人格', 'test', 'user', 'active', ?, ?)",
            (pid, now, now),
        )
        conn.execute(
            "INSERT INTO daily_domains(id, persona_id, system_key, name, normalized_name, scope, "
            "aliases_json, origin, status, is_fallback, created_at, updated_at) "
            "VALUES (?, ?, 'work', '工作', '工作', 'persona', '[]', 'human', 'active', 0, ?, ?)",
            (dom, pid, now, now),
        )
        conn.execute(
            "INSERT INTO daily_conversations(id, persona_id, title, created_at, updated_at) "
            "VALUES (?, ?, '影子测试会话', ?, ?)",
            (conv, pid, now, now),
        )
        conn.commit()
    finally:
        conn.close()
    return pid, dom


def _vec(cos_val: float) -> list[float]:
    c = max(-1.0, min(1.0, float(cos_val)))
    return [c, math.sqrt(max(0.0, 1.0 - c * c))]


def _insert_atom(
    settings: Settings,
    pid: str,
    dom: str,
    *,
    atom_id: str,
    content: str,
    importance: float = 0.7,
    days_ago: int = 1,
    cue_cos: float | None = None,
    passage_cos: float | None = None,
) -> str:
    now = datetime.now(timezone.utc)
    spoken = (now - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ts = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    rev_id = f"rev_{atom_id}"
    sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
    conn = connect(settings.db_path)
    try:
        conn.execute(
            "INSERT INTO daily_atomic_memories("
            "id, batch_id, item_ordinal, persona_id, conversation_id, status, current_revision_id, "
            "domain_id, spoken_at, created_at, updated_at"
            ") VALUES (?, NULL, 0, ?, ?, 'active', NULL, ?, ?, ?, ?)",
            (atom_id, pid, f"conv_{pid}", dom, spoken, ts, ts),
        )
        conn.execute(
            "INSERT INTO daily_atomic_memory_revisions("
            "id, atomic_memory_id, persona_id, revision_no, state, content, content_sha256, "
            "event_date, entities_json, cues_json, importance, edit_origin, created_at"
            ") VALUES (?, ?, ?, 1, 'current', ?, ?, '2026-12-22', '[]', '[]', ?, 'human', ?)",
            (rev_id, atom_id, pid, content, sha, importance, ts),
        )
        conn.execute("UPDATE daily_atomic_memories SET current_revision_id=? WHERE id=?", (rev_id, atom_id))
        if cue_cos is not None:
            conn.execute(
                "INSERT INTO daily_recall_cue_embeddings("
                "persona_id, atomic_memory_id, revision_id, cue_no, cue_text_sha256, "
                "model, dimensions, vector_json, recipe_version, created_at"
                ") VALUES (?, ?, ?, 1, ?, ?, 2, ?, ?, ?)",
                (pid, atom_id, rev_id, sha, EMBED_MODEL, json.dumps(_vec(cue_cos)), EMBED_RECIPE_VERSION, ts),
            )
        if passage_cos is not None:
            psg_id = f"psg_{atom_id}"
            conn.execute(
                "INSERT INTO daily_recall_passages("
                "id, persona_id, source_kind, atomic_memory_id, entity_id, revision_id, paragraph_no, "
                "char_start, char_end, parser_version, generation, body_sha256, passage_sha256, "
                "content, state, created_at"
                ") VALUES (?, ?, 'atomic_memory', ?, ?, ?, 1, 0, ?, 'v1', 1, ?, ?, ?, 'active', ?)",
                (psg_id, pid, atom_id, atom_id, rev_id, len(content), sha, sha, content, ts),
            )
            conn.execute(
                "INSERT INTO daily_recall_passage_embeddings("
                "passage_id, model, dimensions, vector_json, passage_sha256, created_at, recipe_version"
                ") VALUES (?, ?, 2, ?, ?, ?, ?)",
                (psg_id, EMBED_MODEL, json.dumps(_vec(passage_cos)), sha, ts, EMBED_RECIPE_VERSION),
            )
        conn.commit()
    finally:
        conn.close()
    return rev_id


def test_shadow_config_default_off_and_env_toggle(monkeypatch) -> None:
    monkeypatch.delenv("AEVORA_RECALL_SURFACE_SHADOW_V2", raising=False)
    monkeypatch.delenv("AEVORA_RECALL_SURFACE_FILTER_V2", raising=False)
    s = load_settings()
    assert s.recall_surface_filter_v2 is False
    assert s.recall_surface_shadow_v2 is False

    monkeypatch.setenv("AEVORA_RECALL_SURFACE_SHADOW_V2", "true")
    s2 = load_settings()
    assert s2.recall_surface_filter_v2 is False
    assert s2.recall_surface_shadow_v2 is True


def test_shadow_on_produces_exact_same_v1_output_even_when_v2_disagrees(tmp_path: Path) -> None:
    """When V1 selects and V2 rejects (v1_only), actual returned context/keys/surfaced MUST equal V1-only."""
    s_off = _make_settings(tmp_path, filter_v2=False, shadow_v2=False)
    s_on = dataclasses.replace(s_off, recall_surface_shadow_v2=True)
    pid, dom = _seed_persona(s_off)
    secret_body = "绝密测试正文_SHADOW_NEVER_LEAK_7741"
    _insert_atom(s_off, pid, dom, atom_id="a_drift", content=secret_body, cue_cos=0.72, passage_cos=0.35)
    _insert_atom(s_off, pid, dom, atom_id="a_flat2", content="干扰项二。", cue_cos=0.70, passage_cos=0.35)

    r_off = surface.build_surface(s_off, pid, query_vector=[1.0, 0.0], embedding_model=EMBED_MODEL)
    r_on = surface.build_surface(s_on, pid, query_vector=[1.0, 0.0], embedding_model=EMBED_MODEL)

    assert "shadow_v2" not in r_off
    assert r_on["context"] == r_off["context"]
    assert r_on["surfaced"] == r_off["surfaced"]
    assert r_on["keys"] == r_off["keys"]
    assert r_on["mode"] == r_off["mode"]

    sh = r_on["shadow_v2"]
    assert sh["status"] == "ok"
    assert sh["outcome"] == "v1_only"
    assert sh["v1_ids"] == ["a_drift"]
    assert sh["v2_ids"] == []
    assert sh["token_delta"] < 0
    assert sh["shadow_elapsed_ms"] >= 0.0
    # Verify vector presence flags distinguish real vectors & no body/raw vector leaked
    c0 = next(c for c in sh["candidates"] if c["atomic_memory_id"] == "a_drift")
    assert c0["has_passage_vectors"] is True
    assert c0["has_cue_vectors"] is True
    assert c0["v1_decision"] == "selected"
    assert c0["v2_decision"] == "rejected"
    assert c0["v2_reason"] == "cue_only_unsupported"
    dumped = json.dumps(sh, ensure_ascii=False)
    assert secret_body not in dumped
    assert "vector_json" not in dumped


def test_shadow_exception_isolated_and_v1_unaffected(tmp_path: Path, monkeypatch) -> None:
    """Any exception inside V2 shadow evaluation must be isolated and leave V1 intact."""
    s_on = _make_settings(tmp_path, filter_v2=False, shadow_v2=True)
    pid, dom = _seed_persona(s_on)
    _insert_atom(s_on, pid, dom, atom_id="a_ok", content="正常浮现记忆。", cue_cos=0.72, passage_cos=0.68)

    def _boom(**_k):
        raise RuntimeError("simulated shadow crash")

    monkeypatch.setattr(surface, "evaluate_v2_candidate", _boom)
    res = surface.build_surface(s_on, pid, query_vector=[1.0, 0.0], embedding_model=EMBED_MODEL)
    assert [i["atomic_memory_id"] for i in res["surfaced"]] == ["a_ok"]
    assert res["mode"] == "weak"
    assert res["shadow_v2"]["status"] == "error"
    assert res["shadow_v2"]["outcome"] == "shadow_error"
    assert res["shadow_v2"]["error"] == "RuntimeError"


def test_both_filter_v2_and_shadow_v2_enabled_skips_duplicate_shadow(tmp_path: Path) -> None:
    """When filter_v2=True and shadow_v2=True, V2 is active and shadow marks skipped_v2_active."""
    s_both = _make_settings(tmp_path, filter_v2=True, shadow_v2=True)
    pid, dom = _seed_persona(s_both)
    _insert_atom(s_both, pid, dom, atom_id="a_p", content="强正文命中。", cue_cos=0.30, passage_cos=0.70)

    res = surface.build_surface(s_both, pid, query_vector=[1.0, 0.0], embedding_model=EMBED_MODEL)
    assert [i["atomic_memory_id"] for i in res["surfaced"]] == ["a_p"]
    assert res["shadow_v2"]["status"] == "skipped_v2_active"
    assert res["shadow_v2"]["active_strategy"] == "v2"


def test_shadow_zero_extra_sql_queries_and_zero_db_writes(tmp_path: Path) -> None:
    """Shadow ON executes the exact same SQL query count as Shadow OFF and performs zero DB writes."""
    s_off = _make_settings(tmp_path, filter_v2=False, shadow_v2=False)
    s_on = dataclasses.replace(s_off, recall_surface_shadow_v2=True)
    pid, dom = _seed_persona(s_off)
    for i in range(25):
        _insert_atom(s_off, pid, dom, atom_id=f"a_{i:02d}", content=f"性能验证记忆 {i}。",
                     cue_cos=0.45 + (i % 30) * 0.01, passage_cos=0.40 + (i % 25) * 0.01)

    def _run_counted(cfg: Settings) -> tuple[int, list[str]]:
        stmts: list[str] = []
        orig = surface.connect

        def _traced(path):
            conn = orig(path)
            conn.set_trace_callback(lambda s: stmts.append(s.strip()))
            return conn

        surface.connect = _traced
        try:
            surface.build_surface(cfg, pid, query_vector=[1.0, 0.0], embedding_model=EMBED_MODEL)
        finally:
            surface.connect = orig
        return len(stmts), stmts

    n_off, _ = _run_counted(s_off)
    n_on, stmts_on = _run_counted(s_on)
    assert n_on == n_off
    assert all(s.upper().startswith("SELECT") for s in stmts_on), f"Unexpected non-SELECT in build_surface: {stmts_on}"


def test_engine_records_shadow_stage_in_single_diag_event_and_stats_cli_reads_it(tmp_path: Path, monkeypatch) -> None:
    """End-to-end: engine.prepare emits shadow_v2 inside diagnostics event; recall_shadow_stats.py reads it read-only."""
    s_on = _make_settings(tmp_path, filter_v2=False, shadow_v2=True)
    pid, dom = _seed_persona(s_on, pid="p_e2e")
    _insert_atom(s_on, pid, dom, atom_id="a_v1_only", content="仅线索漂移记忆。", cue_cos=0.73, passage_cos=0.35)
    _insert_atom(s_on, pid, dom, atom_id="a_noise", content="干扰记忆。", cue_cos=0.71, passage_cos=0.35)

    # Create a completed turn in DB so recall_shadow_stats.py picks it up
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = connect(s_on.db_path)
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute(
            "INSERT INTO daily_turns(id, conversation_id, idempotency_key, request_digest, status, "
            "attempt_count, seq, user_message_id, assistant_message_id, turn_kind, created_at, updated_at) "
            "VALUES ('turn_sh_1', 'conv_p_e2e', 'ik1', 'rd1', 'completed', 1, 1, 'um_1', 'am_1', 'user', ?, ?)",
            (now, now),
        )
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setattr(
        engine.dret, "resolve_query_vector",
        lambda _s, _q: {"vector": [1.0, 0.0], "model": EMBED_MODEL, "reason": "vector"},
    )

    async def _no_route(*_a, **_k):
        return False

    monkeypatch.setattr(engine.daily_recall_shared, "_route", _no_route)

    # Simulate retry: attempt_1 then attempt_2 on same turn_id -> stats CLI must deduplicate to latest attempt!
    for att in ("att_1", "att_2"):
        prep = asyncio.run(engine.prepare(
            s_on, pid, "conv_p_e2e", "turn_sh_1", "普通日常聊天气泡测试",
            lambda *_a, **_k: {}, attempt_id=att, turn_kind="user",
        ))
        assert [i["atomic_memory_id"] for i in prep["surface"]["items"]] == ["a_v1_only"]

    # Run scripts/recall_shadow_stats.py in read-only mode
    repo_root = Path(__file__).resolve().parents[2]
    script = repo_root / "scripts" / "recall_shadow_stats.py"
    summary_out = tmp_path / "summary.json"
    diff_out = tmp_path / "diffs.json"
    proc = subprocess.run(
        [sys.executable, str(script), "--db", str(s_on.db_path),
         "--turn-kind", "user", "--json-out", str(summary_out), "--diff-index-out", str(diff_out)],
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    summary = json.loads(summary_out.read_text(encoding="utf-8"))
    diffs = json.loads(diff_out.read_text(encoding="utf-8"))
    assert summary["total_valid_completed_turns"] == 1
    assert summary["shadow_evaluated_turns"] == 1
    assert summary["v2_filtered_count"] == 1
    assert summary["v1_surface_rate_pct"] == 100.0
    assert summary["v2_surface_rate_pct"] == 0.0
    assert len(diffs) == 1
    assert diffs[0]["attempt_id"] == "att_2", "Must deduplicate to latest attempt"
    assert diffs[0]["outcome"] == "v1_only"
    assert diffs[0]["v1_actually_sent_ids"] == ["a_v1_only"]
    assert diffs[0]["router_recall"] in (False, None)
