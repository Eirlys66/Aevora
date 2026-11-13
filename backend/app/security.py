"""路径与文件名安全。

规则（对应设计文档 §7）：
1. 任何落到文件系统的路径，解析后必须仍在**授权根**之内；
2. 拒绝 ``..`` 穿越；
3. 拒绝符号链接逃逸——先 ``realpath`` 解析再比对，而不是只比对字面量；
4. 项目名只允许字母数字与 ``._-``，且不能以 ``.`` 开头；
5. 上传文件名只当"名字"用，不当路径用：含 ``/``、``\\``、控制字符一律拒绝，
   存储路径全部由服务端生成（见 :mod:`app.services.artifacts`）。

这里只提供"判定与解析"，不执行任何文件操作。
"""

from __future__ import annotations

import os
import re
import unicodedata
from pathlib import Path

_PROJECT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
# C0 控制字符 + DEL：文件名里出现这些字符既无法正常显示，也常用于混淆扩展名。
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

# 文件名长度上限（Unicode 码位）。留足余量给服务端加的前缀与目录，
# 避免整条路径超过文件系统的 255 字节限制。
MAX_FILENAME_CHARS = 180


class PathSecurityError(ValueError):
    """路径越出授权范围，或项目名/文件名不合法。"""


def validate_project_name(name: str) -> str:
    """校验用户提交的项目名。这个值会被拼进目录路径，必须先过白名单。"""
    candidate = (name or "").strip()
    if not _PROJECT_NAME_RE.match(candidate):
        raise PathSecurityError(
            "项目名只允许字母、数字、下划线、点、短横线，且必须以字母或数字开头，长度 1-63"
        )
    if candidate in {".", ".."} or ".." in candidate:
        raise PathSecurityError("项目名不允许包含路径穿越片段")
    return candidate


def sanitize_filename(raw: str) -> str:
    """校验客户端提交的文件名，返回可安全落盘的名字。

    只做"拒绝"，不做"替换"：把 ``../x`` 悄悄改成 ``x`` 会让用户以为
    传的是另一个文件。宁可直接 422 告诉他这个名字不合法。

    通过校验的名字仍然**只作为名字片段**使用，实际存储路径由服务端
    拼接 ``<artifacts>/<项目>/<任务>/<日期>/<产物 id>__<名字>``，
    客户端无法指定绝对路径或目录。
    """
    name = unicodedata.normalize("NFC", raw or "").strip()

    if not name:
        raise PathSecurityError("文件名不能为空")
    if len(name) > MAX_FILENAME_CHARS:
        raise PathSecurityError(f"文件名过长：最多 {MAX_FILENAME_CHARS} 个字符")
    if _CONTROL_RE.search(name):
        raise PathSecurityError("文件名不能包含控制字符")
    if "/" in name or "\\" in name:
        raise PathSecurityError("文件名不能包含路径分隔符")
    if name in {".", ".."}:
        raise PathSecurityError("文件名不合法")
    if os.path.isabs(name) or (len(name) > 1 and name[1] == ":"):
        raise PathSecurityError("文件名不能是绝对路径或带盘符")
    return name


def resolve_within(root: Path, relative: str | Path) -> Path:
    """把 ``relative`` 解析成 ``root`` 内的真实绝对路径。

    解析后若落在 root 之外，抛 PathSecurityError。不做任何创建/写入动作。
    """
    root_real = os.path.realpath(str(root))
    raw = str(relative)

    if os.path.isabs(raw):
        joined = raw
    else:
        joined = os.path.join(root_real, raw)

    target_real = os.path.realpath(joined)

    # 用 commonpath 而不是 startswith：避免 /opt/aevora/projectsX 被误判为
    # /opt/aevora/projects 的子路径。
    try:
        common = os.path.commonpath([root_real, target_real])
    except ValueError:
        # 不同驱动器 / 不同根（Windows 上出现盘符差异时）一律视为越界
        raise PathSecurityError(f"路径不在授权根内：{relative!r}")

    if common != root_real:
        raise PathSecurityError(f"路径不在授权根内：{relative!r}")

    return Path(target_real)


def is_within(root: Path, target: Path) -> bool:
    """纯判定版本，用于校验数据库中已存的路径。"""
    try:
        resolve_within(root, target)
    except PathSecurityError:
        return False
    return True


def display_path(root: Path, target: Path) -> str:
    """转成相对授权根的展示路径，便于前端显示与审计。"""
    try:
        return Path(os.path.realpath(str(target))).relative_to(os.path.realpath(str(root))).as_posix()
    except ValueError:
        return str(target)
