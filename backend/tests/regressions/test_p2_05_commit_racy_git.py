"""P2-05 regression tests: deterministic racy-git stat-cache reproduction & 128-iteration
same-length / variable-length commit stability on codex_bridge.commits.commit_changes.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from codex_bridge.commits import CommitFailure, commit_changes
from test_workspace_codex import config, git  # noqa: F401


def _index_path(cfg) -> Path:
    return Path(cfg.git("rev-parse", "--path-format=absolute", "--git-path", "index"))


def test_p2_05_deterministic_same_mtime_same_length_rewrite_never_false_no_changes(config):
    """Deterministically reproduce the exact racy-git cross-second stat-cache collision:
    rewrite `a.txt` with DIFFERENT content of the EXACT SAME byte length and restore the
    exact previous (atime, mtime) while advancing `.git/index` mtime by +2s.
    """
    target = config.work / "a.txt"
    other = config.work / "untouched.txt"
    target.write_text("val=0000\n", encoding="utf-8")
    other.write_text("keep\n", encoding="utf-8")
    commit_changes(config, ["a.txt", "untouched.txt"], "seed racy test")

    index = _index_path(config)
    orig_st = target.stat()
    # Same byte length (9 bytes), different content!
    target.write_text("val=0001\n", encoding="utf-8")
    assert target.stat().st_size == orig_st.st_size
    os.utime(target, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
    # Advance index mtime past target mtime (simulating copyfile crossing a 1s boundary)
    idx_st = index.stat()
    os.utime(index, ns=(idx_st.st_atime_ns + 2_000_000_000, idx_st.st_mtime_ns + 2_000_000_000))

    # Also modify an unrelated file to verify scope is NEVER widened
    other.write_text("dirty-not-committed\n", encoding="utf-8")

    sha = commit_changes(config, ["a.txt"], "same-length racy-git rewrite")
    assert len(sha) == 40
    assert git(config.work, "show", f"{sha}:a.txt") == "val=0001"
    assert git(config.work, "show", f"{sha}:untouched.txt") == "keep"

    # Truly unchanged content MUST still raise no_changes
    with pytest.raises(CommitFailure) as exc_info:
        commit_changes(config, ["a.txt"], "should fail no changes")
    assert exc_info.value.code == "no_changes"


def test_p2_05_128_consecutive_same_and_variable_length_commits_zero_no_changes(config):
    target = config.work / "a.txt"
    target.write_text("val=0000\n", encoding="utf-8")
    commit_changes(config, ["a.txt"], "seed 128")

    for i in range(1, 129):
        if i % 2 == 1:
            payload = f"val={i:04d}\n"
        else:
            payload = f"var-{i}-" + ("x" * (i % 17)) + "\n"
        target.write_text(payload, encoding="utf-8")
        sha = commit_changes(config, ["a.txt"], f"iter {i}")
        assert len(sha) == 40

