"""Regression tests for master..test audit fixes (2026-12-13)."""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

from app.clock import utcnow_iso
from app.config import Settings
from app.db import connect, init_db
from app.errors import Conflict
from app.services import (
    daily_recall_context,
    daily_recall_shared,
    daily_user_profile,
    daily_user_profile_jobs,
    daily_user_profile_store,
    notification_attention,
    notification_health,
)
from app.api import routes_notifications

SCRIPTS_DIR = Path(__file__).resolve().parents[3] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
import upgrade_v140  # noqa: E402


def test_atomic_dedup_key_protects_short_bodies_and_matches_retrieval_title():
    # Two different events with identical <10-char body must NOT collide.
    k1 = daily_recall_shared.atomic_dedup_key("最后取消了", domain_name="会议", event_date="2026-12-01")
    k2 = daily_recall_shared.atomic_dedup_key("最后取消了", domain_name="旅行", event_date="2026-12-10")
    assert k1 and k2 and k1 != k2

    # Same domain + date must match daily_recall_context's conservative_dedup_key with retrieval title format.
    retrieval_title = "[会议] 2026-12-01"
    ctx_key = daily_recall_shared.conservative_dedup_key("最后取消了", title=retrieval_title, event_date="2026-12-01")
    assert k1 == ctx_key

    # Cross-layer dedup in build_context honors atomic_dedup_key from direct/surface layers.
    unit_same = {
        "key": ("atomic_memory", "am_1", "rev_1", 0),
        "paragraph_no": 0,
        "entity_id": "am_1",
        "content": "最后取消了",
        "score": 0.9,
        "source": {"source_kind": "atomic_memory", "entity_id": "am_1", "title": retrieval_title, "event_date": "2026-12-01", "revision_id": "rev_1"},
    }
    unit_diff = {
        "key": ("atomic_memory", "am_2", "rev_2", 0),
        "paragraph_no": 0,
        "entity_id": "am_2",
        "content": "最后取消了",
        "score": 0.9,
        "source": {"source_kind": "atomic_memory", "entity_id": "am_2", "title": "[旅行] 2026-12-10", "event_date": "2026-12-10", "revision_id": "rev_2"},
    }
    blocks, injected, dropped = daily_recall_context.build_context(
        [unit_same, unit_diff],
        max_chars=4000,
        exclude_body_fingerprints={k1},
    )
    assert len(injected) == 1
    assert injected[0]["key"][1] == "am_2"
    assert any(d["reason"] == "duplicate_body_across_entities" for d in dropped)


def test_digest_profile_job_cannot_be_retried_and_view_exposes_epoch(isolated_settings):
    settings = isolated_settings
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        conn.execute(
            "INSERT INTO daily_user_profile_document(id,payload,revision,epoch,enabled,updated_at) "
            "VALUES(1,?,1,2,1,?)",
            (json.dumps({"entries": {}, "current_state": None}), now),
        )
        conn.execute(
            "INSERT INTO daily_user_profile_jobs(job_key,kind,epoch,payload,status,attempts,error,created_at,updated_at) "
            "VALUES('digest:b1','digest',2,'{}','failed',1,'err',?,?)",
            (now, now),
        )
        seq = conn.execute("SELECT seq FROM daily_user_profile_jobs WHERE job_key='digest:b1'").fetchone()["seq"]
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(Conflict, match="蒸馏附加校对无需单独重试"):
        daily_user_profile_jobs.retry(settings, seq)

    view = daily_user_profile.view(settings)
    assert view["jobs"][0]["epoch"] == 2


def test_starcore_attention_and_health_filter_profile_epoch_and_valid_target(isolated_settings):
    settings = isolated_settings
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        conn.execute(
            "INSERT INTO daily_user_profile_document(id,payload,revision,epoch,enabled,updated_at) "
            "VALUES(1,?,1,2,1,?)",
            (json.dumps({"entries": {}, "current_state": None}), now),
        )
        # Old-epoch failed job (epoch 1) and current-epoch failed job (epoch 2)
        conn.execute(
            "INSERT INTO daily_user_profile_jobs(job_key,kind,epoch,payload,status,attempts,error,created_at,updated_at) "
            "VALUES('msg:old','message',1,'{}','failed',3,'old',?,?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO daily_user_profile_jobs(job_key,kind,epoch,payload,status,attempts,error,created_at,updated_at) "
            "VALUES('msg:cur','message',2,'{}','failed',3,'cur',?,?)",
            (now, now),
        )
        conn.commit()
    finally:
        conn.close()

    att = notification_attention.collect_attention(settings, limit=50)
    prof_items = [it for it in att["items"] if it["source_type"] == "user_profile"]
    assert len(prof_items) == 1
    assert prof_items[0]["diagnostics"]["failed_count"] == 1
    assert prof_items[0]["target"] == "/daily"
    # Worker offline alert should trigger because user_profile is enabled and no heartbeat exists.
    assert any(it["source_type"] == "worker" for it in att["items"])

    health = notification_health.runtime_health(settings)
    prof_mod = next(m for m in health["modules"] if m["key"] == "user_profile")
    assert prof_mod["failed_count"] == 1

    counts = routes_notifications.counts(settings)
    assert counts["worker_running"] is False

    # Disabling user_profile hides the failed attention card.
    conn = connect(settings.db_path)
    try:
        conn.execute("UPDATE daily_user_profile_document SET enabled=0 WHERE id=1")
        conn.commit()
    finally:
        conn.close()
    att2 = notification_attention.collect_attention(settings, limit=50)
    assert not any(it["source_type"] == "user_profile" for it in att2["items"])


def test_upgrade_v140_guard_blocks_planned_cognition_review(tmp_path: Path):
    db_path = tmp_path / "v139.db"
    init_db(db_path)
    now = utcnow_iso()
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute(
            "INSERT INTO daily_personas(id,label,status,created_at,updated_at) VALUES('p1','P1','active',?,?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO daily_cognition_review_runs(id,persona_id,month,batch_no,status,token,lease_expires_at,batch_chars,started_at,created_at) "
            "VALUES('r1','p1','2026-12',1,'planned','tok',?,100,?,?)",
            (now, now, now),
        )
        conn.commit()
        with pytest.raises(RuntimeError, match="活动回合或作业"):
            upgrade_v140._guard(conn)
    finally:
        conn.close()


def test_tilde_fence_preserves_newlines_in_body_fingerprint():
    a = "~~~bash\necho hello\necho world\n~~~"
    b = "~~~bash\necho hello echo world\n~~~"
    fp_a = daily_recall_shared.conservative_body_fingerprint(a)
    fp_b = daily_recall_shared.conservative_body_fingerprint(b)
    assert fp_a != fp_b
    assert "\n" in fp_a
