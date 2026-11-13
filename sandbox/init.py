#!/usr/bin/env python3
"""沙盒内的 PID 1：**先自检降权，再 fork 载荷**；载荷退出即退出，带动整个命名空间销毁。

为什么需要它（第二轮的真漏洞）：

  上一轮把载荷直接跑成命名空间的 PID 1，靠 `killpg` 收尸。可是 `killpg` 只认
  **进程组**——载荷里一句 `setsid sleep 999` 就换了个会话和进程组，`killpg` 从此
  看不见它。报告里那句"超时杀整个进程组"听着挺硬气，实际上被一个标准工具就绕过了。

  正确的收尸边界是**命名空间**，不是进程组。PID 命名空间的规则是：init（PID 1）
  一旦终止，内核把该命名空间内所有进程一并 SIGKILL。所以只需保证"init 死得比
  载荷晚、载荷退出后 init 立刻退出"，逃到天涯海角的 `setsid` 子进程都会被内核抹掉，
  跟它自己换了多少个进程组毫无关系。

  顺带解决第二个问题：PID 1 对"默认动作"的信号是免疫的（内核专门忽略之），
  所以上一轮 SIGTERM 对载荷根本没效果，每次都白等 2 秒再 SIGKILL。现在 init
  自己接管 SIGTERM 并转发给载荷，载荷有机会体面退出。

第三轮补的洞（审阅指出：摘不掉能力也照样跑，还照样报 full）：

  `prctl(PR_CAPBSET_DROP)` 是**会失败**的。上一版把失败收集成一个字符串就继续
  fork，于是"降权失败"这件事只留在日志里，启动器那边根本看不见，结果里还写着
  "bounding set 摘除：admin"。这是**把请求当成了结果**。

  现在改成一道闸：
    1) 摘能力 → 任何非 EINVAL 的失败都算失败；
    2) 从 /proc/self/status 的 CapBnd **反读**实际掩码，逐个核对要求的能力是否已消失；
    3) 请求了 seccomp 就核对 Seccomp 字段是不是 2（filter 模式）；
    4) 任何一项不过 → 打印回执（ok=false）→ `os._exit(78)`，**载荷一个字节都不执行**。

  回执是一行 JSON（前缀 `AEVORA_INIT_ATTEST `，写到 stderr），启动器据此填写结果，
  而不是自己猜。注意：闸在 fork **之前**关，所以"能不能跑"不依赖这行回执——
  回执只负责让上层别报错数。

注意：init 自己**不**做任何挂载动作，也不解析用户输入。
"""

from __future__ import annotations

import argparse
import ctypes
import errno
import json
import os
import signal
import sys

PR_CAPBSET_DROP = 24
PR_CAPBSET_READ = 23

ATTEST_PREFIX = "AEVORA_INIT_ATTEST "
ATTEST_VERSION = 1
EXIT_INIT_REFUSED = 78  # EX_CONFIG：init 层拒绝启动载荷（不是载荷自己的退出码）

# 默认摘掉的管理能力。CAP_DAC_OVERRIDE(1) 留着：不少工具以 root 身份跑，
# 摘了会莫名其妙读不到自己刚写的文件，排查成本比收益高。
ADMIN_CAPS = {
    2: "CAP_DAC_READ_SEARCH",  # 配合 open_by_handle_at 可绕过路径权限
    9: "CAP_LINUX_IMMUTABLE",
    12: "CAP_NET_ADMIN",
    13: "CAP_NET_RAW",
    16: "CAP_SYS_MODULE",
    17: "CAP_SYS_RAWIO",
    19: "CAP_SYS_PTRACE",
    21: "CAP_SYS_ADMIN",  # 就是被点名的那一个
    22: "CAP_SYS_BOOT",
    24: "CAP_SYS_RESOURCE",
    25: "CAP_SYS_TIME",
    33: "CAP_MAC_ADMIN",
    34: "CAP_SYSLOG",
    38: "CAP_PERFMON",
    39: "CAP_BPF",
    40: "CAP_CHECKPOINT_RESTORE",
}

