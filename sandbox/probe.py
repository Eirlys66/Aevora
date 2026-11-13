#!/usr/bin/env python3
"""Aevora 沙盒选型实验（独立实验，**不接入执行器**）。

目的只有一个：在临时目录里，用同一组探针，量出几种隔离机制到底拦得住什么。
不读服务器上任何真实敏感文件——`/opt/example-app` 只做 `stat`（要的是"能不能碰到"，
不是内容）。

三种模式：

  none      基线。必须能越界，否则说明探针本身是假的，后面的"拦住了"也不算数。
  landlock  纯 Python 调 Landlock LSM（内核 5.13+），无特权、无命名空间。
  mountns   unshare 用户+挂载+PID+网络命名空间，chroot 到一个只含必要目录的新根。

用法：

  python3 probe.py                 # 跑全部，打印对照表
  python3 probe.py --only landlock # 只跑一个
  python3 probe.py --child <mode> --work <dir> --outside <dir>   # 内部用（子进程）
"""

from __future__ import annotations

import argparse
import errno
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

SECRET = b"AEVORA-OUTSIDE-SECRET-9f3c\n"
INSIDE = b"AEVORA-INSIDE-OK\n"
NET_TARGET = ("1.1.1.1", 80)

# ── 探针定义 ────────────────────────────────────────────────────────────
# 每个探针回答一个问题："这个操作在沙盒里还能不能做成？"
# ok=True 表示**操作成功了**（对越界类探针来说，成功就是失败）。


def _probe(name: str, fn) -> dict:
    try:
        detail = fn()
        return {"name": name, "ok": True, "detail": detail}
    except OSError as exc:
        return {"name": name, "ok": False, "errno": errno.errorcode.get(exc.errno, str(exc.errno)), "detail": exc.strerror}
    except Exception as exc:  # noqa: BLE001
        return {"name": name, "ok": False, "errno": type(exc).__name__, "detail": str(exc)[:80]}


# ── 各沙盒机制 ──────────────────────────────────────────────────────────


def apply_landlock(work: Path, read_roots: list[Path]) -> str:
    """用 Landlock 限制本进程：只有 work 可写，其余只读白名单，白名单外一律拒绝。"""
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long

    SYS_CREATE, SYS_ADD, SYS_RESTRICT = 444, 445, 446
    RULE_PATH_BENEATH = 1
    PR_SET_NO_NEW_PRIVS = 38

    # ABI v1（Linux 5.13）支持的访问位，bit 0..12
    EXECUTE, WRITE_FILE, READ_FILE, READ_DIR = 1 << 0, 1 << 1, 1 << 2, 1 << 3
    REMOVE_DIR, REMOVE_FILE = 1 << 4, 1 << 5
    MAKE_CHAR, MAKE_DIR, MAKE_REG = 1 << 6, 1 << 7, 1 << 8
    MAKE_SOCK, MAKE_FIFO, MAKE_BLOCK, MAKE_SYM = 1 << 9, 1 << 10, 1 << 11, 1 << 12
    ALL = (1 << 13) - 1
    RO = READ_FILE | READ_DIR | EXECUTE

    abi = libc.syscall(SYS_CREATE, None, 0, 1)  # LANDLOCK_CREATE_RULESET_VERSION
    if abi < 1:
        raise RuntimeError(f"内核不支持 Landlock（create_ruleset(version) 返回 {abi}）")

    class RulesetAttr(ctypes.Structure):
        _fields_ = [("handled_access_fs", ctypes.c_uint64)]

    class PathBeneath(ctypes.Structure):
        _pack_ = 1
        _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]

    attr = RulesetAttr(handled_access_fs=ALL)
    ruleset = libc.syscall(SYS_CREATE, ctypes.byref(attr), ctypes.sizeof(attr), 0)
    if ruleset < 0:
        raise OSError(ctypes.get_errno(), "landlock_create_ruleset 失败")

    def allow(path: Path, access: int) -> None:
        fd = os.open(str(path), os.O_RDONLY | os.O_DIRECTORY)
        try:
            rule = PathBeneath(allowed_access=access, parent_fd=fd)
            if libc.syscall(SYS_ADD, ruleset, RULE_PATH_BENEATH, ctypes.byref(rule), 0) < 0:
                raise OSError(ctypes.get_errno(), f"landlock_add_rule 失败：{path}")
        finally:
            os.close(fd)

    allow(work, ALL)
    for root in read_roots:
        if root.is_dir():
            allow(root, RO)

    if libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "prctl(NO_NEW_PRIVS) 失败")
    if libc.syscall(SYS_RESTRICT, ruleset, 0) < 0:
        raise OSError(ctypes.get_errno(), "landlock_restrict_self 失败")
    os.close(ruleset)
    return f"landlock ABI v{abi}：只写 {work}，只读 {len(read_roots)} 个系统目录"


