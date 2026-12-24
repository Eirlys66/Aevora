"""Phase-1 background surface recall (V2) & cache-joint regression tests.

100% synthetic / desensitized fixtures — zero private data, zero external calls.
Covers:
  - A2: cue vs passage separation, no backfill on top-1 reject, no recent_important bypass,
        short-context dual support, anaphora preservation, independent V1 rollback toggle.
  - A4: bounded candidate diagnostics (no body/vector leakage).
  - A5: SQL query count parity (V1 == V2) and offline eval CLI smoke check.
  - Joint Cache Regression: independent rollback flags, usage metadata excluded from recall query.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.config import Settings, load_settings
from app.db import connect, init_db
from app.services import daily_recall_query as drq
from app.services import daily_recall_surface as surface
from app.services.daily_recall_index import EMBED_RECIPE_VERSION

EMBED_MODEL = "v2-test-embed"


def _make_settings(tmp_path: Path, *, filter_v2: bool = True) -> Settings:
    settings = dataclasses.replace(
        load_settings(),
        root=tmp_path,
        db_path=tmp_path / "data" / "aevora.db",
        projects_dir=tmp_path / "projects",
        artifacts_dir=tmp_path / "artifacts",
        daily_media_dir=tmp_path / "media",
        recall_surface_filter_v2=filter_v2,
    )
    settings.ensure_dirs()
    init_db(settings.db_path)
    return settings


def _seed_persona(settings: Settings) -> tuple[str, str]:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    pid = "persona_v2_test"
    dom = "dom_v2_work"
    conn = connect(settings.db_path)
    try:
        conn.execute(
            "INSERT INTO daily_personas(id, label, ai_persona, user_persona, status, created_at, updated_at) "
            "VALUES (?, '测试人格', 'test', 'user', 'active', ?, ?)",
            (pid, now, now),
        )
        conn.execute(
            "INSERT INTO daily_domains(id, persona_id, system_key, name, normalized_name, scope, "
            "aliases_json, origin, status, is_fallback, created_at, updated_at) "
            "VALUES (?, ?, 'work', '工作与项目', '工作与项目', 'persona', '[]', 'human', 'active', 0, ?, ?)",
            (dom, pid, now, now),
        )
        conn.execute(
            "INSERT INTO daily_conversations(id, persona_id, title, created_at, updated_at) "
            "VALUES ('conv_seed', ?, '测试会话', ?, ?)",
            (pid, now, now),
        )
        conn.commit()
    finally:
        conn.close()
    return pid, dom


def _vec_for_cos(cos_val: float) -> list[float]:
    c = max(-1.0, min(1.0, float(cos_val)))
    s = math.sqrt(max(0.0, 1.0 - c * c))
    return [c, s]


def _insert_atom(
    settings: Settings,
    persona_id: str,
    domain_id: str,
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
            ") VALUES (?, NULL, 0, ?, 'conv_seed', 'active', NULL, ?, ?, ?, ?)",
            (atom_id, persona_id, domain_id, spoken, ts, ts),
        )
        conn.execute(
            "INSERT INTO daily_atomic_memory_revisions("
            "id, atomic_memory_id, persona_id, revision_no, state, content, content_sha256, "
            "event_date, entities_json, cues_json, importance, edit_origin, created_at"
            ") VALUES (?, ?, ?, 1, 'current', ?, ?, '2026-12-20', '[]', '[]', ?, 'human', ?)",
            (rev_id, atom_id, persona_id, content, sha, importance, ts),
        )
        conn.execute(
            "UPDATE daily_atomic_memories SET current_revision_id=? WHERE id=?",
            (rev_id, atom_id),
        )
        if cue_cos is not None:
            conn.execute(
                "INSERT INTO daily_recall_cue_embeddings("
                "persona_id, atomic_memory_id, revision_id, cue_no, cue_text_sha256, "
                "model, dimensions, vector_json, recipe_version, created_at"
                ") VALUES (?, ?, ?, 1, ?, ?, 2, ?, ?, ?)",
                (persona_id, atom_id, rev_id, sha, EMBED_MODEL,
                 json.dumps(_vec_for_cos(cue_cos)), EMBED_RECIPE_VERSION, ts),
            )
        if passage_cos is not None:
            pid_row = f"pass_{atom_id}"
            conn.execute(
                "INSERT INTO daily_recall_passages("
                "id, persona_id, source_kind, atomic_memory_id, entity_id, revision_id, paragraph_no, "
                "char_start, char_end, parser_version, generation, body_sha256, passage_sha256, "
                "content, state, created_at"
                ") VALUES (?, ?, 'atomic_memory', ?, ?, ?, 1, 0, ?, 'v1', 1, ?, ?, ?, 'active', ?)",
                (pid_row, persona_id, atom_id, atom_id, rev_id, len(content), sha, sha, content, ts),
            )
            conn.execute(
                "INSERT INTO daily_recall_passage_embeddings("
                "passage_id, model, dimensions, vector_json, passage_sha256, created_at, recipe_version"
                ") VALUES (?, ?, 2, ?, ?, ?, ?)",
                (pid_row, EMBED_MODEL, json.dumps(_vec_for_cos(passage_cos)),
                 sha, ts, EMBED_RECIPE_VERSION),
            )
        conn.commit()
    finally:
        conn.close()
    return rev_id


def test_v2_strong_passage_passes_without_cue(tmp_path: Path) -> None:
    """Rule 5: strong passage match (>= 0.65) passes even when cue is absent or weak."""
    settings = _make_settings(tmp_path)
    pid, dom = _seed_persona(settings)
    _insert_atom(settings, pid, dom, atom_id="a_strong_p", content="正文直接命中测试记忆。",
                 cue_cos=0.30, passage_cos=0.68)

    res = surface.build_surface(
        settings, pid, query_vector=[1.0, 0.0], embedding_model=EMBED_MODEL, query_mode="current",
    )
    assert [i["atomic_memory_id"] for i in res["surfaced"]] == ["a_strong_p"]
    assert res["surfaced"][0]["select_reason"] == "strong_passage"
    assert res["surfaced"][0]["passage_score"] == pytest.approx(0.68, abs=1e-3)


def test_v2_cue_only_flat_drift_rejected_without_backfill_or_recent_bypass(tmp_path: Path) -> None:
    """Rules 1, 2, 3: flat cue-only drift is rejected; NO backfill to #2; NO bypass to recent_important."""
    settings = _make_settings(tmp_path)
    pid, dom = _seed_persona(settings)
    # Top-1: high importance & recent, cue=0.72, passage=0.40 (low), close to #2 cue=0.70
    _insert_atom(settings, pid, dom, atom_id="a_drift_1", content="宽泛线索漂移记忆一。",
                 importance=0.95, days_ago=1, cue_cos=0.72, passage_cos=0.40)
    # #2: would have been valid if backfilled, but Rule 2 forbids backfilling when #1 is rejected
    _insert_atom(settings, pid, dom, atom_id="a_second_2", content="次位候选记忆二。",
                 importance=0.70, days_ago=10, cue_cos=0.70, passage_cos=0.66)

    res = surface.build_surface(
        settings, pid, query_vector=[1.0, 0.0], embedding_model=EMBED_MODEL, query_mode="current",
    )
    assert res["surfaced"] == [], "Rejected top-1 must NOT backfill #2 and must NOT bypass into recent_important"
    assert res["mode"] == "empty"
    assert any(d["atomic_memory_id"] == "a_drift_1" and d["reason"] == "cue_only_unsupported"
               for d in res["dropped"])


