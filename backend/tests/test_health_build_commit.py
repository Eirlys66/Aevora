"""Tests for OPS-VERSION startup-captured build_commit in /api/health and /api/meta."""

from __future__ import annotations

from app.api import routes_meta


def test_health_and_meta_expose_build_commit(client):
    h = client.get("/api/health")
    assert h.status_code == 200, h.text
    hd = h.json()
    assert isinstance(hd.get("build_commit"), str) and len(hd["build_commit"]) >= 7

    m = client.get("/api/meta")
    assert m.status_code == 200, m.text
    assert m.json().get("build_commit") == hd["build_commit"]


def test_read_git_commit_handles_normal_worktree_and_missing(tmp_path):
    # 1. Missing .git -> unknown
    assert routes_meta._read_git_commit(tmp_path / "no-git") == "unknown"

    # 2. Normal .git directory with symbolic ref
    r1 = tmp_path / "repo1"
    (r1 / ".git" / "refs" / "heads").mkdir(parents=True)
    (r1 / ".git" / "HEAD").write_text("ref: refs/heads/test\n", encoding="utf-8")
    (r1 / ".git" / "refs" / "heads" / "test").write_text("abcdef1234567890abcdef\n", encoding="utf-8")
    assert routes_meta._read_git_commit(r1) == "abcdef123456"

    # 3. Worktree .git file pointing to commondir + packed-refs
    common = tmp_path / "main-git"
    wt_git = common / "worktrees" / "wt1"
    wt_git.mkdir(parents=True)
    (wt_git / "commondir").write_text("../..\n", encoding="utf-8")
    (wt_git / "HEAD").write_text("ref: refs/heads/test\n", encoding="utf-8")
    (common / "packed-refs").write_text("# pack-refs\n11223344556677889900 refs/heads/test\n", encoding="utf-8")
    wt = tmp_path / "wt1"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {wt_git}\n", encoding="utf-8")
    assert routes_meta._read_git_commit(wt) == "112233445566"
