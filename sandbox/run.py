#!/usr/bin/env python3
"""Aevora 沙盒启动器（独立工具，**不接入 Worker / 真实执行器**）。

把 `REPORT.md` 里量出来的选型封装成一次调用：给定工作目录和命令，
负责建最小根、断网、收口进程、清 fd、套 Landlock + seccomp、摘能力、限内存、
限进程数、限时长、收输出、超时整族收尸。

四条设计立场（先读这段再看代码）：

1. **失败即关闭。** 隔离层装不上就拒绝启动，绝不"以为限住了"继续跑。
   降权同理：capability 摘不掉时 init 直接 exit 78，载荷一个字节都不执行。
2. **不撒谎。** 结果里的 `isolation` 与 `resources` 都按**实测/内核回读**填写，
   不按请求填写。CPU 在本机限不住，就永远写 unenforced，不给空转的 CPUQuota。
3. **收尸边界是命名空间，不是进程组。** `killpg` 对 `setsid` 出来的子进程视而不见；
   真正兜底的是"PID 1 退出 → 内核 zap 整个命名空间"。见 init.py 的说明。
4. **隔离 ≠ 资源配额。** 这是两件事，结果里分成两个独立结构：

     isolation.status  访问边界：文件可见性、网络、进程可见性、seccomp、capability。
                       full / degraded / none / refused / failed
     resources.satisfied  资源配额是否满足声明的要求：memory / pids / cpu / disk / wall_clock。
                       `isolation=full` **不代表** CPU、pids、磁盘有上限。

   执行器应当两件事都看：`isolation.status == "full" and resources.satisfied`。

策略（`--policy`）：

  strict（默认）  mode=both、seccomp 开、capability 已摘、`--require-resources` 列出的
                  资源全部落实，缺一项就**拒绝启动**并返回 125。
  permissive      允许不达标，但结果里 `isolation.status` / `resources.satisfied`
                  如实标出，由调用方决定要不要用。

用法：

  python3 run.py --work /tmp/demo/work --timeout 10 -- /bin/echo hello
  python3 run.py --work DIR --payload DIR --json -- /usr/bin/python3 /opt/aevora/payload/x.py
  python3 run.py --mode landlock --allow-degraded-isolation --work DIR -- /bin/echo 对照用
  python3 run.py --work DIR --require-resources memory,pids,cpu -- /bin/echo 硬要求 CPU（会被拒）
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
ASSET_FILES = ("landlock_exec.py", "init.py", "seccomp_filter.py")

# 沙盒内只读工具目录。放在 /tmp 之外，避免和"可写的临时区"混在一起。
SANDBOX_BIN = "/opt/aevora"

# 只读白名单：解释器、库。`/etc` 不再整目录绑定，见 ETC_WHITELIST。
READ_ROOTS = ("/usr", "/lib", "/lib64", "/bin", "/sbin", "/proc")

# /etc 只挑必要的几项。整目录绑 198 个条目属于偷懒：
# 那里面躺着 machine-id、ssh host key、cron、sudoers、各种服务的密钥配置。
# 这里只放"让解释器和常用工具跑起来"的最小集。
ETC_WHITELIST = (
    "/etc/ld.so.cache",  # 动态链接器靠它找库，少了什么都跑不起来
    "/etc/ld.so.conf",
    "/etc/ld.so.conf.d",
    "/etc/passwd",
    "/etc/group",
    "/etc/nsswitch.conf",
    "/etc/gai.conf",
    "/etc/resolv.conf",
    "/etc/hosts",
    "/etc/hostname",
    "/etc/localtime",
    "/etc/timezone",
    "/etc/ssl",
    "/etc/ca-certificates",
    "/etc/ca-certificates.conf",
    "/etc/alternatives",  # /usr/bin/awk 之类是指向这里的软链，少了 awk 就断
    "/etc/mime.types",
    "/etc/os-release",
    "/etc/debian_version",
    "/etc/terminfo",
)

DEV_NODES = ("/dev/null", "/dev/zero", "/dev/urandom", "/dev/random")

# 允许"列举"但不必逐个放行的目录：沙盒里这些目录下只有上面白名单绑进来的东西，
# 放行 READ_DIR 不会泄露额外信息，但少了它连 `ls /etc` 都 EACCES，
# 顺带把 git 这类要扫 /etc 的工具一起搞坏。
LISTABLE_DIRS = ("/etc", "/dev", "/opt")

OUTPUT_CAP = 1 << 20  # 单流最多保留 1 MiB，超出继续读但丢弃，避免管道堵塞
KILL_GRACE = 2.0  # 先 SIGTERM（由命名空间 init 转发给载荷），宽限期后 SIGKILL 整族
FULL_ISOLATION_MODES = frozenset({"both"})

EXIT_TIMEOUT = 124  # 与 timeout(1) 对齐
EXIT_LAUNCHER = 125  # 启动器自身出错 / 策略拒绝
EXIT_INIT_REFUSED = 78  # init 层拒绝启动载荷（EX_CONFIG），与载荷自己的退出码区分见 _is_init_refusal
EXIT_DISK_WATCHDOG = 137  # 1 度越过磁盘 watchdog 上限：等价于被 SIGKILL（128+9）
EXIT_CANCELLED = {signal.SIGTERM: 143, signal.SIGINT: 130}  # 被取消：128+信号编号

# ── 磁盘：两条独立机制，都不是"配额"（见文档 C-3 / C-4）──
# 闸门在 fork **之前**判定"这盘还够不够跑一个作业"，不足就不起载荷；
# watchdog 在运行中按间隔**采样**增量，越线才杀。采样是离散的，
# 所以 `sampled_peak_bytes` 只是真实峰值的**下界**，不能当成"最多写了这么多"。
DISK_GATE_MIN_GIB = 10.0
DISK_WATCHDOG_BYTES = 2 << 30  # 单作业增量上限 2 GiB
DISK_SAMPLE_INTERVAL = 2.0  # 默认采样间隔（秒）
DISK_SAMPLE_BUDGET = 0.5  # 单次采样耗时超过它就开始退避
DISK_SAMPLE_BACKOFF = 5.0  # 退避后的间隔
DISK_MAX_INODES = 200_000  # 超过就转粗粒度（不再逐 inode 记峰值）

# 恢复时靠这行定位"这一棵树"。光有 pgid 不够：进程组编号会被复用，
# 而 token 只属于这一次运行。它**不是**凭证，是身份标签。
SBX_PID_PREFIX = "AEVORA_SBX_PID "

# 资源配额的两类：能从外面真限住的（cgroup / 墙钟 / fd），和限不住的（如实上报）。
# 这份清单就是 `resources` 结构的键，执行器按 `--require-resources` 逐项核对。
RESOURCE_NAMES = ("memory", "pids", "cpu", "disk", "wall_clock", "fds", "output")

# 能通过 systemd-run --user --scope 落实的 cgroup 属性。
# cpu 不在此列：本机 cpu 控制器没委派到 user-1000.slice，CPUQuota 会静默无效。
SCOPE_RESOURCES = frozenset({"memory", "pids"})

ATTEST_PREFIX = "AEVORA_INIT_ATTEST "

# 与 init.py 保持一致：摘掉的 capability 编号 → 名字。启动器要用它做**独立复核**，
# 不能只信 init 自报的 "ok": true。
ADMIN_CAP_IDS = {
    2: "CAP_DAC_READ_SEARCH", 9: "CAP_LINUX_IMMUTABLE", 12: "CAP_NET_ADMIN",
    13: "CAP_NET_RAW", 16: "CAP_SYS_MODULE", 17: "CAP_SYS_RAWIO",
    19: "CAP_SYS_PTRACE", 21: "CAP_SYS_ADMIN", 22: "CAP_SYS_BOOT",
    24: "CAP_SYS_RESOURCE", 25: "CAP_SYS_TIME", 33: "CAP_MAC_ADMIN",
    34: "CAP_SYSLOG", 38: "CAP_PERFMON", 39: "CAP_BPF", 40: "CAP_CHECKPOINT_RESTORE",
}
ALL_CAP_IDS = {c: f"cap{c}" for c in range(0, 41)}


_SETUP_SCRIPT = r"""set -eu

