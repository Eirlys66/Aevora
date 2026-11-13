"""路径安全测试：穿越、符号链接逃逸、项目名白名单。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from app.security import PathSecurityError, resolve_within, validate_project_name


def test_project_name_rejects_traversal():
    for bad in ["../etc", "a/b", "", "  ", ".", "..", "a" * 80, "-leading-dash"]:
        with pytest.raises(PathSecurityError):
            validate_project_name(bad)


def test_project_name_accepts_normal():
    for good in ["demo", "my-app", "app_1", "A1", "a.b"]:
        assert validate_project_name(good) == good


def test_resolve_within_rejects_parent_traversal(tmp_path: Path):
    root = tmp_path / "projects"
    root.mkdir()
    with pytest.raises(PathSecurityError):
        resolve_within(root, "../outside")
    with pytest.raises(PathSecurityError):
        resolve_within(root, "a/../../outside")


def test_resolve_within_allows_nested(tmp_path: Path):
    root = tmp_path / "projects"
    (root / "demo" / "src").mkdir(parents=True)
    resolved = resolve_within(root, "demo/src")
    assert resolved == (root / "demo" / "src").resolve()


def test_resolve_within_rejects_symlink_escape(tmp_path: Path):
    root = tmp_path / "projects"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("should not be reachable", encoding="utf-8")

    link = root / "escape"
    os.symlink(outside, link)

    # 字面量看是在 root 内，但 realpath 之后落在外面 → 必须拒绝
    with pytest.raises(PathSecurityError):
        resolve_within(root, "escape/secret.txt")


def test_sibling_prefix_not_treated_as_child(tmp_path: Path):
    """``/root/projectsX`` 不能被当成 ``/root/projects`` 的子路径。"""
    root = tmp_path / "projects"
    root.mkdir()
    sibling = tmp_path / "projectsX"
    sibling.mkdir()
    with pytest.raises(PathSecurityError):
        resolve_within(root, str(sibling / "file.txt"))