def test_v2_cue_supported_by_passage_lexical_or_spike(tmp_path: Path) -> None:
    """Cue >= 0.65 passes with passage support, lexical support, OR distinctive cue spike."""
    settings = _make_settings(tmp_path)
    pid, dom = _seed_persona(settings)
    # 1) Cue + passage support (even with close #2)
    _insert_atom(settings, pid, dom, atom_id="a_c_p", content="线索加正文支撑记忆。",
                 cue_cos=0.70, passage_cos=0.58)
    _insert_atom(settings, pid, dom, atom_id="a_noise", content="干扰项记忆。",
                 cue_cos=0.69, passage_cos=0.35)
    res1 = surface.build_surface(
        settings, pid, query_vector=[1.0, 0.0], embedding_model=EMBED_MODEL, query_mode="current",
    )
    assert [i["atomic_memory_id"] for i in res1["surfaced"]] == ["a_c_p"]
    assert res1["surfaced"][0]["select_reason"] == "cue_with_passage_support"

    # 2) Cue + lexical support (passage weak, #2 close)
    settings2 = _make_settings(tmp_path / "lex")
    pid2, dom2 = _seed_persona(settings2)
    _insert_atom(settings2, pid2, dom2, atom_id="a_c_k", content="线索加词面支撑记忆。",
                 cue_cos=0.70, passage_cos=0.40)
    _insert_atom(settings2, pid2, dom2, atom_id="a_noise2", content="干扰项记忆二。",
                 cue_cos=0.69, passage_cos=0.35)
    res2 = surface.build_surface(
        settings2, pid2, query_vector=[1.0, 0.0], embedding_model=EMBED_MODEL,
        query_mode="current", keyword_atomic_ids={"a_c_k"},
    )
    assert [i["atomic_memory_id"] for i in res2["surfaced"]] == ["a_c_k"]
    assert res2["surfaced"][0]["select_reason"] == "cue_with_lexical_support"

    # 3) Distinctive cue spike (margin >= 0.045, passage weak, no lexical)
    settings3 = _make_settings(tmp_path / "spike")
    pid3, dom3 = _seed_persona(settings3)
    _insert_atom(settings3, pid3, dom3, atom_id="a_spike", content="细节线索尖峰记忆。",
                 cue_cos=0.72, passage_cos=0.42)
    _insert_atom(settings3, pid3, dom3, atom_id="a_low2", content="低分次位记忆。",
                 cue_cos=0.64, passage_cos=0.35)
    res3 = surface.build_surface(
        settings3, pid3, query_vector=[1.0, 0.0], embedding_model=EMBED_MODEL, query_mode="current",
    )
    assert [i["atomic_memory_id"] for i in res3["surfaced"]] == ["a_spike"]
    assert res3["surfaced"][0]["select_reason"] == "distinctive_cue_spike"


