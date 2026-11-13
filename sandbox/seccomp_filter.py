#!/usr/bin/env python3
"""极简 seccomp 过滤器：**deny-list**，不是白名单。

老实说清楚它是什么：这是"禁止管理类系统调用"，不是完整的系统调用沙箱。
白名单式 seccomp（只放行明确需要的那几十个 syscall）才是硬隔离，但需要逐个
程序调配名单，属于后续工作。这一层现在解决的是很具体的问题——
userns 里那个 CAP_SYS_ADMIN 太好用：进程可以自己 `mount` 盖住目录、`unshare`
造新命名空间、`ptrace` 同一 uid 的兄弟进程、`bpf`/`perf_event_open` 摸内核。
把这些入口堵掉，"沙盒内还留着管理权限"就不再是一句免责声明。

拦截一律返回 EPERM（不是 kill）：让程序自己失败、自己能报错，
比莫名其妙被内核杀掉好排查。
"""

from __future__ import annotations

import ctypes
import errno
import platform
import sys

# seccomp_data 里的 arch 字段值（audit 架构号）
AUDIT_ARCH = {
    "x86_64": 0xC000003E,
    "aarch64": 0xC00000B7,
}

# 要拦的 syscall：名字 → 各架构编号。仅列本机可能用到的两种架构。
BLOCKED: dict[str, dict[str, int]] = {
    # 挂载体系：能改文件系统视图就能把 chroot 糊掉
    "mount": {"x86_64": 165, "aarch64": 40},
    "umount2": {"x86_64": 166, "aarch64": 39},
    "pivot_root": {"x86_64": 155, "aarch64": 41},
    "chroot": {"x86_64": 161, "aarch64": 51},
    "move_mount": {"x86_64": 429, "aarch64": 429},
    "fsopen": {"x86_64": 430, "aarch64": 430},
    "fsconfig": {"x86_64": 431, "aarch64": 431},
    "fsmount": {"x86_64": 432, "aarch64": 432},
    "fspick": {"x86_64": 433, "aarch64": 433},
    "open_tree": {"x86_64": 428, "aarch64": 428},
    "mount_setattr": {"x86_64": 442, "aarch64": 442},
    # 命名空间：造新 ns 是提权的常规起手式
    "unshare": {"x86_64": 272, "aarch64": 97},
    "setns": {"x86_64": 308, "aarch64": 268},
    # 进程注入与窥探（同一 uid 的兄弟进程在 landlock 模式下是看得见的）
    "ptrace": {"x86_64": 101, "aarch64": 117},
    "process_vm_readv": {"x86_64": 310, "aarch64": 270},
    "process_vm_writev": {"x86_64": 311, "aarch64": 271},
    # 内核模块 / 启动 / 时钟 / 主机名：沙盒里一概不需要
    "init_module": {"x86_64": 175, "aarch64": 105},
    "finit_module": {"x86_64": 313, "aarch64": 273},
    "delete_module": {"x86_64": 176, "aarch64": 106},
    "kexec_load": {"x86_64": 246, "aarch64": 104},
    "kexec_file_load": {"x86_64": 320, "aarch64": 294},
    "reboot": {"x86_64": 169, "aarch64": 142},
    "swapon": {"x86_64": 167, "aarch64": 224},
    "swapoff": {"x86_64": 168, "aarch64": 225},
    "sethostname": {"x86_64": 170, "aarch64": 161},
    "setdomainname": {"x86_64": 171, "aarch64": 162},
    "acct": {"x86_64": 163, "aarch64": 89},
    # 绕过路径权限的句柄接口（open_by_handle_at 是经典容器逃逸手法之一）
    "open_by_handle_at": {"x86_64": 304, "aarch64": 265},
    "name_to_handle_at": {"x86_64": 303, "aarch64": 264},
    # 内核观测面
    "bpf": {"x86_64": 321, "aarch64": 280},
    "perf_event_open": {"x86_64": 298, "aarch64": 241},
    "userfaultfd": {"x86_64": 323, "aarch64": 282},
    # io_uring：自己实现了一套文件访问路径，是绕开 Landlock 的老路子
    "io_uring_setup": {"x86_64": 425, "aarch64": 425},
    "io_uring_enter": {"x86_64": 426, "aarch64": 426},
    "io_uring_register": {"x86_64": 427, "aarch64": 427},
    "iopl": {"x86_64": 172, "aarch64": 0},
    "ioperm": {"x86_64": 173, "aarch64": 0},
}

# BPF 指令常量
_LD_W_ABS = 0x20  # BPF_LD | BPF_W | BPF_ABS
_JEQ_K = 0x15  # BPF_JMP | BPF_JEQ | BPF_K
_RET_K = 0x06  # BPF_RET | BPF_K