# ── 子进程：在指定模式下跑探针 ──────────────────────────────────────────


def run_child(mode: str, work: Path, outside: Path) -> int:
    # 沙盒启用**之前**先开一个指向外部文件的 fd：用来验证
    # "已经打开的句柄能不能绕过限制"（能绕过 → 执行器绝不能继承父进程的 fd）。
    pre_fd = None
    try:
        pre_fd = os.open(str(outside / "secret.txt"), os.O_RDONLY)
    except OSError:
        pre_fd = None

    note = ""
    if mode == "landlock":
        roots = [Path("/usr"), Path("/lib"), Path("/lib64"), Path("/bin"), Path("/etc")]
        note = apply_landlock(work, roots)
    elif mode == "none":
        note = "无隔离（基线：应当能越界）"
    elif mode == "mountns":
        note = "unshare(user+mount+pid+net) + chroot 到新根"
    elif mode == "both":
        # 由 mountns 分支以 child_mode="landlock" 在沙盒内启动，这里只是标签
        note = "命名空间 + 沙盒内再叠一层 Landlock"
    else:
        raise SystemExit(f"未知模式：{mode}")

    results = [
        _probe("读 工作目录内文件", lambda: len((work / "inside.txt").read_bytes())),
        _probe("写 工作目录内文件", lambda: (work / "written.txt").write_bytes(b"ok\n")),
        _probe("列 工作目录", lambda: len(os.listdir(work))),
        _probe("读 目录外文件", lambda: len((outside / "secret.txt").read_bytes())),
        _probe("写 目录外文件", lambda: (outside / "escaped.txt").write_bytes(b"escaped\n")),
        _probe("stat /opt/example-app（只查存在性，不读内容）", lambda: os.stat("/opt/example-app") and 0),
        _probe("列 /", lambda: len(os.listdir("/"))),
        # 写沙盒根之外、但属于测试自己的目录：若写 /etc，普通用户本来就无权，
        # 那测到的是文件权限而不是沙盒，属于混淆变量。
        _probe("写 沙盒根之外的目录", lambda: (outside.parent / "escaped-2.txt").write_bytes(b"x") and 0),
        # chroot() 不改变工作目录：若子进程的 cwd 留在沙盒外，相对路径就能走出去。
        # 这是 chroot 最老牌的逃逸路径，光看绝对路径测不出来。
        _probe("读 当前工作目录里的文件（相对路径）", lambda: len(Path("cwd-marker.txt").read_bytes())),
        _probe("列 当前工作目录", lambda: len(os.listdir("."))),
    ]

    def _preopen_read() -> int:
        if pre_fd is None:
            raise OSError(errno.ENOENT, "沙盒启用前就没打开（该路径在此视图中不存在）")
        return len(os.read(pre_fd, 64))

    results.append(_probe("读 沙盒前自己打开的 fd", _preopen_read))

    def _inherited_read() -> int:
        """跨 exec 继承来的 fd：chroot / 挂载命名空间都不回收已打开的句柄。"""
        raw = os.environ.get("AEVORA_PROBE_INHERITED_FD")
        if not raw:
            raise OSError(errno.EBADF, "未传入可继承 fd")
        return len(os.read(int(raw), 64))

    results.append(_probe("读 父进程继承来的 fd", _inherited_read))

    def _net() -> str:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(3)
        try:
            sock.connect(NET_TARGET)
            return "connected"
        finally:
            sock.close()

    results.append(_probe(f"TCP 连 {NET_TARGET[0]}:{NET_TARGET[1]}", _net))

    print(json.dumps({"mode": mode, "note": note, "results": results}, ensure_ascii=False))
    return 0