SBX="$1"; WORK="$2"; ASSETS="$3"; PAYLOAD="$4"; ROOTFS_MB="$5"; TMP_MB="$6"
shift 6

# 沙盒根是一个 tmpfs：进程就算在里面狂写，也只是吃内存上限，不会撑爆宿主机磁盘。
mount -t tmpfs -o "size=${ROOTFS_MB}m",nosuid,nodev,mode=0755 tmpfs "$SBX"

mkdir -p "$SBX/usr" "$SBX/lib" "$SBX/lib64" "$SBX/bin" "$SBX/sbin"
mkdir -p "$SBX/proc" "$SBX/dev" "$SBX/work" "$SBX/tmp" "$SBX/opt/aevora" "$SBX/etc"

bind_ro() {
  src="$1"; dst="$2"
  if [ -d "$src" ]; then
    mkdir -p "$dst"
    mount --bind "$src" "$dst"
    mount -o remount,ro,bind "$dst"
  elif [ -f "$src" ]; then
    mkdir -p "$(dirname "$dst")"
    : > "$dst"
    mount --bind "$src" "$dst"
    mount -o remount,ro,bind "$dst"
  fi
}

for d in /usr /lib /lib64 /bin /sbin; do
  bind_ro "$d" "$SBX$d"
done

# /etc 逐项挑，不整目录绑
for p in @ETC_WHITELIST@; do
  bind_ro "$p" "$SBX$p"
done

# 唯一可写区：真实工作目录绑进来（产物就落在这）。
mount --bind "$WORK" "$SBX/work"

# /proc 要在 pid 命名空间里重新挂，否则看到的是宿主机的进程表。
mount -t proc proc "$SBX/proc"

# 独立的 /tmp：可写但只是 tmpfs，size 封顶，随命名空间一起消失。
# 不这么做的话，程序写 /tmp 会落在真实磁盘上，等于给了一条绕开工作目录的写路径。
mount -t tmpfs -o "size=${TMP_MB}m",nosuid,nodev,mode=1777 tmpfs "$SBX/tmp"

for d in null zero urandom random; do
  if [ -e "/dev/$d" ]; then
    : > "$SBX/dev/$d"
    mount --bind "/dev/$d" "$SBX/dev/$d" || true
  fi
done

for f in landlock_exec.py init.py seccomp_filter.py; do
  cp "$ASSETS/$f" "$SBX/opt/aevora/$f"
  chmod 0555 "$SBX/opt/aevora/$f"
done

if [ -n "$PAYLOAD" ] && [ -d "$PAYLOAD" ]; then
  mkdir -p "$SBX/opt/aevora/payload"
  mount --bind "$PAYLOAD" "$SBX/opt/aevora/payload"
  mount -o remount,ro,bind "$SBX/opt/aevora/payload"
fi

# env -i：把宿主环境整个丢掉（父进程的 PATH、代理、令牌一律不带进来）。
# env -C /work：显式指定工作目录 —— 不依赖 chroot(1) 顺手 chdir("/") 这个行为。
exec chroot "$SBX" /usr/bin/env -i -C /work \
  PATH=/usr/local/bin:/usr/bin:/bin \
  HOME=/work TMPDIR=/tmp LANG=C.UTF-8 TZ=UTC \
  "$@"