_RET_ALLOW = 0x7FFF0000
_RET_KILL = 0x80000000  # KILL_PROCESS：架构都不对，直接杀，别猜
_RET_EPERM = 0x00050000 | errno.EPERM

PR_SET_NO_NEW_PRIVS = 38
PR_SET_SECCOMP = 22
SECCOMP_MODE_FILTER = 2


class _SockFilter(ctypes.Structure):
    _fields_ = [
        ("code", ctypes.c_ushort),
        ("jt", ctypes.c_ubyte),
        ("jf", ctypes.c_ubyte),
        ("k", ctypes.c_uint),
    ]


class _SockFprog(ctypes.Structure):
    _fields_ = [
        ("len", ctypes.c_ushort),
        ("filter", ctypes.POINTER(_SockFilter)),
    ]


def syscall_numbers(machine: str | None = None) -> list[tuple[str, int]]:
    arch = machine or platform.machine()
    if arch not in AUDIT_ARCH:
        raise RuntimeError(f"没有 {arch} 的 syscall 表，不敢瞎猜编号")
    out = []
    for name, table in BLOCKED.items():
        nr = table.get(arch)
        if nr:  # 0 表示该架构上不存在
            out.append((name, nr))
    return out


def build_program(machine: str | None = None) -> tuple[ctypes.Array, list[str]]:
    arch = machine or platform.machine()
    audit_arch = AUDIT_ARCH[arch]
    entries = syscall_numbers(arch)
    names = [n for n, _ in entries]

    n = len(names)
    # 布局：[0] 取 arch  [1] 比对 arch  [2] 取 nr  [3..3+n-1] 逐条比对
    #        [3+n] 放行  [3+n+1] EPERM  [3+n+2] KILL
    idx_allow = 3 + n
    idx_errno = idx_allow + 1
    idx_kill = idx_errno + 1

    prog = [
        _SockFilter(_LD_W_ABS, 0, 0, 4),  # offsetof(seccomp_data, arch)
        _SockFilter(_JEQ_K, 0, idx_kill - 1 - 1, audit_arch),
        _SockFilter(_LD_W_ABS, 0, 0, 0),  # offsetof(seccomp_data, nr)
    ]
    for i, (_, nr) in enumerate(entries):
        # 命中就跳到 EPERM；不命中接着比下一条
        prog.append(_SockFilter(_JEQ_K, idx_errno - (3 + i) - 1, 0, nr))
    prog.append(_SockFilter(_RET_K, 0, 0, _RET_ALLOW))
    prog.append(_SockFilter(_RET_K, 0, 0, _RET_EPERM))
    prog.append(_SockFilter(_RET_K, 0, 0, _RET_KILL))

    arr = (_SockFilter * len(prog))(*prog)
    return arr, names


def install(machine: str | None = None) -> str:
    """给本进程装上过滤器；之后 fork/exec 的后代全部继承。"""
    arr, names = build_program(machine)
    fprog = _SockFprog(len(arr), ctypes.cast(arr, ctypes.POINTER(_SockFilter)))

    libc = ctypes.CDLL(None, use_errno=True)
    # 必须声明 argtypes：否则 Python 整数按 32 位 int 传，指针被截断 → prctl 报 EFAULT
    libc.prctl.restype = ctypes.c_int
    libc.prctl.argtypes = [
        ctypes.c_int,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_ulong,
    ]

    if libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        err = ctypes.get_errno()
        raise OSError(err, f"prctl(PR_SET_NO_NEW_PRIVS) 失败：{errno.errorcode.get(err, err)}")

    if libc.prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, ctypes.addressof(fprog), 0, 0) != 0:
        err = ctypes.get_errno()
        raise OSError(err, f"prctl(PR_SET_SECCOMP) 失败：{errno.errorcode.get(err, err)}")

    return f"seccomp deny-list 生效：拦 {len(names)} 个管理类 syscall（EPERM）"


if __name__ == "__main__":
    # 自测：装上之后 mount/unshare 必须 EPERM，普通写文件必须照常
    note = install()
    print(note)
    libc = ctypes.CDLL(None, use_errno=True)
    for label, fn in (
        ("unshare(CLONE_NEWNS)", lambda: libc.unshare(0x00020000)),
        ("mount(tmpfs)", lambda: libc.mount(b"tmpfs", b"/mnt", b"tmpfs", 0, None)),
    ):
        ctypes.set_errno(0)
        rc = fn()
        err = ctypes.get_errno()
        print(f"  {label:<22} rc={rc} errno={errno.errorcode.get(err, err)}")
    sys.exit(0)
