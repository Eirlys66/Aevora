#!/usr/bin/env python3
"""Landlock 前置包装：先给自己套上文件访问白名单，再 exec 真正的命令。

为什么单独一个文件，而不是把逻辑塞进 run.py：
  Landlock 是**进程内**限制（landlock_restrict_self 只影响调用者自己与它的后代），
  所以必须在本进程里限制完，再用 execv 原地变成目标程序。塞进 run.py 的话，
  受限的就是 run.py 自己了，管理端连日志都写不出去。

用法（一般不直接调，由 run.py 拼出来）：

  python3 landlock_exec.py --write /work --read /usr --read /etc -- /usr/bin/echo hi

语义：
  --write DIR   该目录可读写、可建删（白名单里唯一能改东西的地方）
  --read  DIR   只读 + 可执行（放解释器、库、配置）
  白名单之外：一律 EACCES。注意 Landlock 只管"访问"，不管"可见性"——
  stat 一个不存在的路径仍然返回 ENOENT，但已存在的系统路径 stat 依然成功。
"""

from __future__ import annotations

import argparse
import ctypes
import os
import sys

SYS_CREATE, SYS_ADD, SYS_RESTRICT = 444, 445, 446
RULE_PATH_BENEATH = 1
PR_SET_NO_NEW_PRIVS = 38

# Landlock ABI v1（Linux 5.13）支持的全部文件访问位，bit 0..12
EXECUTE = 1 << 0
WRITE_FILE = 1 << 1
READ_FILE = 1 << 2
READ_DIR = 1 << 3
REMOVE_DIR = 1 << 4
REMOVE_FILE = 1 << 5
MAKE_CHAR = 1 << 6
MAKE_DIR = 1 << 7
MAKE_REG = 1 << 8
MAKE_SOCK = 1 << 9
MAKE_FIFO = 1 << 10
MAKE_BLOCK = 1 << 11
MAKE_SYM = 1 << 12
ALL_FS = (1 << 13) - 1
READ_ONLY = READ_FILE | READ_DIR | EXECUTE


class _RulesetAttr(ctypes.Structure):
    _fields_ = [("handled_access_fs", ctypes.c_uint64)]


class _PathBeneath(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]


def landlock_abi(libc) -> int:
    """返回内核支持的 Landlock ABI 版本；0 或不支持时返回 0。"""
    abi = libc.syscall(SYS_CREATE, None, 0, 1)  # LANDLOCK_CREATE_RULESET_VERSION
    return abi if abi >= 1 else 0


def apply_landlock(write_dirs: list[str], read_dirs: list[str]) -> str:
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long

    abi = landlock_abi(libc)
    if abi < 1:
        raise RuntimeError(
            "内核不支持 Landlock（需要 5.13+ 且已启用 CONFIG_SECURITY_LANDLOCK）"
        )

    attr = _RulesetAttr(handled_access_fs=ALL_FS)
    ruleset = libc.syscall(SYS_CREATE, ctypes.byref(attr), ctypes.sizeof(attr), 0)
    if ruleset < 0:
        raise OSError(ctypes.get_errno(), "landlock_create_ruleset 失败")

    added_w, added_r = [], []

    def allow(path: str, access: int) -> bool:
        # 目录按 O_DIRECTORY 开（对整棵子树生效）；单文件（比如 /etc/passwd）退化为普通只读打开。
        # 早先只试 O_DIRECTORY，结果白名单里的文件全被静默跳过——绑定进来了却读不到。
        fd = None
        for flags in (os.O_RDONLY | os.O_DIRECTORY, os.O_RDONLY):
            try:
                fd = os.open(path, flags)
                break
            except OSError:
                continue
        if fd is None:
            return False  # 路径在沙盒里不存在（没 bind 进来），跳过
        try:
            # 非目录只能带"文件类"访问位：READ_DIR 与 MAKE_* 对非目录一律 EINVAL。
            # 白名单里的 /etc/passwd、/dev/null 这类单文件就撞在这上面。
            import stat as _stat

            if not _stat.S_ISDIR(os.fstat(fd).st_mode):
                access &= READ_FILE | WRITE_FILE | EXECUTE
            rule = _PathBeneath(allowed_access=access, parent_fd=fd)
            if libc.syscall(SYS_ADD, ruleset, RULE_PATH_BENEATH, ctypes.byref(rule), 0) < 0:
                raise OSError(ctypes.get_errno(), f"landlock_add_rule 失败：{path}")
        finally:
            os.close(fd)
        return True

    for d in write_dirs:
        if allow(d, ALL_FS):
            added_w.append(d)
    for d in read_dirs:
        if allow(d, READ_ONLY):
            added_r.append(d)

    if libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "prctl(PR_SET_NO_NEW_PRIVS) 失败")
    if libc.syscall(SYS_RESTRICT, ruleset, 0) < 0:
        raise OSError(ctypes.get_errno(), "landlock_restrict_self 失败")
    os.close(ruleset)

    return f"landlock ABI v{abi}；可写 {added_w}；只读 {len(added_r)} 个目录"


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--write", action="append", default=[])
    parser.add_argument("--read", action="append", default=[])
    parser.add_argument("--note-to", default=None, help="把生效说明写到这个文件（沙盒内可写路径）")
    parser.add_argument("cmd", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv[1:])

    cmd = args.cmd[1:] if args.cmd and args.cmd[0] == "--" else args.cmd
    if not cmd:
        print("landlock_exec: 缺少要执行的命令", file=sys.stderr)
        return 2
    if not args.write:
        print("landlock_exec: 必须至少给一个 --write（否则什么都写不了）", file=sys.stderr)
        return 2

    try:
        note = apply_landlock(args.write, args.read)
    except Exception as exc:  # noqa: BLE001
        # 失败即关闭：宁可跑不起来，也不要在"以为限住了"的状态下跑
        print(f"landlock_exec: {exc}", file=sys.stderr)
        return 3

    if args.note_to:
        try:
            with open(args.note_to, "w", encoding="utf-8") as fh:
                fh.write(note + "\n")
        except OSError:
            pass  # 说明写不出去不影响执行

    try:
        os.execv(cmd[0], cmd)
    except OSError as exc:
        print(f"landlock_exec: 无法执行 {cmd[0]}：{exc}", file=sys.stderr)
        return 127


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
