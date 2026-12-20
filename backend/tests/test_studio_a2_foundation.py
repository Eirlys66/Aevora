"""A2: Studio directory, ownership, cross-persona rejection, path traversal, versioning,
single-writer conflict protection, archive/restore, restart recovery, and builtin studio tools.
"""
from __future__ import annotations

from pathlib import Path
import pytest

from app.db import connect, tx
from app.errors import Conflict, Forbidden, InvalidRequest
from app.services import (
    daily_builtin_tools,
    daily_executor,
    daily_studio_tools,
    daily_tool_definitions,
    daily_tool_dispatch,
    studio_creations,
)
from app.services.daily_tool_context import ToolContext


@pytest.fixture(autouse=True)
def _isolated_exec_root(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(daily_executor, "ENV_ROOT", tmp_path / "aevora-env")


def _make_persona(client, label: str) -> str:
    resp = client.post("/api/daily/personas", json={"label": label})
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def test_creation_directory_immutable_id_and_rename_keeps_path(client, settings):
    p1 = _make_persona(client, "阿青")
    resp = client.post(
        "/api/studio/creations",
        json={"persona_id": p1, "title": "雨夜的车站", "summary": "小雨与站台", "kind": "interactive"},
    )
    assert resp.status_code == 201, resp.text
    created = resp.json()
    cid = created["id"]
    assert cid.startswith("creation_")
    assert created["session_id"].startswith("csess_")
    assert created["workspace_rel_path"] == f"creations/{cid}"

    ws_dir = studio_creations.creation_workspace_dir(p1, cid)
    assert ws_dir.is_dir()
    (ws_dir / "index.html").write_text("<h1>雨夜的车站</h1>", encoding="utf-8")

    # Renaming title must NOT move directory or break files.
    renamed = client.patch(
        f"/api/studio/creations/{cid}",
        json={"persona_id": p1, "title": "雨夜与雪景的车站", "summary": "加入雪景"},
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["title"] == "雨夜与雪景的车站"
    assert renamed.json()["workspace_rel_path"] == f"creations/{cid}"
    assert (ws_dir / "index.html").read_text(encoding="utf-8") == "<h1>雨夜的车站</h1>"


def test_cross_persona_access_is_strictly_rejected(client, settings):
    p1 = _make_persona(client, "人格甲")
    p2 = _make_persona(client, "人格乙")
    created = studio_creations.create_creation(settings, p1, title="甲的作品")
    cid = created["id"]
    ws_dir = studio_creations.creation_workspace_dir(p1, cid)
    (ws_dir / "index.html").write_text("<p>private</p>", encoding="utf-8")

    # Service-level cross-persona rejection
    with pytest.raises(Forbidden):
        studio_creations.get_creation(settings, cid, persona_id=p2)
    with pytest.raises(Forbidden):
        studio_creations.update_creation(settings, cid, persona_id=p2, title="越权改名")
    with pytest.raises(Forbidden):
        studio_creations.list_creation_files(settings, cid, persona_id=p2)
    with pytest.raises(Forbidden):
        studio_creations.read_creation_file(settings, cid, "index.html", persona_id=p2)
    with pytest.raises(Forbidden):
        studio_creations.create_snapshot(settings, cid, persona_id=p2)
    with pytest.raises(Forbidden):
        studio_creations.set_lifecycle_status(settings, cid, "archived", persona_id=p2)
    with pytest.raises(Forbidden):
        studio_creations.acquire_write_lock(settings, cid, "lock-p2", persona_id=p2)

    # HTTP-level cross-persona rejection
    assert client.get(f"/api/studio/creations/{cid}", params={"persona_id": p2}).status_code == 403
    assert client.get(f"/api/studio/creations/{cid}/files", params={"persona_id": p2}).status_code == 403
    assert client.get(f"/api/studio/creations/{cid}/file", params={"persona_id": p2, "path": "index.html"}).status_code == 403
    assert client.post(f"/api/studio/creations/{cid}/snapshots", json={"persona_id": p2}).status_code == 403


def test_path_traversal_and_symlink_escape_are_rejected(client, settings, tmp_path: Path):
    p1 = _make_persona(client, "安全测试")
    created = studio_creations.create_creation(settings, p1, title="路径护栏测试")
    cid = created["id"]
    ws_dir = studio_creations.creation_workspace_dir(p1, cid)
    (ws_dir / "index.html").write_text("ok", encoding="utf-8")

    # Traversal & absolute path rejected
    for bad in ("../secret.txt", "/etc/passwd", "src/../../outside.txt", "a/\x00b"):
        with pytest.raises(InvalidRequest):
            studio_creations.read_creation_file(settings, cid, bad, persona_id=p1)
        assert client.get(f"/api/studio/creations/{cid}/file", params={"persona_id": p1, "path": bad}).status_code == 422

    # External symlink inside creation dir rejected on both read and snapshot
    secret = tmp_path / "host_secret.txt"
    secret.write_text("TOP_SECRET", encoding="utf-8")
    link = ws_dir / "escape.txt"
    link.symlink_to(secret)
    with pytest.raises(InvalidRequest, match="符号链接"):
        studio_creations.read_creation_file(settings, cid, "escape.txt", persona_id=p1)
    with pytest.raises(InvalidRequest, match="符号链接"):
        studio_creations.create_snapshot(settings, cid, persona_id=p1)
    link.unlink()

    # Clean directory succeeds
    snap = studio_creations.create_snapshot(settings, cid, persona_id=p1)
    assert snap["version_no"] == 1
    assert snap["file_count"] == 1
    snap_path = studio_creations.snapshots_root(settings) / snap["snapshot_rel_path"]
    assert snap_path.is_dir()
    # Protected snapshot lives outside persona workspace!
    with pytest.raises(ValueError):
        snap_path.resolve().relative_to(daily_executor.workspace_path(p1).resolve())


def test_single_writer_lock_and_staged_conflict_never_overwrites_persona_edits(client, settings, tmp_path: Path):
    p1 = _make_persona(client, "冲突保护")
    created = studio_creations.create_creation(settings, p1, title="冲突测试")
    cid = created["id"]
    ws_dir = studio_creations.creation_workspace_dir(p1, cid)
    (ws_dir / "index.html").write_text("v1-base", encoding="utf-8")

    base_sha, _, _, _ = studio_creations.compute_directory_digest(ws_dir)

    # Single-writer lock blocks second writer
    studio_creations.acquire_write_lock(settings, cid, "codex-run-1", persona_id=p1, ttl_seconds=600)
    with pytest.raises(Conflict):
        studio_creations.acquire_write_lock(settings, cid, "codex-run-2", persona_id=p1, ttl_seconds=600)

    # Persona edits workspace concurrently while Codex works in isolated staged copy
    staged_dir = tmp_path / "staged-1"
    staged_dir.mkdir()
    (staged_dir / "index.html").write_text("codex-new-rain", encoding="utf-8")
    (ws_dir / "index.html").write_text("persona-hand-edited", encoding="utf-8")

    outcome = studio_creations.merge_staged_changes(
        settings, cid, persona_id=p1, staged_dir=staged_dir, base_sha256=base_sha, owner_token="codex-run-1"
    )
    assert outcome["status"] == "conflict"
    # Persona's new edit is 100% preserved!
    assert (ws_dir / "index.html").read_text(encoding="utf-8") == "persona-hand-edited"
    # Staged output is preserved in conflict snapshot!
    conflict_file = studio_creations.snapshots_root(settings) / outcome["conflict_snapshot_rel_path"] / "index.html"
    assert conflict_file.read_text(encoding="utf-8") == "codex-new-rain"
    detail = studio_creations.get_creation(settings, cid, persona_id=p1)
    assert detail["delegation_status"] == "conflict"
    assert detail["write_lock_owner"] is None

    # Clean merge when base_sha matches succeeds and creates a codex snapshot
    fresh_base, _, _, _ = studio_creations.compute_directory_digest(ws_dir)
    studio_creations.acquire_write_lock(settings, cid, "codex-run-3", persona_id=p1, ttl_seconds=600)
    merged = studio_creations.merge_staged_changes(
        settings, cid, persona_id=p1, staged_dir=staged_dir, base_sha256=fresh_base, owner_token="codex-run-3"
    )
    assert merged["status"] == "merged"
    assert merged["version"]["source_kind"] == "codex"
    assert (ws_dir / "index.html").read_text(encoding="utf-8") == "codex-new-rain"


def test_archive_preserves_files_and_restore_does_not_republish(client, settings):
    p1 = _make_persona(client, "归档测试")
    created = studio_creations.create_creation(settings, p1, title="归档作品")
    cid = created["id"]
    ws_dir = studio_creations.creation_workspace_dir(p1, cid)
    (ws_dir / "index.html").write_text("keep me", encoding="utf-8")
    ver = studio_creations.create_snapshot(settings, cid, persona_id=p1)

    # Simulate a published version
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute("UPDATE studio_creations SET published_version_id=? WHERE id=?", (ver["id"], cid))
    finally:
        conn.close()

    archived = studio_creations.set_lifecycle_status(settings, cid, "archived", persona_id=p1)
    assert archived["lifecycle_status"] == "archived"
    assert archived["published_version_id"] is None
    assert archived["session_id"] == created["session_id"]
    assert (ws_dir / "index.html").read_text(encoding="utf-8") == "keep me"

    restored = studio_creations.set_lifecycle_status(settings, cid, "active", persona_id=p1)
    assert restored["lifecycle_status"] == "active"
    assert restored["published_version_id"] is None  # never auto-republishes!


def test_restart_recovery_clears_expired_locks_and_marks_running_needs_verification(client, settings):
    p1 = _make_persona(client, "重启恢复")
    created = studio_creations.create_creation(settings, p1, title="中断作品")
    cid = created["id"]
    sid = created["session_id"]

    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "UPDATE studio_creations SET delegation_status='running', "
                "write_lock_owner='crashed-worker', write_lock_expires_at='2020-01-01T00:00:00Z' WHERE id=?",
                (cid,),
            )
            conn.execute("UPDATE studio_sessions SET status='running' WHERE id=?", (sid,))
            conn.execute(
                "INSERT INTO studio_turns(id, session_id, creation_id, persona_id, seq, request_id, actor, mode, prompt_text, status, created_at, updated_at) "
                "VALUES ('cturn_1', ?, ?, ?, 1, 'req_1', 'persona', 'edit', '改雨滴', 'running', '2020-01-01T00:00:00Z', '2020-01-01T00:00:00Z')",
                (sid, cid, p1),
            )
    finally:
        conn.close()

    report = studio_creations.recover_on_restart(settings)
    assert report["locks_cleared"] == 1
    assert report["creations_marked_needs_verification"] == 1
    assert report["sessions_marked_needs_verification"] == 1
    assert report["turns_marked_needs_verification"] == 1

    detail = studio_creations.get_creation(settings, cid, persona_id=p1)
    assert detail["write_lock_owner"] is None
    assert detail["delegation_status"] == "needs_verification"


def test_builtin_studio_tool_group_discovery_and_persona_scoped_dispatch(client, settings):
    p1 = _make_persona(client, "阿青工具")
    p2 = _make_persona(client, "他人")

    available = daily_builtin_tools.catalog(daily_tool_definitions.MEMORY_TOOLS)
    described = daily_builtin_tools.describe(available, "studio")
    names = {t["function"]["name"] for t in described["tools"]}
    assert {"create_creation", "list_creations", "get_creation"} <= names

    from types import SimpleNamespace
    ctx_p1 = SimpleNamespace(settings=settings, persona_id=p1, conversation_id="conv_1", turn_id="turn_1")
    ctx_p2 = SimpleNamespace(settings=settings, persona_id=p2, conversation_id="conv_2", turn_id="turn_2")

    res_create = daily_tool_dispatch._select_handler("create_creation")(
        ctx_p1, "create_creation", {"title": "工具建作品", "kind": "game"}
    )
    cid = res_create["creation"]["id"]
    assert res_create["creation"]["persona_id"] == p1

    res_list = daily_tool_dispatch._select_handler("list_creations")(ctx_p1, "list_creations", {})
    assert any(item["id"] == cid for item in res_list["creations"])

    # Another persona cannot read p1's creation via studio tool
    with pytest.raises(Forbidden):
        daily_tool_dispatch._select_handler("get_creation")(ctx_p2, "get_creation", {"creation_id": cid})