def test_v2_short_context_requires_dual_support_but_anaphora_stays_open(tmp_path: Path) -> None:
    """Short glued context requires dual support; anaphora ('那次呢') uses normal path."""
    settings = _make_settings(tmp_path)
    pid, dom = _seed_persona(settings)
    # Passage-only (e.g. from glued previous assistant reply)
    _insert_atom(settings, pid, dom, atom_id="a_p_only", content="前文污染段落记忆。",
                 cue_cos=None, passage_cos=0.74)

    res_short = surface.build_surface(
        settings, pid, query_vector=[1.0, 0.0], embedding_model=EMBED_MODEL, query_mode="short",
    )
    assert res_short["surfaced"] == []
    assert any(d["reason"] == "short_context_single_signal" for d in res_short["dropped"])

    # Same atom passes under anaphora mode (e.g. '那次呢')
    res_ana = surface.build_surface(
        settings, pid, query_vector=[1.0, 0.0], embedding_model=EMBED_MODEL, query_mode="anaphora",
    )
    assert [i["atomic_memory_id"] for i in res_ana["surfaced"]] == ["a_p_only"]

    # Short explicit recall WITH dual support (e.g. '海边呢' hitting both cue and passage) passes!
    settings2 = _make_settings(tmp_path / "short_ok")
    pid2, dom2 = _seed_persona(settings2)
    _insert_atom(settings2, pid2, dom2, atom_id="a_beach", content="海边约定记忆。",
                 cue_cos=0.70, passage_cos=0.66)
    res_short_ok = surface.build_surface(
        settings2, pid2, query_vector=[1.0, 0.0], embedding_model=EMBED_MODEL, query_mode="short",
    )
    assert [i["atomic_memory_id"] for i in res_short_ok["surfaced"]] == ["a_beach"]
    assert res_short_ok["surfaced"][0]["select_reason"] == "short_dual_support"