CAP_NAMES = {
    0: "CAP_CHOWN", 1: "CAP_DAC_OVERRIDE", 2: "CAP_DAC_READ_SEARCH", 3: "CAP_FOWNER",
    4: "CAP_FSETID", 5: "CAP_KILL", 6: "CAP_SETGID", 7: "CAP_SETUID", 8: "CAP_SETPCAP",
    9: "CAP_LINUX_IMMUTABLE", 10: "CAP_NET_BIND_SERVICE", 11: "CAP_NET_BROADCAST",
    12: "CAP_NET_ADMIN", 13: "CAP_NET_RAW", 14: "CAP_IPC_LOCK", 15: "CAP_IPC_OWNER",
    16: "CAP_SYS_MODULE", 17: "CAP_SYS_RAWIO", 18: "CAP_SYS_CHROOT", 19: "CAP_SYS_PTRACE",
    20: "CAP_SYS_PACCT", 21: "CAP_SYS_ADMIN", 22: "CAP_SYS_BOOT", 23: "CAP_SYS_NICE",
    24: "CAP_SYS_RESOURCE", 25: "CAP_SYS_TIME", 26: "CAP_SYS_TTY_CONFIG", 27: "CAP_MKNOD",
    28: "CAP_LEASE", 29: "CAP_AUDIT_WRITE", 30: "CAP_AUDIT_CONTROL", 31: "CAP_SETFCAP",
    32: "CAP_MAC_OVERRIDE", 33: "CAP_MAC_ADMIN", 34: "CAP_SYSLOG", 35: "CAP_WAKE_ALARM",
    36: "CAP_BLOCK_SUSPEND", 37: "CAP_AUDIT_READ", 38: "CAP_PERFMON", 39: "CAP_BPF",
    40: "CAP_CHECKPOINT_RESTORE",
}


def _libc():
    lib = ctypes.CDLL(None, use_errno=True)
    lib.prctl.restype = ctypes.c_int
    lib.prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
    return lib