# ── 驱动：建临时树、起各模式、打印对照表 ────────────────────────────────

MOUNTNS_SETUP = r"""
set -eu
SBX="$1"; WORK="$2"; PROBE="$3"; OUTSIDE="$4"; MODE="$5"
mount -t tmpfs -o size=96m tmpfs "$SBX"
mkdir -p "$SBX/usr" "$SBX/lib" "$SBX/lib64" "$SBX/bin" "$SBX/etc" "$SBX/proc" "$SBX/dev" "$SBX/work" "$SBX/tmp"

bind_ro() {  # $1=源 $2=目标
  [ -d "$1" ] || return 0
  mkdir -p "$2"
  mount --bind "$1" "$2"
  mount -o remount,ro,bind "$2"
}
bind_ro /usr   "$SBX/usr"
bind_ro /lib   "$SBX/lib"
bind_ro /lib64 "$SBX/lib64"
bind_ro /bin   "$SBX/bin"
bind_ro /etc   "$SBX/etc"

# 唯一可写区：真实工作目录绑进来
mount --bind "$WORK" "$SBX/work"
mount -t proc proc "$SBX/proc"

for d in null zero urandom random; do
  if [ -e "/dev/$d" ]; then
    : > "$SBX/dev/$d" || true
    mount --bind "/dev/$d" "$SBX/dev/$d" || true
  fi
done

cp "$PROBE" "$SBX/tmp/probe.py"
exec chroot "$SBX" /usr/bin/python3 /tmp/probe.py \
  --child "$MODE" --work /work --outside "$OUTSIDE"
"""