def test_v2_independent_rollback_restores_v1_behavior(tmp_path: Path, monkeypatch) -> None:
    """AEVORA_RECALL_SURFACE_FILTER_V2=false cleanly reverts to V1 without touching other subsystems."""
    monkeypatch.setenv("AEVORA_RECALL_SURFACE_FILTER_V2", "false")
    loaded = load_settings()
    assert loaded.recall_surface_filter_v2 is False

    settings_v1 = _make_settings(tmp_path, filter_v2=False)
    pid, dom = _seed_persona(settings_v1)
    _insert_atom(settings_v1, pid, dom, atom_id="a_flat_1", content="回退验证记忆一。",
                 cue_cos=0.71, passage_cos=0.35)
    _insert_atom(settings_v1, pid, dom, atom_id="a_flat_2", content="回退验证记忆二。",
                 cue_cos=0.70, passage_cos=0.35)

    res = surface.build_surface(
        settings_v1, pid, query_vector=[1.0, 0.0], embedding_model=EMBED_MODEL, query_mode="current",
    )
    assert [i["atomic_memory_id"] for i in res["surfaced"]] == ["a_flat_1"]
    assert res["diagnostics"]["filter_version"] == "v1"
    assert res["diagnostics"]["fallback_used"] is True


def test_a4_diagnostics_bounded_and_no_sensitive_body_or_vector(tmp_path: Path) -> None:
    """A4 diagnostics include scores/reasons/decision, bounded count, and zero body/vector text."""
    settings = _make_settings(tmp_path)
    pid, dom = _seed_persona(settings)
    secret_body = "绝密记忆正文_NEVER_LEAK_TO_DIAGNOSTICS_9981"
    _insert_atom(settings, pid, dom, atom_id="a_diag", content=secret_body,
                 cue_cos=0.72, passage_cos=0.60)

    res = surface.build_surface(
        settings, pid, query_vector=[1.0, 0.0], embedding_model=EMBED_MODEL, query_mode="current",
    )
    diag = res["diagnostics"]
    assert diag["query_mode"] == "current"
    assert diag["filter_version"] == "v2"
    assert diag["decision"] == "surfaced:weak"
    assert diag["fallback_used"] is False
    assert 1 <= len(diag["candidates"]) <= surface.MAX_DIAGNOSTIC_CANDIDATES
    serialized = json.dumps(diag, ensure_ascii=False)
    assert secret_body not in serialized
    assert "vector" not in serialized


def test_a5_sql_query_count_parity_and_latency(tmp_path: Path) -> None:
    """V2 executes the exact same number of SQL queries as V1 (zero extra DB scans)."""
    settings_v2 = _make_settings(tmp_path, filter_v2=True)
    settings_v1 = dataclasses.replace(settings_v2, recall_surface_filter_v2=False)
    pid, dom = _seed_persona(settings_v2)
    for idx in range(40):
        _insert_atom(
            settings_v2, pid, dom, atom_id=f"a_perf_{idx:03d}",
            content=f"性能基准合成记忆条目 {idx}。",
            cue_cos=0.40 + (idx % 35) * 0.01,
            passage_cos=0.35 + (idx % 30) * 0.01,
        )

    def _count_queries(cfg: Settings) -> tuple[int, float]:
        sql_count = 0
        orig_connect = surface.connect

        def _traced_connect(path):
            conn = orig_connect(path)

            def _trace(_stmt):
                nonlocal sql_count
                sql_count += 1

            conn.set_trace_callback(_trace)
            return conn

        surface.connect = _traced_connect
        t0 = time.perf_counter()
        try:
            surface.build_surface(
                cfg, pid, query_vector=[1.0, 0.0], embedding_model=EMBED_MODEL, query_mode="current",
            )
        finally:
            surface.connect = orig_connect
        return sql_count, (time.perf_counter() - t0) * 1000.0

    q_v1, _ = _count_queries(settings_v1)
    q_v2, _ = _count_queries(settings_v2)
    assert q_v2 == q_v1, f"V2 must not add SQL queries (v1={q_v1}, v2={q_v2})"