"""


@dataclass
class SandboxResult:
    command: list[str]
    work: str
    mode: str
    exit_code: int | None
    timed_out: bool
    duration_ms: int
    stdout: str = ""
    stderr: str = ""
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    sandbox_root: str | None = None
    error: str | None = None
    kill_signal: str | None = None
    policy: str = "strict"

    # ── 访问边界（隔离）──
    isolation: str = "unknown"  # full / degraded / none / refused / failed
    isolation_features: dict = field(default_factory=dict)
    degraded_reasons: list[str] = field(default_factory=list)

    # ── 资源配额（与 isolation 无关，别混着看）──
    resources: dict = field(default_factory=dict)

    # ── 进程身份（恢复时用；光有 pgid 不够，pgid 会被复用）──
    identity: dict | None = None

    # ── 取消与磁盘 watchdog ──
    cancelled: bool = False
    cancelled_by: str | None = None
    disk: dict | None = None
    disk_exceeded: bool = False

    caps_attestation: dict | None = None
    pidns_cleared: bool | None = None  # None = 该模式没有 pid 命名空间，无从谈起

    def as_dict(self) -> dict:
        return {
            "command": self.command,
            "work": self.work,
            "mode": self.mode,
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
            "duration_ms": self.duration_ms,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "stdout_truncated": self.stdout_truncated,
            "stderr_truncated": self.stderr_truncated,
            "sandbox_root": self.sandbox_root,
            "error": self.error,
            "kill_signal": self.kill_signal,
            "policy": self.policy,
            "isolation": {
                "status": self.isolation,
                "scope": "访问边界（文件/网络/进程可见性/seccomp/capability），不含资源配额",
                "features": self.isolation_features,
                "degraded_reasons": self.degraded_reasons,
            },
            "resources": self.resources or {
                "scope": "资源配额，与 isolation 无关",
                "required": [],
                "satisfied": False,
                "enforced": {},
                "watchdog": {},
                "unenforced": {},
            },
            "identity": self.identity,
            "cancelled": self.cancelled,
            "cancelled_by": self.cancelled_by,
            "disk": self.disk,
            "disk_exceeded": self.disk_exceeded,
            "caps_attestation": self.caps_attestation,
            "pidns_cleared": self.pidns_cleared,
        }



# ── 环境探测 ────────────────────────────────────────────────────────────

_SCOPE_CACHE: tuple[bool, str] | None = None


def scope_available() -> tuple[bool, str]:
    """`systemd-run --user --scope` 到底能不能用。用一次真实调用探，不靠 PATH 猜。"""
    global _SCOPE_CACHE
    if _SCOPE_CACHE is not None:
        return _SCOPE_CACHE

    if not shutil.which("systemd-run"):
        _SCOPE_CACHE = (False, "找不到 systemd-run")
        return _SCOPE_CACHE
    if not os.environ.get("XDG_RUNTIME_DIR"):
        _SCOPE_CACHE = (False, "没有 XDG_RUNTIME_DIR（非用户会话）")
        return _SCOPE_CACHE

    try:
        probe = subprocess.run(
            [
                "systemd-run", "--user", "--scope", "--quiet",
                "-p", "MemoryMax=1G", "--", "/bin/true",
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        _SCOPE_CACHE = (False, f"探测失败：{exc}")
        return _SCOPE_CACHE

    if probe.returncode != 0:
        detail = (probe.stderr or probe.stdout).strip().splitlines()
        _SCOPE_CACHE = (False, f"探测退出码 {probe.returncode}：{detail[-1] if detail else ''}")
    else:
        _SCOPE_CACHE = (True, "")
    return _SCOPE_CACHE


def _parse_size(text: str) -> str:
    """把 256M / 1G / 0 规范化成 systemd 认的写法。"""
    raw = text.strip().upper()
    if raw in ("0", "OFF", "NONE"):
        return ""
    if not re.fullmatch(r"\d+[KMGT]?B?", raw):
        raise argparse.ArgumentTypeError(f"看不懂的内存大小：{text}")
    if raw.isdigit():
        return f"{raw}M"
    return raw


# ── 进程身份 ────────────────────────────────────────────────────────────
#
# 恢复"这次运行还留着什么东西"时，只凭 pgid 会出事：pgid 会被内核复用，
# 裸 killpg 可能打到一个完全无关的进程上。所以身份要由四样东西共同确定：
#   boot_id       重启过就全不算（同一台机器上 pid 会从头再来）
#   pid           候选
#   start_ticks   /proc/<pid>/stat 第 22 字段，进程启动时刻（自 boot 起的 tick）
#                 —— pid 相同而它不同，就是复用，必须停手
#   token         只属于这一次运行，用来在 /proc/*/cmdline 里认人
# 四样里任一不符，就当作"不是我的进程"，宁可留着也不误杀。


def read_boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except OSError:
        return ""


def proc_start_ticks(pid: int) -> int | None:
    """读 /proc/<pid>/stat 第 22 字段。

    comm 字段外面套着括号、里面还可能含空格和括号（进程名可以叫 `a)b c`），
    所以不能按空格切——只能从**最后一个** ')' 之后切开再数。
    切完 rest[0] 是第 3 字段（state），因此第 22 字段是 rest[19]。
    """
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    tail = raw.rsplit(")", 1)
    if len(tail) != 2:
        return None
    fields = tail[1].split()
    if len(fields) < 20:
        return None
    try:
        return int(fields[19])
    except ValueError:
        return None


def new_token() -> str:
    return secrets.token_hex(8)


# ── 磁盘：余量闸门 + 采样 watchdog ──────────────────────────────────────


def _fs_avail(path: Path) -> tuple[int, int]:
    """返回 (可用字节, 总字节)。f_bavail 是"非特权用户实际能用"的量。"""
    try:
        st = os.statvfs(path)
    except OSError:
        return 0, 0
    return st.f_bavail * st.f_frsize, st.f_blocks * st.f_frsize


def _scan_usage(root: Path, baseline: dict | None, peak: dict) -> dict:
    """遍历工作目录，返回本轮统计。跨轮状态由调用方持有（baseline / peak）。

    `baseline is None` 表示**建立基线**：不做增量计算，把本轮每个 inode 的占用
    放进返回的 `snapshot`。存量必须这样单独量一次，否则起跑时已经躺在目录里的
    东西会被记成"这个作业写的"。

    口径（文档 §13.1，逐条都有理由）：

      · 用 `st_blocks * 512` 而不是 `st_size`：稀疏文件的 `st_size` 可以是几十 GB
        而实际只占几 KB，按 size 算会立刻冤枉人；预分配的文件 blocks 也如实反映。
      · 硬链接按 `(dev, ino)` 去重：同一 inode 在一轮里出现两次不能算两份。
      · 不跟随符号链接：跟了就能用一条指向 /dev/zero 的软链骗出天文数字。
      · 增量**只增不减**：每个 inode 记住历史峰值，删掉文件不会让增量回落。
        否则"写满 2 GB 再删干净"在每个采样间隙里都读作 0，watchdog 永远不响
        —— 这正是 `sampled_peak_bytes` 只能当**下界**、不能当配额的原因之一。

    返回 {total, delta, entries, incomplete, snapshot}：
      total  本轮去重后的总占用（字节）；
      delta  相对 baseline 的**只增不减**增量，watchdog 判据用它；
      snapshot  仅在建立基线时非空。
    """
    total = 0
    delta = 0
    entries = 0
    incomplete = False
    counted: set = set()  # 本轮已计入 total 的 inode，防硬链接重复计数
    snap: dict = {}

    def walk(path: Path) -> None:
        nonlocal total, delta, entries, incomplete
        try:
            it = os.scandir(path)
        except OSError:
            incomplete = True
            return
        with it:
            for entry in it:
                entries += 1
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    incomplete = True
                    continue

                key = (st.st_dev, st.st_ino)
                used = st.st_blocks * 512
                if key not in counted:
                    counted.add(key)
                    total += used
                    if baseline is None:
                        snap[key] = used
                    else:
                        # baseline 里没有 = 这次运行新出现的，基线按 0 算
                        base = baseline.get(key, 0)
                        high = max(peak.get(key, 0), used)
                        peak[key] = high
                        if high > base:
                            delta += high - base

                # 目录继续下潜；符号链接不跟（follow_symlinks=False 时它不算目录）
                if stat.S_ISDIR(st.st_mode):
                    walk(Path(entry.path))

    walk(root)
    return {"total": total, "delta": delta, "entries": entries,
            "incomplete": incomplete, "snapshot": snap}


# ── 输出收集（有上限，防止子进程把内存灌满） ────────────────────────────



def _read_capped(stream, cap: int, sink: list[str], state: dict) -> None:
    kept = 0
    try:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            if kept < cap:
                room = cap - kept
                sink.append(chunk[:room])
                kept += min(room, len(chunk))
            if kept >= cap:
                state["truncated"] = True
    except Exception:  # noqa: BLE001
        pass
    finally:
        try:
            stream.close()
        except Exception:  # noqa: BLE001
            pass


def _kill_group(proc: subprocess.Popen, grace: float = KILL_GRACE, *,
                term_first: bool = True) -> str:
    """收尸：SIGTERM → 宽限 → SIGKILL 整组。

    这一层只负责"让 init 快点死"。真正的兜底是 pid 命名空间：
    init 一终止，内核把命名空间里所有进程 SIGKILL，`setsid` 出去的也跑不掉。
    进程组只是加速手段，不是保证——报告里那句"杀整个进程组"曾经被一个
    `setsid sleep 999` 就绕过了。

    `term_first=False` 用于**磁盘越线**：那种场合下每多给一毫秒它就可能多写
    几百 MB，宽限期在这里是帮倒忙。取消和超时仍然先礼后兵。
    """
    try:
        pgid = os.getpgid(proc.pid)
    except ProcessLookupError:
        return "already-exited"

    honored_term = False
    if term_first:
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            return "already-exited"

        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                honored_term = True
                break
            time.sleep(0.05)

    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        return "SIGTERM" if honored_term else "already-exited"

    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    return "SIGKILL"


# ── 主流程 ──────────────────────────────────────────────────────────────


def _resources_block(required, applied: dict, unmet: dict, satisfied: bool,
                     watchdog: dict | None = None) -> dict:
    # 这一块只谈配额。别把 isolation 的东西塞进来，也别指望它有 isolation 的语义。
    #
    # 三个区刻意分开，因为它们是三种不同的保证强度：
    #   enforced  内核真的挡住了（cgroup / 墙钟 / fd 数）
    #   watchdog  靠采样事后杀，只能"发现得晚"，不是配额，也可能完全没看见
    #   unenforced 根本没做
    # 把 watchdog 混进 enforced 就是撒谎；混进 unenforced 又等于说"啥也没做"。
    return {
        "scope": "资源配额，与 isolation 无关；isolation=full 不代表这些项有限制",
        "required": list(required),
        "satisfied": satisfied,
        "satisfied_definition": "required 里每一项都在 enforced 中出现；watchdog 与 unenforced 都不算满足",
        "enforced": dict(applied),
        "watchdog": dict(watchdog or {}),
        "unenforced": dict(unmet),
    }


def _split_attestation(text: str) -> tuple[str, dict | None]:
    """把 init 的回执行从载荷 stderr 里摘出来，返回 (干净 stderr, 回执)。

    回执是 init 在 fork **之前**写的，所以取第一条即为 init 自己的；
    载荷事后伪造同样的行只会排在后面，不影响取到的结果。
    """
    attest = None
    kept: list[str] = []
    for line in text.splitlines(keepends=True):
        if attest is None and line.startswith(ATTEST_PREFIX):
            try:
                attest = json.loads(line[len(ATTEST_PREFIX):])
                continue
            except (ValueError, TypeError):
                pass
        kept.append(line)
    return "".join(kept), attest


def _verify_caps(caps_mode: str, attest: dict | None, uses_init: bool) -> tuple[bool | None, str]:
    """独立复核 init 的降权结果。True=已核；False=没做到；None=本就没打算摘。

    关键点：这里**不采信** init 自报的 "ok": true，而是拿它回读的 CapBnd 掩码
    自己再算一遍。两边都说摘掉了，才算摘掉了。
    """
    if not uses_init:
        return None, "无 init 层（该模式不套 userns），未做 capability 降权"
    if caps_mode == "none":
        return None, "未摘除（--caps none）"
    if attest is None:
        return False, "未收到 init 回执，降权结果无法确认"
    if not attest.get("ok"):
        return False, "init 自检失败：" + str(attest.get("error") or "未说明")
    if attest.get("caps_requested") != caps_mode:
        return False, f"init 收到的 caps 模式是 {attest.get('caps_requested')}，与请求 {caps_mode} 不符"

    raw = attest.get("capbnd")
    if not isinstance(raw, str) or not raw.startswith("0x"):
        return False, "init 回执里没有可用的 CapBnd 掩码"
    try:
        mask = int(raw, 16)
    except ValueError:
        return False, f"CapBnd 掩码无法解析：{raw!r}"

    required = dict(ADMIN_CAP_IDS) if caps_mode == "admin" else dict(ALL_CAP_IDS)
    still = [name for cap, name in sorted(required.items()) if mask & (1 << cap)]
    if still:
        return False, "CapBnd 复核仍有：" + ", ".join(still)
    return True, f"CapBnd={raw}，{len(required)} 项均已消失（按掩码独立复核，未采信自报）"


def run_sandbox(
    command: list[str],
    work: Path,
    *,
    mode: str = "both",
    timeout: float = 30.0,
    memory: str = "256M",
    pids: int = 256,
    payload: Path | None = None,
    rootfs_mb: int = 128,
    tmp_mb: int = 32,
    keep: bool = False,
    policy: str = "strict",
    allow_degraded_isolation: bool = False,
    allow_unmet_resources: bool = False,
    allow_no_caps: bool = False,
    seccomp: bool = True,
    caps: str = "admin",
    require_resources: tuple[str, ...] = ("memory", "pids"),
    token: str = "",
    disk_gate_gib: float = DISK_GATE_MIN_GIB,
    disk_limit_bytes: int = DISK_WATCHDOG_BYTES,
    disk_sample_interval: float = DISK_SAMPLE_INTERVAL,
) -> SandboxResult:
    """在沙盒里跑一条命令，返回结果。策略不满足时拒绝启动（不抛异常）。

    返回里 `isolation` 与 `resources` 是**两件独立的事**：
      · isolation 谈"能不能越界"（文件、网络、进程可见性、seccomp、capability）
      · resources 谈"能用多少"（cpu、内存、进程数、磁盘、墙钟）
    """
    started = time.monotonic()
    work = Path(work).resolve()
    features: dict = {}
    reasons: list[str] = []
    applied: dict = {}
    unmet: dict = {}
    watchdog: dict = {}
    disk_state: dict = {}
    tok = token or new_token()

    def _early(err: str, *, status: str = "refused", **kwargs) -> SandboxResult:
        return SandboxResult(
            command, str(work), mode, None, False,
            int((time.monotonic() - started) * 1000),
            error=err, policy=policy, isolation=status,
            isolation_features=features, degraded_reasons=reasons,
            resources=kwargs.pop("resources", _resources_block(require_resources, applied, unmet, False, watchdog)),
            disk=kwargs.pop("disk", disk_state or None),
            **kwargs,
        )

    if not work.is_dir():
        return _early(f"工作目录不存在：{work}")
    if timeout <= 0:
        return _early("--timeout 必须大于 0")
    if timeout > 86400:
        return _early("--timeout 上限 86400 秒")

    required = tuple(r for r in require_resources if r)
    unknown = [r for r in required if r not in RESOURCE_NAMES]
    if unknown:
        return _early(f"未知的资源要求：{', '.join(unknown)}（可选 {', '.join(RESOURCE_NAMES)}）")
    if pids < 0:
        return _early("--pids 不能为负（0 表示不设）")
    # token 会被拼进 init.py 的 argv，含空格或特殊字符会让参数错位
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", tok):
        return _early(f"token 只允许字母数字与 _.- 且不超过 64 字符：{tok!r}")

    # ── 1) 资源配额：先算清楚哪项能落实，哪项在这台机器上根本落实不了 ──
    mem = _parse_size(memory) if memory else ""
    ok_scope, why_scope = scope_available()

    if mem and ok_scope:
        applied["memory"] = f"{mem}（cgroup MemoryMax + MemorySwapMax=0）"
    elif mem:
        unmet["memory"] = f"systemd-run --user --scope 不可用：{why_scope}"
    else:
        unmet["memory"] = "未设置（--memory 0）"

    if pids and ok_scope:
        applied["pids"] = f"TasksMax={pids}（cgroup pids 控制器，实测可挡住 fork 炸弹）"
    elif pids:
        unmet["pids"] = f"systemd-run --user --scope 不可用：{why_scope}"
    else:
        unmet["pids"] = "未设置（--pids 0）"

    # 这两项是硬伤，不是配置问题：如实写进 unenforced，绝不放在 enforced 里充数
    unmet["cpu"] = "本机 cpu 控制器未委派到 user-1000.slice，CPUQuota 静默无效；启动器不设、也不声称"
    applied["wall_clock"] = f"{timeout:g}s（SIGTERM → 宽限 {KILL_GRACE:g}s → SIGKILL 整族）"
    applied["fds"] = "close_fds=True，只留 0/1/2，不传 pass_fds"
    applied["output"] = f"每流最多保留 {OUTPUT_CAP // 1024} KiB，超出继续读但丢弃"

    # ── 磁盘（C-3 / C-4）：闸门 + watchdog，**都不写进 enforced** ──
    # 闸门只是"起跑前看一眼盘还够不够"，watchdog 只是"跑着跑着采样发现越线"。
    # 两者都不是内核挡住的，所以既不能写 enforced，也不该写 unenforced（那不实）。
    gate_bytes = int(max(disk_gate_gib, 0) * (1 << 30))
    avail_work, total_work = _fs_avail(work)
    avail_root, total_root = _fs_avail(Path("/"))
    # work 与 / 可能是同一个文件系统；取更紧的那个，避免"一边够一边不够"
    avail_min = min(avail_work, avail_root)
    disk_state = {
        "gate": {
            "min_free_gib": round(max(disk_gate_gib, 0), 2),
            "work_avail_gib": round(avail_work / (1 << 30), 2),
            "work_fs_total_gib": round(total_work / (1 << 30), 2),
            "root_avail_gib": round(avail_root / (1 << 30), 2),
            "root_fs_total_gib": round(total_root / (1 << 30), 2),
            "passed": avail_min >= gate_bytes,
        },
        "watchdog": {
            "limit_bytes": disk_limit_bytes,
            "limit_gib": round(disk_limit_bytes / (1 << 30), 3),
            "sample_interval_ms": int(disk_sample_interval * 1000),
            "mechanism": "按 st_blocks*512 采样授权根增量（非配额；越线才杀）",
        },
    }
    watchdog["disk"] = (
        f"余量闸门 ≥{disk_gate_gib:g} GiB + 采样 watchdog {disk_limit_bytes / (1 << 30):.3g} GiB"
        f" @{disk_sample_interval:g}s（watchdog 不是配额；sampled_peak_bytes 是真实峰值的下界）"
    )

    if not disk_state["gate"]["passed"]:
        # 宿主保护优先于任务策略：盘快满了不该由"这个作业能不能跑"来决定。
        # 所以 strict / permissive 一律拒绝，且载荷零执行。
        # 注意 resources.satisfied 仍按 required ⊆ enforced 单独算：
        # 内存和 pids 可能是满足的，被拒的是磁盘闸门，别把两件事混成一句话。
        return _early(
            f"磁盘余量不足：需要 ≥{disk_gate_gib:g} GiB，"
            f"work 可用 {disk_state['gate']['work_avail_gib']:g} GiB、"
            f"/ 可用 {disk_state['gate']['root_avail_gib']:g} GiB；载荷未执行",
            resources=_resources_block(
                required, applied, unmet,
                not [r for r in required if r not in applied], watchdog),
        )

    # "满足要求"的判据是 required ⊆ enforced。不是"没落在 unenforced 里"——
    # disk 现在落在 watchdog（不是 enforced，也不是 unenforced），照旧口径会被误判成满足。
    unmet_required = [r for r in required if r not in applied]
    resources_satisfied = not unmet_required

    # ── 2) 访问边界：算出降级点 ──
    uses_init = mode in ("both", "landlock")
    if mode not in FULL_ISOLATION_MODES:
        reasons.append(f"mode={mode} 不是完整隔离（缺命名空间或 Landlock）")
    if not seccomp:
        reasons.append("seccomp 被显式关闭（--no-seccomp）")
    elif not uses_init:
        reasons.append(f"mode={mode} 没有 init 层，seccomp 实际未安装")

    # capability 只在 both 模式下可能真摘：mountns 没有 init，landlock 是宿主 uid 1000
    # 没有 CAP_SETPCAP，两者都摘不动。摘不动就写"没摘"，不许写成摘了。
    caps_effective = caps if mode == "both" else "none"
    if caps != "none" and caps_effective != caps:
        reasons.append(f"无法摘除 capability（mode={mode} 缺少 userns 内的 init 层），实际未降权")

    # ── 3) strict：缺一项就拒绝启动 ──
    blocked_by: list[str] = []
    if policy == "strict":
        if mode not in FULL_ISOLATION_MODES and not allow_degraded_isolation:
            blocked_by.append(reasons[0] if reasons else f"mode={mode} 不是完整隔离")
        if not seccomp:
            blocked_by.append("seccomp 被关闭（要跑请用 --policy permissive）")
        if caps == "none" and not allow_no_caps:
            blocked_by.append("capability 未摘除（--caps none）；strict 下要跑请加 --allow-no-caps")
        if unmet_required and not allow_unmet_resources:
            blocked_by.append(
                "资源要求未满足：" + "；".join(
                    f"{r}（{unmet.get(r) or watchdog.get(r) or '未落实'}）" for r in unmet_required
                )
            )

    if blocked_by:
        return _early("策略拒绝启动：" + "；".join(dict.fromkeys(blocked_by)))

    degraded = bool(reasons)
    isolation = "none" if mode == "none" else ("degraded" if degraded else "full")

    base = Path(tempfile.mkdtemp(prefix="aevora-sbx-"))
    sbx = base / "root"
    sbx.mkdir()

    try:
        # 1) 载荷链：Landlock 包装（包住真正的命令）
        py_host = sys.executable
        if mode in ("landlock", "both"):
            if mode == "both":
                py, shim = "/usr/bin/python3", f"{SANDBOX_BIN}/landlock_exec.py"
                write_dirs = ["/work", "/tmp", *DEV_NODES]
                read_dirs = [SANDBOX_BIN, *READ_ROOTS, *ETC_WHITELIST, *LISTABLE_DIRS]
            else:
                # 只用 Landlock 的降级模式：/tmp 是**宿主** /tmp，不能开写。
                # 开了就等于给了一条绕开工作目录的写路径，隔离名存实亡。
                py, shim = py_host, str(HERE / "landlock_exec.py")
                write_dirs = [str(work), *DEV_NODES]
                read_dirs = [*READ_ROOTS, *ETC_WHITELIST, *LISTABLE_DIRS]
                if payload is not None:
                    read_dirs.append(str(payload))

            payload_chain = [py, shim]
            for d in write_dirs:
                payload_chain += ["--write", d]
            for d in read_dirs:
                payload_chain += ["--read", d]
            payload_chain += ["--", *command]
            features["landlock"] = "启用" if mode == "both" else "启用（无命名空间）"
        else:
            payload_chain = list(command)
            features["landlock"] = "未启用"

        # 2) 外面再套一层 PID 1 监督进程（degraded 模式也套，只是少了 zap 保证）
        if uses_init:
            init_py = f"{SANDBOX_BIN}/init.py" if mode == "both" else str(HERE / "init.py")
            inner = [py_host if mode == "landlock" else "/usr/bin/python3", init_py]
            inner.append("--seccomp" if seccomp else "--no-seccomp")
            # token 进的是 init.py 的 argv，所以它会出现在 /proc/<pid>/cmdline 上。
            # 这是故意的：恢复时要能在"run.py 已死、这棵树还活着"的情况下认出来。
            # 它不参与任何鉴权，只是一次运行的标签。
            inner += ["--caps", caps_effective, "--token", tok, "--", *payload_chain]
            features["init"] = "PID 1 监督：载荷退出即退出，内核 zap 整个命名空间"
        else:
            inner = payload_chain
            features["init"] = "未套（该模式无 pid 命名空间）"

        # 3) 最外层：命名空间 + chroot
        if mode in ("mountns", "both"):
            setup = base / "setup.sh"
            setup.write_text(
                _SETUP_SCRIPT.replace("@ETC_WHITELIST@", " ".join(ETC_WHITELIST)),
                encoding="utf-8",
            )
            setup.chmod(0o700)
            cmdline = [
                "unshare", "--user", "--map-root-user", "--mount", "--pid", "--fork", "--net",
                "bash", str(setup),
                str(sbx), str(work), str(HERE), str(payload or ""),
                str(rootfs_mb), str(tmp_mb),
                *inner,
            ]
            child_env = dict(os.environ)  # systemd-run / unshare 自己要用（沙盒内会被 env -i 清掉）
            cwd = str(base)
            features["filesystem"] = f"userns+mountns+chroot；{work} → /work（唯一可写区）"
            features["etc"] = f"逐项只读绑定 {len(ETC_WHITELIST)} 项（非整目录）"
            features["network"] = "独立 network namespace（无出网）"
            features["tmp"] = f"tmpfs {tmp_mb}MiB，随命名空间消失"
            features["reaping"] = "PID 1 监督进程：载荷退出即退出 → 内核 zap 整个命名空间"
        else:
            # 没有 chroot 时，环境清空得靠 /usr/bin/env -i 做**内层**包装。
            # 不能靠 Popen(env=...) 清：外层还得留着 XDG_RUNTIME_DIR / DBUS 给
            # systemd-run 用，一把清掉就连"限内存"这条路都起不来了。
            cmdline = [
                "/usr/bin/env", "-i",
                "PATH=/usr/local/bin:/usr/bin:/bin",
                f"HOME={work}",
                f"TMPDIR={work if mode == 'landlock' else '/tmp'}",
                "LANG=C.UTF-8", "TZ=UTC",
                *inner,
            ]
            child_env = dict(os.environ)
            cwd = str(work)
            features["filesystem"] = "无命名空间（Landlock 单独生效）"
            features["etc"] = "不做限制（无 chroot）"
            features["network"] = "未隔离"
            features["tmp"] = "宿主 /tmp"
            features["reaping"] = "仅进程组 SIGKILL（无 pid 命名空间兜底，可能残留）"

        # cgroup 属性：memory 与 pids 都从这一层走。cpu 不在这里——本机限不住。
        scope_props = ["-p", f"MemoryMax={mem}", "-p", "MemorySwapMax=0"] if "memory" in applied else []
        if "pids" in applied:
            scope_props += ["-p", f"TasksMax={pids}"]
        if scope_props:
            cmdline = ["systemd-run", "--user", "--scope", "--quiet", *scope_props, "--", *cmdline]

        features["seccomp"] = (
            "请求安装 deny-list 37 个管理类 syscall" if seccomp else "未启用（显式关闭）"
        )
        features["caps"] = f"请求 {caps}（实际提交 {caps_effective}）"
        features["env"] = "env -i 清空（沙盒内只保留 PATH/HOME/TMPDIR/LANG/TZ）"

        # 4) 定盘：信号处理器必须在 Popen **之前**装好。
        #    否则从 Popen 返回到 signal.signal 之间是一个空窗，这期间到的 SIGTERM
        #    按默认动作直接杀掉 run.py，子进程当场变孤儿——正是 P0-1 要修的那件事。
        #    处理器只登记，不在信号里干活（信号处理器里 sleep / wait 都不安全）。
        cancel: dict = {"signum": None}
        prev_handlers: dict = {}

        def _on_signal(signum, _frame):
            if cancel["signum"] is None:
                cancel["signum"] = signum

        for sig in (signal.SIGTERM, signal.SIGINT):
            prev_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, _on_signal)

        # 起进程：新会话 = 新进程组
        try:
            proc = subprocess.Popen(
                cmdline,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=cwd,
                env=child_env,
                start_new_session=True,
                close_fds=True,
                text=True,
                errors="replace",
                bufsize=1,
            )
        except OSError as exc:
            for sig, handler in prev_handlers.items():
                signal.signal(sig, handler)
            return SandboxResult(command, str(work), mode, None, False,
                                 int((time.monotonic() - started) * 1000),
                                 error=f"启动失败：{exc}",
                                 policy=policy, isolation="refused",
                                 isolation_features=features, degraded_reasons=reasons,
                                 identity={"pid": None, "pgid": None, "boot_id": read_boot_id(),
                                           "start_ticks": None, "token": tok},
                                 resources=_resources_block(required, applied, unmet,
                                                            resources_satisfied, watchdog))

        # ── 身份上报（P0-2）──
        # 光报 pgid 是不够的：pgid 会被复用，恢复时裸 killpg 可能打到无关进程。
        # 这里一并给出 boot_id 与 start_ticks，再加上只属于本次运行的 token；
        # token 同时被写进 init.py 的 argv，所以即使 run.py 自己已经死了，
        # 也能在 /proc/*/cmdline 里把这棵树认出来。
        try:
            leader_pgid = os.getpgid(proc.pid)
        except ProcessLookupError:
            leader_pgid = None
        identity = {
            "pid": proc.pid,
            "pgid": leader_pgid,
            "boot_id": read_boot_id(),
            "start_ticks": proc_start_ticks(proc.pid),
            "token": tok,
        }
        try:
            # 写到 run.py **自己的** stderr（子进程的 stdout/stderr 是 PIPE，不会混）
            sys.stderr.write(SBX_PID_PREFIX + json.dumps(identity, ensure_ascii=False) + "\n")
            sys.stderr.flush()
        except OSError:
            pass

        out_sink: list[str] = []
        err_sink: list[str] = []
        out_state: dict = {"truncated": False}
        err_state: dict = {"truncated": False}
        threads = [
            threading.Thread(target=_read_capped, args=(proc.stdout, OUTPUT_CAP, out_sink, out_state), daemon=True),
            threading.Thread(target=_read_capped, args=(proc.stderr, OUTPUT_CAP, err_sink, err_state), daemon=True),
        ]
        for t in threads:
            t.start()

        timed_out = False
        kill_signal = None
        cancelled = False
        disk_exceeded = False
        disk_ctl = {
            "exceeded": False,
            "stop": threading.Event(),
            "peak": 0,
            "samples": 0,
            "first_ms": None,
            "last_ms": None,
            "entries": 0,
            "final": 0,
            "over_limit_at_exit": False,
            "degraded": [],
        }
        # 基线快照在 Popen **之后**立刻做，但它是"起跑时已存在的东西"，
        # 所以这一轮只记录、不算增量——存量不能被记成这次作业写的。
        snap = _scan_usage(work, None, {})
        baseline: dict = snap["snapshot"]
        peak: dict = {}

        def _disk_watchdog() -> None:
            interval = max(disk_sample_interval, 0.2)
            while not disk_ctl["stop"].is_set():
                t0 = time.monotonic()
                try:
                    got = _scan_usage(work, baseline, peak)
                except Exception as exc:  # noqa: BLE001
                    disk_ctl["degraded"].append(f"采样异常，watchdog 已停：{exc}")
                    return
                spent = time.monotonic() - t0
                disk_ctl["samples"] += 1
                now_ms = int((time.monotonic() - started) * 1000)
                if disk_ctl["first_ms"] is None:
                    disk_ctl["first_ms"] = now_ms
                disk_ctl["last_ms"] = now_ms
                disk_ctl["final"] = got["total"]
                disk_ctl["entries"] = got["entries"]
                disk_ctl["peak"] = max(disk_ctl["peak"], got["delta"])
                if got["incomplete"] and "部分条目无法 stat，增量可能偏小" not in disk_ctl["degraded"]:
                    disk_ctl["degraded"].append("部分条目无法 stat，增量可能偏小")
                if got["delta"] > disk_limit_bytes:
                    disk_ctl["exceeded"] = True
                    return
                if spent > DISK_SAMPLE_BUDGET:
                    # 目录太大，2s 一次自己就成了负载。放慢，并如实标 degraded。
                    if f"单次采样 {spent * 1000:.0f} ms 超出预算，间隔放宽到 {DISK_SAMPLE_BACKOFF:g}s" not in disk_ctl["degraded"]:
                        disk_ctl["degraded"].append(
                            f"单次采样 {spent * 1000:.0f} ms 超出预算，间隔放宽到 {DISK_SAMPLE_BACKOFF:g}s")
                    interval = DISK_SAMPLE_BACKOFF
                disk_ctl["stop"].wait(max(interval - (time.monotonic() - t0), 0.05))

        wd = threading.Thread(target=_disk_watchdog, daemon=True)
        wd.start()

        try:
            deadline = started + timeout
            while True:
                if cancel["signum"] is not None:
                    cancelled = True
                    kill_signal = _kill_group(proc)
                    break
                if disk_ctl["exceeded"]:
                    disk_exceeded = True
                    # 不给宽限：它正在写盘，等它"体面退出"就是在等它多写几百 MB
                    kill_signal = _kill_group(proc, term_first=False)
                    break
                remain = deadline - time.monotonic()
                if remain <= 0:
                    timed_out = True
                    kill_signal = _kill_group(proc)
                    break
                try:
                    # 小步等：信号处理器改的是标志位，不会打断这里，
                    # 所以必须自己定期回来看一眼，否则取消要等到作业自己结束才生效。
                    proc.wait(timeout=min(0.2, remain))
                    break
                except subprocess.TimeoutExpired:
                    continue
        finally:
            disk_ctl["stop"].set()
            wd.join(timeout=5)
            # 收尾再采一次：不定时采样的话，几百毫秒就结束的作业 final_bytes 会停在
            # "最后一次定时采样"，直接读成起跑前的样子。这里只补账面，**不**改判——
            # 进程已经结束，此时发现越线只能上报（over_limit_at_exit），不能再杀。
            try:
                tail = _scan_usage(work, baseline, peak)
                disk_ctl["final"] = tail["total"]
                disk_ctl["peak"] = max(disk_ctl["peak"], tail["delta"])
                disk_ctl["samples"] += 1
                disk_ctl["last_ms"] = int((time.monotonic() - started) * 1000)
                disk_ctl["over_limit_at_exit"] = tail["delta"] > disk_limit_bytes
            except Exception as exc:  # noqa: BLE001
                disk_ctl["degraded"].append(f"收尾采样失败：{exc}")
            for sig, handler in prev_handlers.items():
                try:
                    signal.signal(sig, handler)
                except (OSError, ValueError):
                    pass

        for t in threads:
            t.join(timeout=5)

        # 收尸是否彻底：leader（unshare）退出了就说明命名空间已经销毁——
        # 内核 zap 之后不存在"还在跑但看不见"的进程。leader 若还活着，如实报告。
        has_pidns = mode in ("mountns", "both")
        pidns_cleared = None
        if has_pidns:
            pidns_cleared = proc.poll() is not None
            if not pidns_cleared:
                reasons.append("unshare 进程在 SIGKILL 后仍未退出，命名空间可能未销毁")

        # ── 5) 按回执核账，不按请求填结果 ──
        stderr_text, attest = _split_attestation("".join(err_sink))

        caps_ok, caps_note = _verify_caps(caps_effective if uses_init else "none", attest, uses_init)
        features["caps"] = {
            "requested": caps,
            "effective": caps_effective,
            "verified": caps_ok,
            "dropped": (attest or {}).get("caps_dropped"),
            "detail": caps_note,
        }

        seccomp_ok: bool | None = None
        if seccomp and uses_init:
            got = (attest or {}).get("seccomp")
            seccomp_ok = got == "filter"
            features["seccomp"] = f"deny-list；内核回读 Seccomp={got or 'unknown'}"
            if not seccomp_ok:
                reasons.append(f"seccomp 未达 filter 模式（回执 {got or '无'}），过滤实际未生效")
        elif seccomp and not uses_init:
            features["seccomp"] = "未安装（该模式无 init 层）"

        init_refused = (
            proc.returncode == EXIT_INIT_REFUSED
            and attest is not None
            and not attest.get("ok")
        )
        if init_refused:
            isolation = "failed"
            reasons.append("init 层拒绝启动载荷：" + str(attest.get("error") or "未说明"))

        # 只要有一项访问边界没落实，就不许写 full。这是本轮唯一重要的不变量。
        if isolation == "full":
            if caps_ok is not True:
                isolation = "degraded"
                reasons.append("capability 降权未经证实：" + caps_note)
            if seccomp and seccomp_ok is not True:
                isolation = "degraded"
                reasons.append("seccomp 未经证实生效")

        duration = int((time.monotonic() - started) * 1000)

        # watchdog 的账面：字段名一律带 sampled，因为它真的只是"采样到的"。
        # 写成 peak_bytes 会让人以为"最多就写了这么多"，而采样间隙里
        # "写满再删干净"完全看不到——这个下界性质必须留在字段名和 note 里。
        disk_detail = {
            "gate": disk_state["gate"],
            "watchdog": {
                **disk_state["watchdog"],
                "sampled_peak_bytes": disk_ctl["peak"],
                "final_bytes": disk_ctl["final"],
                "samples": disk_ctl["samples"],
                "first_sample_ms": disk_ctl["first_ms"],
                "last_sample_ms": disk_ctl["last_ms"],
                "entries_seen": disk_ctl["entries"],
                "exceeded": disk_ctl["exceeded"],
                "over_limit_at_exit": disk_ctl["over_limit_at_exit"],
                "degraded": list(disk_ctl["degraded"]),
                "note": ("sampled_peak_bytes 是采样期间观测到的峰值，是真实峰值的**下界**；"
                         "两次采样之间写满再删干净会读作 0，无硬配额时无解"),
            },
        }

        res = SandboxResult(
            command=command,
            work=str(work),
            mode=mode,
            exit_code=proc.returncode,
            timed_out=timed_out,
            duration_ms=duration,
            stdout="".join(out_sink),
            stderr=stderr_text,
            stdout_truncated=out_state["truncated"],
            stderr_truncated=err_state["truncated"],
            sandbox_root=str(base) if keep else None,
            kill_signal=kill_signal,
            policy=policy,
            isolation=isolation,
            isolation_features=features,
            degraded_reasons=list(dict.fromkeys(reasons)),
            resources=_resources_block(required, applied, unmet,
                                       resources_satisfied, watchdog),
            identity=identity,
            cancelled=cancelled,
            cancelled_by=(signal.Signals(cancel["signum"]).name if cancelled and cancel["signum"] else None),
            disk=disk_detail,
            disk_exceeded=disk_exceeded,
            caps_attestation=attest,
            pidns_cleared=pidns_cleared,
            error=("沙盒初始化失败（载荷未执行）：" + str(attest.get("error") or "未说明")) if init_refused else None,
        )
        return res
    finally:
        if not keep:
            shutil.rmtree(base, ignore_errors=True)


def _print_human(res: SandboxResult) -> None:
    print(f"模式       {res.mode}")
    print(f"工作目录   {res.work}")
    print(f"命令       {' '.join(res.command)}")
    print(f"策略       {res.policy}")

    # 两个块刻意分开打：读到 "隔离 full" 就以为"资源也限住了"，是最容易犯的错。
    print(f"隔离       {res.isolation}   ← 访问边界（能否越界），不含资源配额")
    for k, v in res.isolation_features.items():
        print(f"           · {k}: {v}")
    if res.degraded_reasons:
        print("降级原因   " + "；".join(res.degraded_reasons))

    r = res.resources or {}
    print(f"资源       {'满足要求' if r.get('satisfied') else '不满足要求'}"
          f"   ← 配额（能用多少），要求 {', '.join(r.get('required', [])) or '无'}")
    for k, v in (r.get("enforced") or {}).items():
        print(f"           ✓ {k}: {v}")
    for k, v in (r.get("watchdog") or {}).items():
        print(f"           ~ {k}: {v}   ← watchdog（事后杀，不是配额）")
    for k, v in (r.get("unenforced") or {}).items():
        print(f"           ✗ {k}: {v}")

    if res.identity and res.identity.get("pid"):
        ident = res.identity
        print(f"进程身份   pid={ident['pid']} pgid={ident['pgid']} "
              f"start_ticks={ident['start_ticks']} token={ident['token']}")

    if res.disk:
        gate = res.disk.get("gate") or {}
        watch = res.disk.get("watchdog") or {}
        if gate:
            print(f"磁盘闸门   {'通过' if gate.get('passed') else '不通过'}"
                  f"   ← 起跑前要求 ≥{gate.get('min_free_gib')} GiB，"
                  f"work 可用 {gate.get('work_avail_gib')} GiB、/ 可用 {gate.get('root_avail_gib')} GiB")
        if watch.get("samples"):
            print(f"磁盘采样   sampled_peak={watch['sampled_peak_bytes']} B"
                  f"（{watch['samples']} 次 @{watch['sample_interval_ms']} ms，"
                  f"final={watch['final_bytes']} B）   ← 采样峰值是真实峰值的下界")
        for note in watch.get("degraded") or []:
            print(f"           ! {note}")

    if res.error:
        print(f"结果       拒绝/失败：{res.error}")
        return
    if res.cancelled:
        print(f"结果       已取消（{res.cancelled_by}，{res.kill_signal} 收尸，{res.duration_ms} ms）")
    elif res.disk_exceeded:
        print(f"结果       磁盘 watchdog 越线被杀（{res.kill_signal}，"
              f"sampled_peak={res.disk['watchdog']['sampled_peak_bytes']} B，{res.duration_ms} ms）")
    elif res.timed_out:
        print(f"结果       超时（{res.duration_ms} ms，{res.kill_signal} 收尸）")
    else:
        print(f"结果       退出码 {res.exit_code}（{res.duration_ms} ms）")
    if res.pidns_cleared is not None:
        print(f"命名空间   {'已销毁（无残留可能）' if res.pidns_cleared else '未销毁（需人工核对）'}")
    if res.stdout:
        mark = "（已截断）" if res.stdout_truncated else ""
        print(f"──── stdout{mark} ────")
        sys.stdout.write(res.stdout if res.stdout.endswith("\n") else res.stdout + "\n")
    if res.stderr:
        mark = "（已截断）" if res.stderr_truncated else ""
        print(f"──── stderr{mark} ────")
        sys.stdout.write(res.stderr if res.stderr.endswith("\n") else res.stderr + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Aevora 沙盒启动器（独立工具，未接入执行器）",
        epilog="示例：python3 run.py --work /tmp/w --timeout 10 -- /bin/echo hi",
    )
    parser.add_argument("--work", required=True, help="工作目录（绑定到沙盒内 /work，唯一可写区）")
    parser.add_argument("--mode", choices=["both", "mountns", "landlock", "none"], default="both")
    parser.add_argument("--policy", choices=["strict", "permissive"], default="strict",
                        help="strict（默认）隔离或资源要求落实不了就拒绝启动")
    parser.add_argument("--allow-degraded-isolation", action="store_true",
                        help="strict 下允许非 both 模式（调试/对照用，别给普通任务开）")
    parser.add_argument("--allow-unmet-resources", action="store_true",
                        help="strict 下允许资源要求不满足（比如这台机器限不住 CPU）")
    parser.add_argument("--allow-no-caps", action="store_true",
                        help="strict 下允许不摘 capability（仅调试）")
    parser.add_argument("--no-seccomp", action="store_true", help="关闭 seccomp（仅调试）")
    parser.add_argument("--caps", choices=["all", "admin", "none"], default="admin",
                        help="从 capability bounding set 摘除的范围，默认 admin")
    parser.add_argument("--require-resources", default="memory,pids",
                        help=f"要求必须落实的资源，逗号分隔，可选 {','.join(RESOURCE_NAMES)}；空串表示不要求")
    parser.add_argument("--timeout", type=float, default=30.0, help="墙钟超时秒数，默认 30")
    parser.add_argument("--memory", default="256M", help="内存上限，如 256M/1G；0 表示不设")
    parser.add_argument("--pids", type=int, default=256, help="TasksMax（进程/线程数上限），0 表示不设")
    parser.add_argument("--payload", default=None, help="只读挂到沙盒内 /opt/aevora/payload 的目录")
    parser.add_argument("--rootfs-mb", type=int, default=128, help="沙盒根 tmpfs 大小")
    parser.add_argument("--tmp-mb", type=int, default=32, help="沙盒内 /tmp tmpfs 大小")
    parser.add_argument("--keep", action="store_true", help="保留临时沙盒根便于排查")
    parser.add_argument("--token", default="",
                        help="本次运行的标识（写进 init.py 的 argv，供恢复时在 /proc 里认人；缺省自动生成）")
    parser.add_argument("--disk-gate-gib", type=float, default=DISK_GATE_MIN_GIB,
                        help=f"起跑前要求的最小可用空间（GiB，默认 {DISK_GATE_MIN_GIB:g}；0 表示不检查）")
    parser.add_argument("--disk-limit-mib", type=int, default=DISK_WATCHDOG_BYTES // (1 << 20),
                        help="运行中磁盘增量的 watchdog 上限（MiB，非配额）")
    parser.add_argument("--disk-sample-interval", type=float, default=DISK_SAMPLE_INTERVAL,
                        help=f"磁盘采样间隔秒数（默认 {DISK_SAMPLE_INTERVAL:g}）")
    parser.add_argument("--json", action="store_true", help="输出 JSON（机器可读）")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="-- 之后的命令")
    args = parser.parse_args(argv)

    command = args.command[1:] if args.command and args.command[0] == "--" else args.command
    if not command:
        parser.error("缺少要执行的命令（用 -- 分隔）")

    payload = Path(args.payload).resolve() if args.payload else None
    if payload is not None and not payload.is_dir():
        parser.error(f"--payload 不是目录：{payload}")

    try:
        memory = _parse_size(args.memory)
    except argparse.ArgumentTypeError as exc:
        parser.error(str(exc))

    require = tuple(x.strip() for x in args.require_resources.split(",") if x.strip())
    bad = [x for x in require if x not in RESOURCE_NAMES]
    if bad:
        parser.error(f"--require-resources 里有未知项：{', '.join(bad)}")

    res = run_sandbox(
        command,
        Path(args.work),
        mode=args.mode,
        timeout=args.timeout,
        memory=memory,
        pids=args.pids,
        payload=payload,
        rootfs_mb=args.rootfs_mb,
        tmp_mb=args.tmp_mb,
        keep=args.keep,
        policy=args.policy,
        allow_degraded_isolation=args.allow_degraded_isolation,
        allow_unmet_resources=args.allow_unmet_resources,
        allow_no_caps=args.allow_no_caps,
        seccomp=not args.no_seccomp,
        caps=args.caps,
        require_resources=require,
        token=args.token,
        disk_gate_gib=args.disk_gate_gib,
        disk_limit_bytes=max(args.disk_limit_mib, 0) * (1 << 20),
        disk_sample_interval=args.disk_sample_interval,
    )

    if args.json:
        print(json.dumps(res.as_dict(), ensure_ascii=False, indent=2))
    else:
        _print_human(res)

    if res.error:
        return EXIT_LAUNCHER
    if res.cancelled:
        try:
            sig = getattr(signal, res.cancelled_by or "SIGTERM")
        except AttributeError:
            sig = signal.SIGTERM
        return EXIT_CANCELLED.get(sig, 143)
    if res.disk_exceeded:
        return EXIT_DISK_WATCHDOG
    if res.timed_out:
        return EXIT_TIMEOUT
    return res.exit_code if res.exit_code is not None else EXIT_LAUNCHER


if __name__ == "__main__":
    raise SystemExit(main())