def read_status_field(name: str, default: str = "") -> str:
    """从 /proc/self/status 读一个字段。读的是**内核视角**，不是自己以为的。"""
    try:
        with open("/proc/self/status", "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if line.startswith(name + ":"):
                    return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return default


def capbnd_mask() -> int | None:
    raw = read_status_field("CapBnd", "")
    if not raw:
        return None
    try:
        return int(raw, 16)
    except ValueError:
        return None


def caps_still_present(required: dict[int, str], mask: int | None) -> list[str]:
    if mask is None:
        return [f"{n}（无法读取 CapBnd）" for n in sorted(required)]
    return [name for cap, name in sorted(required.items()) if mask & (1 << cap)]


def drop_bounding_caps(mode: str) -> tuple[dict[int, str], list[str]]:
    """从 bounding set 摘能力。返回 (要求消失的集合, 失败列表)。

    bounding set 跨 exec 保留，所以这是真降权：载荷重新 exec 一个 uid 0 的程序
    也拿不回 CAP_SYS_ADMIN。capset 做不到这一点（uid 0 的 exec 会把 permitted
    重新填满），所以这里只用 PR_CAPBSET_DROP。
    """
    if mode == "none":
        return {}, []
    caps = dict(ADMIN_CAPS) if mode == "admin" else {c: CAP_NAMES.get(c, f"cap{c}") for c in range(0, 41)}
    lib = _libc()

    # SETPCAP(8) 必须最后摘：摘掉它就没法继续摘别人了
    order = sorted(caps, key=lambda c: (c == 8, c))
    failed: list[str] = []
    for cap in order:
        if lib.prctl(PR_CAPBSET_DROP, cap, 0, 0, 0) != 0:
            err = ctypes.get_errno()
            # EINVAL = 内核不认识这个编号，不算失败
            if err != errno.EINVAL:
                failed.append(f"{caps[cap]}({errno.errorcode.get(err, err)})")
    return caps, failed


def seccomp_state() -> str:
    """Seccomp: 0=未启用 1=strict 2=filter。我们要的是 2。"""
    raw = read_status_field("Seccomp", "0")
    return {"0": "none", "1": "strict", "2": "filter"}.get(raw, f"unknown({raw})")


def emit(attest: dict) -> None:
    attest.setdefault("v", ATTEST_VERSION)
    try:
        sys.stderr.write(ATTEST_PREFIX + json.dumps(attest, ensure_ascii=False) + "\n")
        sys.stderr.flush()
    except (OSError, ValueError):
        pass


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--seccomp", action="store_true", help="安装 seccomp deny-list")
    parser.add_argument("--no-seccomp", action="store_true", help="不装 seccomp（调试用）")
    parser.add_argument("--caps", choices=["all", "admin", "none"], default="admin")
    # token 只做一件事：让 /proc/<pid>/cmdline 能认出"这是哪一次运行"。
    # 它不参与任何鉴权，也不需要在这里使用——被读出来就是它的全部用途。
    # 恢复流程要靠它把"run.py 已经死了、这棵树还活着"的情况分辨出来。
    parser.add_argument("--token", default="")
    parser.add_argument("cmd", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv[1:])

    cmd = args.cmd[1:] if args.cmd and args.cmd[0] == "--" else args.cmd
    if not cmd:
        print("init: 缺少要执行的命令", file=sys.stderr)
        return 2

    attest: dict = {
        "caps_requested": args.caps,
        "caps_effective": args.caps,
        "seccomp_requested": bool(args.seccomp and not args.no_seccomp),
        "ok": False,
    }
    refuse_reasons: list[str] = []

    # ── 1) seccomp ──
    if args.seccomp and not args.no_seccomp:
        try:
            import seccomp_filter

            seccomp_filter.install()
        except Exception as exc:  # noqa: BLE001
            # 失败即关闭：宁可不跑，也不要在"以为堵住了"的状态下跑
            refuse_reasons.append(f"seccomp 安装失败：{exc}")
    actual_seccomp = seccomp_state()
    attest["seccomp"] = actual_seccomp
    if args.seccomp and not args.no_seccomp and actual_seccomp != "filter":
        refuse_reasons.append(f"seccomp 未达 filter 模式（实际 {actual_seccomp}）")

    # ── 2) capability bounding set ──
    required, failed = drop_bounding_caps(args.caps)
    mask = capbnd_mask()
    still = caps_still_present(required, mask)
    attest.update({
        "caps_dropped": len(required) - len(failed),
        "caps_required": sorted(required.values()),
        "caps_failed": failed,
        "caps_still_present": still,
        "capbnd": f"0x{mask:016x}" if mask is not None else None,
    })
    if failed:
        refuse_reasons.append("能力摘除失败：" + ", ".join(failed))
    if still:
        # 有失败时 still 必然非空，这里只补"没报失败但仍在"这种更诡异的情况
        refuse_reasons.append("要求的 capability 仍在 bounding set 中：" + ", ".join(still))

    if refuse_reasons:
        attest["error"] = "；".join(dict.fromkeys(refuse_reasons))
        emit(attest)
        print("init: 降权未达要求，拒绝启动载荷：" + attest["error"], file=sys.stderr)
        return EXIT_INIT_REFUSED

    attest["ok"] = True
    emit(attest)

    # 处理函数必须在 fork **之前**装好：否则 fork 与 signal.signal 之间有一个空窗，
    # 这期间到的 SIGTERM 会被"忽略"吃掉，载荷就成了收不掉的钉子。
    target: dict[str, int] = {"pid": 0}

    def forward(signum, _frame):
        pid = target["pid"]
        if not pid:
            return
        try:
            os.kill(pid, signum)
        except ProcessLookupError:
            pass

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT):
        signal.signal(sig, forward)

    child = os.fork()
    if child == 0:
        # 关键：把信号处置与屏蔽字恢复成默认再 exec。
        # 外层的 unshare/systemd 链把 SIGTERM 设成了 SIG_IGN，而"忽略"这个处置
        # **跨 exec 会保留**（重置成 SIG_DFL 的只有"处理函数"）。不显式恢复的话，
        # 载荷会一路无视 SIGTERM，超时永远只能靠 SIGKILL 硬杀——上一版就是这样：
        # 每次超时都白等满整个宽限期。
        for signo in range(1, signal.NSIG):
            if signo in (signal.SIGKILL, signal.SIGSTOP):
                continue
            try:
                signal.signal(signo, signal.SIG_DFL)
            except (OSError, ValueError):
                pass
        try:
            signal.pthread_sigmask(signal.SIG_SETMASK, [])
        except (OSError, ValueError):
            pass
        try:
            os.execv(cmd[0], cmd)
        except OSError as exc:
            print(f"init: 无法执行 {cmd[0]}：{exc}", file=sys.stderr)
            os._exit(127)

    target["pid"] = child

    # 把外部信号转给载荷。载荷自己的进程组已经收到过一遍（killpg），
    # 这里转发是因为载荷也可能改成自己的处理函数、甚至已换进自己的进程组。
    rc = 0
    while True:
        try:
            pid, status = os.wait()
        except ChildProcessError:
            break
        except InterruptedError:
            continue
        if pid == child:
            if os.WIFSIGNALED(status):
                rc = 128 + os.WTERMSIG(status)
            else:
                rc = os.WEXITSTATUS(status)
            break

    # 这里直接退出是关键一步：init 一没，内核 zap 掉本命名空间内所有残留进程，
    # 包括那些 setsid 跑掉的。不 reap、不等待——等下去反而给了逃逸者活路。
    os._exit(rc)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