def test_joint_cache_usage_never_enters_recall_query(tmp_path: Path) -> None:
    """Section 6 joint regression: usage metadata never leaks into recall query text."""
    settings = _make_settings(tmp_path)
    pid, _dom = _seed_persona(settings)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = connect(settings.db_path)
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute(
            "INSERT INTO daily_conversations(id, persona_id, title, created_at, updated_at) "
            "VALUES ('conv_j1', ?, '联合测试', ?, ?)",
            (pid, now, now),
        )
        conn.execute(
            "INSERT INTO daily_turns(id, conversation_id, idempotency_key, request_digest, status, "
            "attempt_count, seq, user_message_id, assistant_message_id, created_at, updated_at) "
            "VALUES ('turn_1', 'conv_j1', 'k1', 'd1', 'completed', 1, 1, 'um_1', NULL, ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO daily_source_messages(id, conversation_id, turn_id, content, created_at) "
            "VALUES ('um_1', 'conv_j1', 'turn_1', '上次讨论的方案呢', ?)",
            (now,),
        )
        conn.execute(
            "INSERT INTO daily_messages(id, conversation_id, turn_id, role, content, created_at) "
            "VALUES ('am_1', 'conv_j1', 'turn_1', 'assistant', '这是正式回复正文。', ?)",
            (now,),
        )
        conn.execute(
            "UPDATE daily_turns SET assistant_message_id='am_1' WHERE id='turn_1'",
        )
        conn.execute(
            "INSERT INTO daily_events(conversation_id, turn_id, type, payload, created_at) "
            "VALUES ('conv_j1', 'turn_1', 'daily.model.usage', ?, ?)",
            (json.dumps({"prompt_tokens": 12345, "cached_tokens": 11000, "model": "test-m"}), now),
        )
        conn.commit()
    finally:
        conn.close()

    q = drq.build_query_text(settings, "conv_j1", "turn_2", "然后呢？")
    assert "prompt_tokens" not in q["text"]
    assert "cached_tokens" not in q["text"]
    assert "12345" not in q["text"]