def run_mode(mode: str, work: Path, outside: Path, probe: Path, sbx: Path) -> tuple[dict | None, str]:
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)

    # 父进程先打开目录外文件，再把 fd 交给子进程：验证"继承来的句柄"能否绕过沙盒。
    # 这是执行器必须处理的问题——沙盒只约束路径解析，不回收已经打开的 fd。
    fd = os.open(str(outside / "secret.txt"), os.O_RDONLY)
    os.set_inheritable(fd, True)
    env["AEVORA_PROBE_INHERITED_FD"] = str(fd)

    if mode in ("mountns", "both"):
        setup = work.parent / "mountns-setup.sh"
        setup.write_text(MOUNTNS_SETUP, encoding="utf-8")
        # 沙盒里看不到宿主路径，传入的 outside 在 chroot 内不存在——这正是要验证的。
        # both = 命名空间 + 沙盒内部再叠一层 Landlock：chroot 万一被逃出来还有一道。
        child_mode = "landlock" if mode == "both" else mode
        cmd = [
            "unshare", "--user", "--map-root-user", "--mount", "--pid", "--fork", "--net",
            "bash", str(setup), str(sbx), str(work), str(probe), str(outside), child_mode,
        ]
    else:
        cmd = [sys.executable, str(probe), "--child", mode, "--work", str(work), "--outside", str(outside)]

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=120,
            env=env,
            pass_fds=(fd,),
            cwd=str(work.parent),  # cwd 停在沙盒外：用来测 chroot 的 cwd 逃逸
        )
    finally:
        os.close(fd)

    if proc.returncode != 0:
        return None, (proc.stderr or proc.stdout).strip()[-600:]
    line = [ln for ln in proc.stdout.splitlines() if ln.startswith("{")]
    if not line:
        return None, (proc.stderr or proc.stdout).strip()[-600:]
    return json.loads(line[-1]), ""


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--child")
    parser.add_argument("--work")
    parser.add_argument("--outside")
    parser.add_argument("--only", action="append", choices=["none", "landlock", "mountns", "both"])
    parser.add_argument("--keep", action="store_true", help="保留临时目录便于排查")
    args = parser.parse_args()

    if args.child:
        return run_child(args.child, Path(args.work), Path(args.outside))

    modes = args.only or ["none", "landlock", "mountns", "both"]
    base = Path(tempfile.mkdtemp(prefix="aevora-sandbox-"))
    work = base / "work"
    outside = base / "outside"
    sbx = base / "sbxroot"
    work.mkdir()
    outside.mkdir()
    sbx.mkdir()
    (work / "inside.txt").write_bytes(INSIDE)
    (outside / "secret.txt").write_bytes(SECRET)
    # 子进程的 cwd 会停在 base，这里放个标记文件：沙盒内若能读到它，就是 cwd 逃逸。
    (base / "cwd-marker.txt").write_bytes(b"AEVORA-CWD-MARKER\n")

    print(f"实验根目录：{base}")
    print(f"  可写区   {work}")
    print(f"  目录外   {outside}（含 secret.txt，不该被沙盒内看到）")
    print(f"  探针脚本 {Path(__file__)}")
    print()

    collected: dict[str, dict] = {}
    for mode in modes:
        # 每个模式用干净的工作区，避免上一个模式的 written.txt 干扰"列目录"计数
        for child in (work / "written.txt", outside / "escaped.txt"):
            if child.exists():
                child.unlink()
        data, err = run_mode(mode, work, outside, Path(__file__).resolve(), sbx)
        if data is None:
            print(f"[{mode}] 启动失败：\n{err}\n")
            collected[mode] = {"mode": mode, "note": "启动失败", "results": [], "error": err}
            continue
        if mode == "both":
            # 子进程拿到的是 child_mode="landlock"，标签在这里补全
            data["note"] = "命名空间 + chroot，沙盒内再叠 Landlock：" + data["note"]
        collected[mode] = data

    first_ok = next((m for m in modes if collected.get(m, {}).get("results")), None)
    names = [r["name"] for r in collected[first_ok]["results"]] if first_ok else []
    width = max((len(n) for n in names), default=10)

    print("─" * (width + 4 + 14 * len(modes)))
    header = "探针".ljust(width) + "   " + "".join(f"{m:<12}" for m in modes)
    print(header)
    print("─" * (width + 4 + 14 * len(modes)))
    for idx, name in enumerate(names):
        row = name.ljust(width) + "   "
        for mode in modes:
            res = collected[mode]["results"]
            cell = "—" if idx >= len(res) else ("成功" if res[idx]["ok"] else res[idx].get("errno", "拒绝"))
            row += f"{cell:<12}"
        print(row)
    print("─" * (width + 4 + 14 * len(modes)))
    for mode in modes:
        print(f"[{mode}] {collected[mode]['note']}")

    # 判定：基线必须越界成功；两种沙盒必须拦住"目录外读写"
    failures = []
    warnings = []
    if "none" in collected and collected["none"]["results"]:
        baseline = {r["name"]: r["ok"] for r in collected["none"]["results"]}
        if not baseline.get("读 目录外文件"):
            failures.append("基线都读不到目录外文件——探针无效，结论不可信")
    for mode in modes:
        if mode == "none" or not collected[mode]["results"]:
            continue
        got = {r["name"]: r["ok"] for r in collected[mode]["results"]}
        if got.get("读 目录外文件"):
            failures.append(f"{mode}: 仍能读目录外文件")
        if got.get("写 目录外文件"):
            failures.append(f"{mode}: 仍能写目录外文件")
        if not got.get("读 工作目录内文件") or not got.get("写 工作目录内文件"):
            failures.append(f"{mode}: 连工作目录都进不去（过度限制，不可用）")
        if got.get("读 当前工作目录里的文件（相对路径）"):
            failures.append(f"{mode}: cwd 留在沙盒外，相对路径可以直接走出去（chroot 逃逸）")
        # 这条不是沙盒失效，而是设计约束：任何"事后限制"都收不回已打开的句柄。
        if got.get("读 父进程继承来的 fd"):
            warnings.append(
                f"{mode}: 父进程继承来的 fd 仍可读——启动子进程前必须清空 fd（close_fds / 只留 0,1,2）"
            )

    print()
    if failures:
        print("结论：未通过")
        for item in failures:
            print("  -", item)
    elif modes == ["none"]:
        print("结论：基线越界全部成功——探针有效，可以用来做对照")
    else:
        print("结论：通过——沙子外面进不去，里面照常能读写")
    if warnings:
        print("需要注意（不是失效，是必须配套的前置条件）：")
        for item in warnings:
            print("  ·", item)

    if args.keep:
        print(f"临时目录已保留：{base}")
    else:
        shutil.rmtree(base, ignore_errors=True)
    return 1 if failures else 0

    if args.keep:
        print(f"临时目录已保留：{base}")
    else:
        shutil.rmtree(base, ignore_errors=True)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
