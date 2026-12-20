"""Legacy ticket runtime cleanup acceptance tests.

Verifies:
1. All 25 retired legacy ticket routes (matching exact pre-cleanup diff) are absent
   from OpenAPI and return JSON 404/405 (never 200 SPA HTML, 401, or 410), even
   when SPA static fallback is enabled and deprecated/invalid legacy env vars are
   set BEFORE app creation.
2. Invalid deprecated env vars (AEVORA_JOB_*, AEVORA_LEASE_SECONDS, AEVORA_MAX_ATTEMPTS,
   AEVORA_LEGACY_WORKBENCH_ENABLED, AEVORA_SANDBOX_EXECUTOR_ENABLED) do not crash
   settings loading, API app creation, or Worker initialization.
3. Repair-zone projects/tasks/events, health/meta, and daily tool approvals remain intact.
4. Database compatibility tables remain intact across empty, 3-project/3-task,
   and legacy-row-populated databases without any row modification.
5. Full-lifecycle SQL trace (started BEFORE init_db/app startup and project/task
   creation, excluding schema DDL) proves startup, repair-zone endpoints, Worker
   cycles, and WAL maintenance perform zero reads or writes on all 7 legacy tables
   (proposals, authorizations, jobs, job_verifications, messages, daily_acks, artifacts).
6. Worker single-cycle, consecutive idle rounds, exception resilience, and stop.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import db as db_mod
from app.config import get_settings
from app.main import create_app
from app.services import sqlite_maintenance
from worker import main as worker_mod

LEGACY_TABLE_RE = re.compile(
    r"\b(?:proposals|authorizations|jobs|job_verifications|messages|daily_acks|artifacts)\b",
    re.IGNORECASE,
)
SCHEMA_DDL_RE = re.compile(
    r"^\s*(?:CREATE\s+(?:UNIQUE\s+)?(?:TABLE|INDEX|TRIGGER|VIEW)|PRAGMA\s+table_info|SELECT\b.*\bFROM\s+sqlite_master)\b",
    re.IGNORECASE | re.DOTALL,
)

# Exact 25 retired routes removed between baseline 6810dd0 and cleanup HEAD
RETIRED_ROUTES: list[tuple[str, str]] = [
    ("DELETE", "/api/authorizations/auth_1"),
    ("DELETE", "/api/drafter/config"),
    ("GET", "/api/artifacts/art_1"),
    ("GET", "/api/artifacts/art_1/download"),
    ("GET", "/api/drafter/available-models"),
    ("GET", "/api/drafter/config"),
    ("GET", "/api/projects/proj_1/artifacts"),
    ("GET", "/api/tasks/task_1/artifacts"),
    ("GET", "/api/tasks/task_1/authorizations"),
    ("GET", "/api/tasks/task_1/jobs"),
    ("GET", "/api/tasks/task_1/jobs/job_1/verifications"),
    ("GET", "/api/tasks/task_1/messages"),
    ("GET", "/api/tasks/task_1/proposals"),
    ("POST", "/api/drafter/probe"),
    ("POST", "/api/projects/proj_1/artifacts"),
    ("POST", "/api/proposals/prop_1/confirm"),
    ("POST", "/api/proposals/prop_1/default-consent"),
    ("POST", "/api/tasks/task_1/accept"),
    ("POST", "/api/tasks/task_1/discussion"),
    ("POST", "/api/tasks/task_1/jobs/job_1/cancel"),
    ("POST", "/api/tasks/task_1/jobs/job_1/verifications"),
    ("POST", "/api/tasks/task_1/messages"),
    ("POST", "/api/tasks/task_1/proposal-drafts"),
    ("POST", "/api/tasks/task_1/proposals"),
    ("PUT", "/api/drafter/config"),
]


def test_openapi_excludes_all_retired_legacy_ticket_routes():
    app = create_app()
    paths = set(app.openapi()["paths"].keys())

    forbidden_substrings = (
        "/proposals",
        "/proposal-drafts",
        "/authorizations",
        "/drafter",
        "/artifacts",
        "/discussion",
        "/verifications",
        "/accept",
        "/tasks/{task_id}/messages",
        "/tasks/{task_id}/jobs",
    )
    leaked = [p for p in paths if any(s in p for s in forbidden_substrings)]
    assert leaked == [], f"Retired legacy routes still registered in OpenAPI: {leaked}"

    # Active repair-zone & shared routes must remain registered
    for required in (
        "/api/projects",
        "/api/projects/{project_id}/tasks",
        "/api/tasks/{task_id}",
        "/api/events",
        "/api/events/stream",
        "/api/health",
        "/api/meta",
        "/api/maintenance",
        "/api/daily/user-profile/jobs/{seq}/retry",
        "/api/daily/tool-approvals/{approval_id}",
    ):
        assert required in paths, f"Required active route missing: {required}"


@pytest.mark.parametrize("with_deprecated_env", [False, True])
def test_retired_routes_return_json_404_or_405_with_spa_and_deprecated_env(
    tmp_path, settings, monkeypatch, with_deprecated_env
):
    # Enable SPA fallback to prove retired /api/* routes never fall back to index.html
    spa_dir = tmp_path / "spa-dist"
    spa_dir.mkdir(parents=True, exist_ok=True)
    (spa_dir / "index.html").write_text("<!doctype html><html><body>SPA</body></html>", encoding="utf-8")
    monkeypatch.setenv("AEVORA_FRONTEND_DIST", str(spa_dir))

    deprecated_vars = {
        "AEVORA_LEGACY_WORKBENCH_ENABLED": "1",
        "AEVORA_SANDBOX_EXECUTOR_ENABLED": "1",
        "AEVORA_JOB_TIMEOUT_SECONDS": "0",
        "AEVORA_JOB_PIDS": "0",
        "AEVORA_JOB_DISK_SAMPLE_SECONDS": "0",
        "AEVORA_JOB_ARTIFACT_LIMIT_MIB": "0",
        "AEVORA_LEASE_SECONDS": "0",
        "AEVORA_MAX_ATTEMPTS": "0",
    }
    if with_deprecated_env:
        for k, v in deprecated_vars.items():
            monkeypatch.setenv(k, v)
    get_settings.cache_clear()

    try:
        # Settings, API app, and Worker must all start cleanly even with invalid legacy env values
        fresh_settings = get_settings()
        worker_mod.Worker(fresh_settings, worker_id="env-resilience-worker")
        app = create_app()
        headers = {"Authorization": f"Bearer {fresh_settings.api_token}"}
        with TestClient(app, headers=headers) as fresh_client:
            # Verify SPA itself is active on /
            root_resp = fresh_client.get("/")
            assert root_resp.status_code == 200
            assert "SPA" in root_resp.text

            # Verify all 25 retired routes return JSON 404 or 405
            assert len(RETIRED_ROUTES) == 25
            for method, path in RETIRED_ROUTES:
                resp = fresh_client.request(method, path)
                assert resp.status_code in (404, 405), (
                    f"{method} {path} returned {resp.status_code} "
                    f"(env={with_deprecated_env}): {resp.text[:200]}"
                )
                assert "application/json" in resp.headers.get("content-type", "")
                assert "<!doctype html" not in resp.text.lower()
    finally:
        monkeypatch.delenv("AEVORA_FRONTEND_DIST", raising=False)
        for k in deprecated_vars:
            monkeypatch.delenv(k, raising=False)
        get_settings.cache_clear()


def test_repair_zone_projects_tasks_events_and_daily_approvals_intact(client):
    proj = client.post("/api/projects", json={"name": "repair-demo", "goal": "验证修理区"}).json()
    task = client.post(
        f"/api/projects/{proj['id']}/tasks",
        json={"title": "任务一", "goal": "保持可用", "done_criteria": "可读写"},
    ).json()

    fetched_task = client.get(f"/api/tasks/{task['id']}")
    assert fetched_task.status_code == 200
    body = fetched_task.json()
    assert body["id"] == task["id"]
    assert body["project_id"] == proj["id"]
    assert body["title"] == "任务一"
    assert "proposals" not in body
    assert "jobs" not in body
    assert "authorizations" not in body

    listed = client.get(f"/api/projects/{proj['id']}/tasks")
    assert listed.status_code == 200
    assert [t["id"] for t in listed.json()["tasks"]] == [task["id"]]

    events = client.get("/api/events", params={"project_id": proj["id"]})
    assert events.status_code == 200
    items = events.json()["events"]
    assert len(items) >= 2
    seqs = [e["seq"] for e in items]
    assert seqs == sorted(seqs)
    after = client.get("/api/events", params={"project_id": proj["id"], "after": seqs[0]})
    assert after.status_code == 200
    assert [e["seq"] for e in after.json()["events"]] == seqs[1:]

    # Health & Meta remain clean and free of legacy drafter/executor fields
    health = client.get("/api/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"

    meta = client.get("/api/meta")
    assert meta.status_code == 200
    meta_json = meta.json()
    assert "capabilities" not in meta_json
    assert "sandbox_executor_enabled" not in meta_json

    # Daily tool approvals endpoint unaffected (non-existent id returns 404, not 410/500)
    approvals = client.post("/api/daily/tool-approvals/nonexistent", json={"approved": False})
    assert approvals.status_code == 404


def test_isolated_databases_empty_three_by_three_and_legacy_rows_preserved(client, settings):
    # 1. Empty DB check: compatibility tables still exist in schema
    conn = db_mod.connect(settings.db_path)
    try:
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert {
            "projects", "tasks", "messages", "proposals",
            "authorizations", "daily_acks", "jobs", "job_verifications", "artifacts",
        } <= tables
    finally:
        conn.close()

    # 2. Seed 3 projects + 3 tasks (matching live DB cardinality)
    created_projects = []
    created_tasks = []
    for i in range(1, 4):
        p = client.post("/api/projects", json={"name": f"proj-{i}", "goal": f"goal-{i}"}).json()
        t = client.post(
            f"/api/projects/{p['id']}/tasks",
            json={"title": f"task-{i}", "goal": f"tg-{i}", "done_criteria": "done"},
        ).json()
        created_projects.append(p["id"])
        created_tasks.append(t["id"])

    # 3. Seed legacy rows directly into compatibility tables
    now = "2026-12-20T00:00:00Z"
    conn = db_mod.connect(settings.db_path)
    try:
        with db_mod.tx(conn):
            conn.execute(
                "INSERT INTO messages (id, task_id, role, author, content, attachments, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("msg_legacy", created_tasks[0], "user", "owner", "old discussion", "[]", now),
            )
            conn.execute(
                "INSERT INTO proposals (id, task_id, version, goal, scope, command_argv, capabilities, done_criteria, risk_notes, project_root, digest, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("prop_legacy", created_tasks[0], 1, "old", "old", "[]", '["read_project_files"]', "ok", "", str(settings.projects_dir), "sha256:legacy", "confirmed", now),
            )
            conn.execute(
                "INSERT INTO authorizations (id, task_id, proposal_id, proposal_version, proposal_digest, kind, project_root, capabilities, source, confirmed_by, confirmed_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("auth_legacy", created_tasks[0], "prop_legacy", 1, "sha256:legacy", "proposal_confirm", str(settings.projects_dir), '["read_project_files"]', "ui_button", "owner", now),
            )
            conn.execute(
                "INSERT INTO daily_acks (day, authorization_id, task_id, project_id, source, confirmed_by, confirmed_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("2026-12-20", "auth_legacy", created_tasks[0], created_projects[0], "ui_dialog", "owner", now),
            )
            conn.execute(
                "INSERT INTO jobs (id, task_id, authorization_id, proposal_id, executor, status, idempotency_key, attempt, max_attempts, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("job_legacy", created_tasks[0], "auth_legacy", "prop_legacy", "null", "needs_verification", "idem_legacy", 1, 3, now, now),
            )
            conn.execute(
                "INSERT INTO job_verifications (id, job_id, from_status, to_status, verdict, verifier, note, evidence, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("ver_legacy", "job_legacy", "needs_verification", "succeeded", "ok", "local-unverified", "legacy note", "[]", now),
            )
            conn.execute(
                "INSERT INTO artifacts (id, project_id, task_id, kind, filename, rel_path, content_type, size_bytes, sha256, storage_path, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("art_legacy", created_projects[0], created_tasks[0], "upload", "old.txt", "old.txt", "text/plain", 3, "deadbeef", "/tmp/old.txt", now),
            )
    finally:
        conn.close()

    # Run startup init, repair-zone reads, WAL maintenance, and Worker cycle
    db_mod.init_db(settings.db_path)
    assert len(client.get("/api/projects").json()["projects"]) == 3
    for pid, tid in zip(created_projects, created_tasks):
        assert client.get(f"/api/projects/{pid}/tasks").json()["tasks"][0]["id"] == tid
        assert client.get(f"/api/tasks/{tid}").status_code == 200
    assert sqlite_maintenance.checkpoint_if_idle(settings)["status"] in ("completed", "busy", "skipped")
    worker_mod.Worker(settings, worker_id="cleanup-test-worker").run_once()

    # Verify all legacy rows and repair-zone rows remain untouched
    conn = db_mod.connect(settings.db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM projects").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 3
        assert [tuple(r) for r in conn.execute("SELECT id FROM messages").fetchall()] == [("msg_legacy",)]
        assert [tuple(r) for r in conn.execute("SELECT id, status FROM proposals").fetchall()] == [("prop_legacy", "confirmed")]
        assert [tuple(r) for r in conn.execute("SELECT id FROM authorizations").fetchall()] == [("auth_legacy",)]
        assert [tuple(r) for r in conn.execute("SELECT day FROM daily_acks").fetchall()] == [("2026-12-20",)]
        assert [tuple(r) for r in conn.execute("SELECT id, status FROM jobs").fetchall()] == [("job_legacy", "needs_verification")]
        assert [tuple(r) for r in conn.execute("SELECT id FROM job_verifications").fetchall()] == [("ver_legacy",)]
        assert [tuple(r) for r in conn.execute("SELECT id FROM artifacts").fetchall()] == [("art_legacy",)]
    finally:
        conn.close()


def test_sql_trace_zero_legacy_table_access_from_startup_through_api_worker_and_maintenance(
    settings, monkeypatch
):
    executed_sql: list[str] = []
    real_sqlite3_connect = sqlite3.connect

    def traced_sqlite3_connect(*args, **kwargs) -> sqlite3.Connection:
        conn = real_sqlite3_connect(*args, **kwargs)
        conn.set_trace_callback(executed_sql.append)
        return conn

    # Start tracing BEFORE startup init_db, app creation, and project/task creation
    monkeypatch.setattr(sqlite3, "connect", traced_sqlite3_connect)

    # 1. Fresh startup & app creation
    db_mod.init_db(settings.db_path)
    app = create_app()
    headers = {"Authorization": f"Bearer {settings.api_token}"}
    with TestClient(app, headers=headers) as traced_client:
        # 2. Repair-zone writes & reads
        proj = traced_client.post("/api/projects", json={"name": "trace-proj", "goal": "trace"}).json()
        task = traced_client.post(
            f"/api/projects/{proj['id']}/tasks",
            json={"title": "trace-task", "goal": "trace", "done_criteria": "done"},
        ).json()
        assert traced_client.get("/api/projects").status_code == 200
        assert traced_client.get(f"/api/projects/{proj['id']}/tasks").status_code == 200
        assert traced_client.get(f"/api/tasks/{task['id']}").status_code == 200
        assert traced_client.get("/api/health").status_code == 200
        assert traced_client.get("/api/meta").status_code == 200

    # 3. WAL maintenance
    sqlite_maintenance.checkpoint_if_idle(settings)

    # 4. Worker run_once
    worker_mod.Worker(settings, worker_id="trace-worker").run_once()

    assert len(executed_sql) > 0, "Expected traced SQL statements"
    runtime_sql = [
        sql for sql in executed_sql
        if not SCHEMA_DDL_RE.match(re.sub(r"^(?:\s*--[^\n]*\n|\s)+", "", sql))
    ]
    assert len(runtime_sql) > 0, "Expected non-DDL runtime SQL statements"
    legacy_hits = [sql for sql in runtime_sql if LEGACY_TABLE_RE.search(sql)]
    assert legacy_hits == [], f"Unexpected runtime SQL touching legacy ticket tables: {legacy_hits}"


def test_worker_idle_rounds_exception_resilience_and_graceful_stop(settings, monkeypatch):
    w = worker_mod.Worker(settings, worker_id="resilience-worker", poll_seconds=0.01)

    # Consecutive idle rounds succeed cleanly
    for _ in range(3):
        w.run_once()

    # Inject exception in one maintenance step during run(), verify it recovers & stops cleanly
    cycles = {"count": 0}
    real_run_once = w.run_once

    def flaky_run_once():
        cycles["count"] += 1
        if cycles["count"] == 1:
            raise RuntimeError("injected transient maintenance failure")
        real_run_once()
        if cycles["count"] >= 3:
            w.stop()
        return False

    monkeypatch.setattr(w, "run_once", flaky_run_once)
    w.run()
    assert cycles["count"] == 3