def test_offline_eval_cli_passes_on_synthetic_fixture() -> None:
    """Offline evaluation CLI runs cleanly with zero external calls on desensitized fixture."""
    repo_root = Path(__file__).resolve().parents[2]
    script = repo_root / "scripts" / "recall_surface_eval.py"
    fixture = repo_root / "backend" / "tests" / "fixtures" / "recall_surface_eval_synthetic.json"
    proc = subprocess.run(
        [sys.executable, str(script), "--dataset", str(fixture)],
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "S/A retention: 8/8 (100.0%)" in proc.stdout
    assert "D   reduction: 9/9 (100.0%)" in proc.stdout


def test_default_config_has_v2_disabled(monkeypatch) -> None:
    """Item 8: V2 surface filter defaults to False until live non-truncated eval confirms it."""
    monkeypatch.delenv("AEVORA_RECALL_SURFACE_FILTER_V2", raising=False)
    assert load_settings().recall_surface_filter_v2 is False
    monkeypatch.setenv("AEVORA_RECALL_SURFACE_FILTER_V2", "true")
    assert load_settings().recall_surface_filter_v2 is True


def test_v2_short_mode_rejects_negative_and_weak_cue_score(tmp_path: Path) -> None:
    """Item 4: short-context dual support requires positive effective cue_score (>= 0.55), not just non-None."""
    settings = _make_settings(tmp_path, filter_v2=True)
    pid, dom = _seed_persona(settings)
    _insert_atom(settings, pid, dom, atom_id="a_neg_cue", content="负线索相似度记忆。",
                 cue_cos=-0.20, passage_cos=0.72)
    res_neg = surface.build_surface(
        settings, pid, query_vector=[1.0, 0.0], embedding_model=EMBED_MODEL, query_mode="short",
    )
    assert res_neg["surfaced"] == []
    assert any(d["reason"] == "short_context_single_signal" for d in res_neg["dropped"])

    settings2 = _make_settings(tmp_path / "weak_cue", filter_v2=True)
    pid2, dom2 = _seed_persona(settings2)
    _insert_atom(settings2, pid2, dom2, atom_id="a_weak_cue", content="弱线索相似度记忆。",
                 cue_cos=0.25, passage_cos=0.72)
    res_weak = surface.build_surface(
        settings2, pid2, query_vector=[1.0, 0.0], embedding_model=EMBED_MODEL, query_mode="short",
    )
    assert res_weak["surfaced"] == []
    assert any(d["reason"] == "short_context_single_signal" for d in res_weak["dropped"])


def test_v2_single_cue_candidate_does_not_fabricate_spike(tmp_path: Path) -> None:
    """Item 5: a single cue candidate with no valid #2 candidate must NOT fabricate a cue spike."""
    assert surface.compute_cue_margin(0.75, 0.75, None) == 0.0
    settings = _make_settings(tmp_path, filter_v2=True)
    pid, dom = _seed_persona(settings)
    _insert_atom(settings, pid, dom, atom_id="a_solo", content="单线索无次位候选记忆。",
                 cue_cos=0.72, passage_cos=0.35)
    res = surface.build_surface(
        settings, pid, query_vector=[1.0, 0.0], embedding_model=EMBED_MODEL, query_mode="current",
    )
    assert res["surfaced"] == []
    assert any(d["atomic_memory_id"] == "a_solo" and d["reason"] == "cue_only_unsupported"
               for d in res["dropped"])


def test_eval_script_shares_single_source_v2_logic() -> None:
    """Item 2: offline eval script delegates directly to daily_recall_surface.evaluate_v2_candidate."""
    import importlib.util
    repo_root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location("recall_surface_eval", repo_root / "scripts" / "recall_surface_eval.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    # Single-cue candidate with top2_cue=None -> rejected
    ok1, r1 = mod.evaluate_v2({
        "surfaced_by": "weak_topic", "surface_score": 0.72, "cue_score": 0.72,
        "passage_score": 0.35, "context_mode": "current", "top1_cue": 0.72, "top2_cue": None,
    })
    assert (ok1, r1) == (False, "cue_only_unsupported")
    # Negative cue in short mode -> rejected
    ok2, r2 = mod.evaluate_v2({
        "surfaced_by": "weak_topic", "surface_score": 0.72, "cue_score": -0.15,
        "passage_score": 0.72, "context_mode": "short", "top1_cue": -0.15, "top2_cue": -0.30,
    })
    assert (ok2, r2) == (False, "short_context_single_signal")


def test_engine_real_retrieve_keyword_atomic_ids_flows_into_surface_v2(tmp_path: Path, monkeypatch) -> None:
    """Item 1 integration: real daily_recall_retrieval keyword hits flow into build_surface via engine.prepare."""
    import asyncio
    from app.services import daily_recall_engine as engine
    from app.services import daily_recall_fts as dfts

    settings = _make_settings(tmp_path, filter_v2=True)
    pid, dom = _seed_persona(settings)
    # Two atoms with flat cue scores (0.72 vs 0.70) and low passage (0.35):
    # Without keyword_atomic_ids, atom_kw would be rejected as cue_only_unsupported.
    # With real FTS keyword match on "星轨列车", engine.prepare must pass entity_id into build_surface!
    rev_kw = _insert_atom(
        settings, pid, dom, atom_id="atom_kw",
        content="关于星轨列车车厢配色与黄铜扶手的设定记录。",
        cue_cos=0.72, passage_cos=0.35,
    )
    _insert_atom(
        settings, pid, dom, atom_id="atom_other",
        content="另一条普通日常测试记录。",
        cue_cos=0.70, passage_cos=0.35,
    )
    # Populate FTS index via real backfill_fts so real dret.retrieve finds atom_kw via keyword path
    dfts.backfill_fts(settings)

    monkeypatch.setattr(
        engine.dret, "resolve_query_vector",
        lambda _s, _q: {"vector": [1.0, 0.0], "model": EMBED_MODEL, "reason": "vector"},
    )
    monkeypatch.setattr(engine.daily_recall_shared, "_record_event", lambda *_a, **_k: None)

    async def _no_route(*_a, **_k):
        return False

    monkeypatch.setattr(engine.daily_recall_shared, "_route", _no_route)

    prepared = asyncio.run(engine.prepare(
        settings, pid, "conv_seed", "turn_kw_int", "星轨列车配色是什么？",
        lambda *_a, **_k: {},
    ))
    surf_items = (prepared.get("surface") or {}).get("items") or []
    surf_ids = [item["atomic_memory_id"] for item in surf_items]
    assert surf_ids == ["atom_kw"], f"Expected real keyword hit to pass V2 via cue_with_lexical_support, got {prepared.get('surface')}"
    assert surf_items[0]["select_reason"] == "cue_with_lexical_support"
