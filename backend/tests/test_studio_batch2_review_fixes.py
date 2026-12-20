"""Batch 2 regression tests: P1-02 (single-instance lock before recovery),
P1-03 (needs_verification write guard across write_file/edit_file/run_shell/codex),
P1-06 (publish/rollback write-tx re-verification against concurrent rework/archive/unpublish).
"""
from __future__ import annotations

from pathlib import Path
import pytest

from app.db import connect, tx
from app.errors import Conflict
from app.services import daily_chat_stream, daily_executor, studio_creations, studio_preview, studio_publish


@pytest.fixture(autouse=True)
def _isolated_exec_root(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(daily_executor, "ENV_ROOT", tmp_path / "aevora-env")


def _make_persona(client, label: str) -> str:
    resp = client.post("/api/daily/personas", json={"label": label})
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


# ---------------------------------------------------------------------------
# P1-02: Second instance startup MUST NOT run recover_on_restart before lock
# ---------------------------------------------------------------------------

def test_p1_02_second_instance_rejected_without_touching_running_creation_or_journal(client, settings):
    p1 = _make_persona(client, "双实例锁保护")
    created = studio_creations.create_creation(settings, p1, title="运行中作品")
    cid = created["id"]

    # Simulate an active running creation + active write lock + in-flight journal held by instance #1
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute("UPDATE studio_creations SET delegation_status='running' WHERE id=?", (cid,))
    finally:
        conn.close()
    jpath = studio_creations._journal_path(settings, cid)
    jpath.parent.mkdir(parents=True, exist_ok=True)
    jpath.write_text('{"corrupt_in_flight": true}', encoding="utf-8")

    try:
        # Attempt to boot a second FastAPI lifespan against the SAME DB (already owned by `client`)
        from fastapi.testclient import TestClient
        from app.main import create_app

        app2 = create_app()
        with pytest.raises(RuntimeError, match="已有活动API生命周期|已经有活动API生命周期"):
            with TestClient(app2):
                pass

        # Instance #1 state MUST remain completely untouched (NOT flipped to needs_verification!)
        conn = connect(settings.db_path)
        try:
            row = conn.execute("SELECT delegation_status FROM studio_creations WHERE id=?", (cid,)).fetchone()
            assert row["delegation_status"] == "running"
        finally:
            conn.close()
        assert jpath.is_file()
    finally:
        jpath.unlink(missing_ok=True)
        conn = connect(settings.db_path)
        try:
            with tx(conn):
                conn.execute("UPDATE studio_creations SET delegation_status='idle' WHERE id=?", (cid,))
        finally:
            conn.close()


def test_p1_02_recovery_exception_still_releases_single_instance_ownership(settings, monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import create_app

    def _boom(_settings):
        raise ValueError("injected_recovery_failure")

    monkeypatch.setattr(studio_creations, "recover_on_restart", _boom)
    app1 = create_app()
    with pytest.raises(ValueError, match="injected_recovery_failure"):
        with TestClient(app1):
            pass

    # Ownership MUST have been released in finally so a subsequent normal startup succeeds
    monkeypatch.undo()
    app2 = create_app()
    with TestClient(app2) as tc:
        r = tc.get("/api/health", headers={"Authorization": f"Bearer {settings.api_token}"})
        assert r.status_code == 200


# ---------------------------------------------------------------------------
# P1-03: Persistent needs_verification write guard across write/edit/shell
# ---------------------------------------------------------------------------

def test_p1_03_unrecovered_journal_blocks_fs_writes_and_shell_while_preserving_readonly_and_siblings(
    client, settings, monkeypatch
):
    p1 = _make_persona(client, "现场保护测试")
    c_bad = studio_creations.create_creation(settings, p1, title="异常待核实作品")
    c_ok = studio_creations.create_creation(settings, p1, title="健康作品")
    cid_bad = c_bad["id"]
    cid_ok = c_ok["id"]

    ws_bad = studio_creations.creation_workspace_dir(p1, cid_bad)
    ws_ok = studio_creations.creation_workspace_dir(p1, cid_ok)
    (ws_bad / "index.html").write_text("<h1>ORIGINAL_SCENE</h1>", encoding="utf-8")
    (ws_ok / "index.html").write_text("<h1>HEALTHY</h1>", encoding="utf-8")

    # Inject corrupt journal and run restart recovery -> enters needs_verification
    jpath = studio_creations._journal_path(settings, cid_bad)
    jpath.parent.mkdir(parents=True, exist_ok=True)
    jpath.write_text('{"stage": "swapped", "bad": true}', encoding="utf-8")
    try:
        studio_creations.recover_on_restart(settings)

        # Stub executor enabled + broker calls so we verify API-side guard without needing host systemd broker
        monkeypatch.setattr(daily_executor, "enabled", lambda _s=None: True)
        fs_called: list[str] = []
        shell_called: list[str] = []
        monkeypatch.setattr(daily_executor, "_fs_call", lambda env, name, args, att: (fs_called.append(name), {"ok": True})[1])
        monkeypatch.setattr(daily_executor, "run_command", lambda *a, **kw: (shell_called.append("run_shell"), {"ok": True})[1])

        rel_bad = studio_creations.creation_rel_workspace_path(cid_bad)
        rel_ok = studio_creations.creation_rel_workspace_path(cid_ok)

        # 1. write_file & edit_file targeting blocked creation MUST be rejected BEFORE broker
        for tool in ("write_file", "edit_file"):
            with pytest.raises(Conflict) as exc_info:
                daily_executor.call(
                    settings, p1, "conv_1", tool,
                    {"path": f"{rel_bad}/index.html", "content": "OVERWRITE"},
                )
            assert exc_info.value.detail.get("code_hint") == "creation_recovery_blocked"
        assert fs_called == []

        # 2. run_shell in blocked dir, workspace root, or referencing blocked cid MUST be rejected
        with pytest.raises(Conflict):
            daily_executor.call(settings, p1, "conv_1", "run_shell", {"command": "echo hi > index.html", "cwd": rel_bad})
        with pytest.raises(Conflict):
            daily_executor.call(settings, p1, "conv_1", "run_shell", {"command": "ls"})  # root cwd is ancestor of blocked dir
        with pytest.raises(Conflict):
            daily_executor.call(
                settings, p1, "conv_1", "run_shell",
                {"command": f"rm -rf ../{cid_bad}/index.html", "cwd": rel_ok},
            )
        assert shell_called == []

        # 3. Read-only access on blocked creation is preserved
        res_ro = daily_executor.call(settings, p1, "conv_1", "read_file", {"path": f"{rel_bad}/index.html"})
        assert res_ro["ok"] is True

        # 4. Healthy sibling creation remains writable via write_file and isolated run_shell
        res_ok_w = daily_executor.call(
            settings, p1, "conv_1", "write_file",
            {"path": f"{rel_ok}/note.txt", "content": "ok"},
        )
        assert res_ok_w["ok"] is True
        res_ok_sh = daily_executor.call(
            settings, p1, "conv_1", "run_shell",
            {"command": "echo ok", "cwd": rel_ok},
        )
        assert res_ok_sh["ok"] is True

        # 5. Original scene file untouched
        assert (ws_bad / "index.html").read_text(encoding="utf-8") == "<h1>ORIGINAL_SCENE</h1>"

        # 6. After explicit human resolution, write_file on cid_bad succeeds again
        studio_creations.resolve_unrecovered_journal(settings, cid_bad, note="人工核实完成")
        res_after = daily_executor.call(
            settings, p1, "conv_1", "write_file",
            {"path": f"{rel_bad}/index.html", "content": "AFTER_RESOLVE"},
        )
        assert res_after["ok"] is True
    finally:
        jpath.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# P1-06: Concurrent rework / archive / pointer change during check_snapshot
# ---------------------------------------------------------------------------

def _prepare_accepted_version(settings, p1: str, cid: str, html: str) -> str:
    ws_dir = studio_creations.creation_workspace_dir(p1, cid)
    (ws_dir / "index.html").write_text(html, encoding="utf-8")
    snap = studio_creations.create_snapshot(settings, cid, persona_id=p1)
    vid = snap["id"]
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "UPDATE studio_versions SET check_status='passed', review_status='accepted' WHERE id=?",
                (vid,),
            )
    finally:
        conn.close()
    return vid


def test_p1_06_publish_rejects_concurrent_rework_archive_and_pointer_change(client, settings, monkeypatch):
    p1 = _make_persona(client, "上架竞态测试")
    created = studio_creations.create_creation(settings, p1, title="竞态作品")
    cid = created["id"]

    v1 = _prepare_accepted_version(settings, p1, cid, "<h1>v1</h1>")
    studio_publish.set_creation_visibility(settings, cid, "publish", persona_id=p1, version_id=v1)
    assert studio_creations.get_creation(settings, cid)["published_version_id"] == v1

    v2 = _prepare_accepted_version(settings, p1, cid, "<h1>v2</h1>")
    real_check = studio_preview.check_snapshot

    # Case 1: Concurrent rework while check_snapshot runs -> publish MUST fail, v1 stays published
    def _check_then_rework(*args, **kwargs):
        res = real_check(*args, **kwargs)
        studio_publish.review_creation(settings, cid, v2, "rework", persona_id=p1, note="发现布局问题")
        return res

    monkeypatch.setattr(studio_preview, "check_snapshot", _check_then_rework)
    with pytest.raises(Conflict) as exc1:
        studio_publish.set_creation_visibility(settings, cid, "publish", persona_id=p1, version_id=v2)
    assert exc1.value.detail.get("code_hint") == "version_not_accepted"
    assert studio_creations.get_creation(settings, cid)["published_version_id"] == v1

    # Re-accept v2 for Case 2
    studio_publish.review_creation(settings, cid, v2, "accepted", persona_id=p1)

    # Case 2: Concurrent unpublish (published_version_id pointer changes) -> MUST fail
    def _check_then_unpublish(*args, **kwargs):
        res = real_check(*args, **kwargs)
        studio_publish.set_creation_visibility(settings, cid, "unpublish", actor="owner", reason="紧急撤下")
        return res

    monkeypatch.setattr(studio_preview, "check_snapshot", _check_then_unpublish)
    with pytest.raises(Conflict) as exc2:
        studio_publish.set_creation_visibility(settings, cid, "publish", persona_id=p1, version_id=v2)
    assert exc2.value.detail.get("code_hint") == "published_pointer_changed"
    assert studio_creations.get_creation(settings, cid)["published_version_id"] is None

    # Case 3: Concurrent archive -> MUST fail
    def _check_then_archive(*args, **kwargs):
        res = real_check(*args, **kwargs)
        studio_creations.set_lifecycle_status(settings, cid, "archived", persona_id=p1)
        return res

    monkeypatch.setattr(studio_preview, "check_snapshot", _check_then_archive)
    with pytest.raises(Conflict) as exc3:
        studio_publish.set_creation_visibility(settings, cid, "publish", persona_id=p1, version_id=v2)
    assert exc3.value.detail.get("code_hint") == "lifecycle_changed"
    assert studio_creations.get_creation(settings, cid)["published_version_id"] is None

