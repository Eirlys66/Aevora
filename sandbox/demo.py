#!/usr/bin/env python3
"""沙盒启动器的最小演示（临时目录，跑完自清）。

覆盖的问题清单：

  · 载荷**主动 setsid 脱离进程组**后，超时/主进程退出时还能不能收干净；
  · seccomp 是否真的把 unshare/mount/chroot 挡成 EPERM；
  · CAP_SYS_ADMIN 是否真的从 bounding set 里摘掉了（重 exec 也拿不回来）；
  · /etc 是否从"整目录"收窄成白名单（shadow 应当直接不存在，awk 还得能用）；
  · strict 策略下 mode=none、--caps none、缺资源配额 是否都拒绝启动；
  · **init 闸**：capability 摘不掉时，载荷是不是真的一字节都没执行；
  · **隔离与资源分离**：isolation=full 时 cpu 仍在 unenforced、disk 只在 watchdog；
  · pids 上限是否真的挡住 fork 炸弹；
  · **P0-1 取消**：SIGTERM 掉启动器后整棵树是否立刻收干净（退出码 143、无孤儿）；
  · **P0-2 身份**：`AEVORA_SBX_PID` 行是否可解析，token 是否真进了 init.py 的 cmdline；
  · **P0-6 磁盘**：余量不足是否 125 且载荷零执行，越线是否硬杀并记下 sampled_peak。

不读任何真实敏感文件，不碰现有项目，不部署、不改系统权限。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import run as sandbox_run  # noqa: E402  同目录的启动器

PROBE = Path(__file__).resolve().parent / "demo_probe.py"
RUN_PY = Path(__file__).resolve().parent / "run.py"
INIT_PY = Path(__file__).resolve().parent / "init.py"
SLEEP_MARKER = "sleep 777"  # 独特标记，便于 pgrep 核对孤儿


class Report:
    """断言表。

    注意：**步骤号**（print 出来的 "1." "2."）和**断言序号**（`[01]`）是两套东西。
    有的步骤只打印信息、不做断言（第 18 步），所以断言数永远比最大步骤号少。
    之前报告写 "24/24" 而有人数出 23，就是被这个差值绊了一下——
    现在每条断言自带连续序号，`[01]`…`[NN]` 一眼能数，不用再猜。
    """

    def __init__(self) -> None:
        self.rows: list[tuple[str, str, bool, str]] = []

    def add(self, step: str, expect: str, ok: bool, detail: str) -> None:
        self.rows.append((step, expect, ok, detail))
        idx = len(self.rows)
        print(f"  [{idx:02d}] {'PASS' if ok else 'FAIL'} {step:<26} 期望 {expect:<24} 实得 {detail}")

    @property
    def failed(self) -> list[tuple[str, str, bool, str]]:
        return [r for r in self.rows if not r[2]]

    def summary(self) -> int:
        total = len(self.rows)
        bad = len(self.failed)
        print()
        print(f"合计 {total} 项断言，通过 {total - bad}，失败 {bad}")
        if bad:
            print("失败项：")
            for step, expect, _, detail in self.failed:
                print(f"  - {step}: 期望 {expect}，实得 {detail}")
        return 0 if bad == 0 else 1


def _leftovers(pattern: str) -> list[str]:
    try:
        found = subprocess.run(["pgrep", "-af", pattern], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return ["<pgrep 不可用，无法核对>"]
    return [ln for ln in found.stdout.splitlines() if "pgrep" not in ln and "demo.py" not in ln]


def _probe(action: str, *extra: str) -> list[str]:
    return ["/usr/bin/python3", "/opt/aevora/payload/demo_probe.py", action, *extra]


def _grep_cmdline(needle: str) -> list[int]:
    """扫 /proc/*/cmdline 找含 needle 的进程。恢复流程就是这么认人的。"""
    hits: list[int] = []
    try:
        entries = os.scandir("/proc")
    except OSError:
        return hits
    with entries:
        for entry in entries:
            if not entry.name.isdigit():
                continue
            try:
                raw = Path(entry.path, "cmdline").read_bytes()
            except OSError:
                continue
            if needle.encode() in raw:
                hits.append(int(entry.name))
    return hits


def _refuse(cmd: list[str], work: Path, env_extra: dict | None = None) -> tuple[int, str]:
    """用子进程调 run.py，验证 strict 策略是否拒绝启动。"""
    env = dict(os.environ)
    if env_extra:
        for k, v in env_extra.items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = v
    proc = subprocess.run(
        [sys.executable, str(RUN_PY), "--work", str(work)] + cmd,
        capture_output=True, text=True, timeout=60, env=env,
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Aevora 沙盒最小演示")
    parser.add_argument("--keep", action="store_true", help="保留临时目录")
    parser.add_argument("--timeout", type=float, default=2.0, help="超时演示用的秒数")
    args = parser.parse_args(argv)

    base = Path(tempfile.mkdtemp(prefix="aevora-demo-"))
    work = base / "work"
    outside = base / "outside"
    payload = base / "payload"
    for d in (work, outside, payload):
        d.mkdir()
    shutil.copy2(PROBE, payload / "demo_probe.py")

    marker = outside / "outside-marker.txt"
    marker.write_text("AEVORA-OUTSIDE-MARKER\n", encoding="utf-8")

    art_dir = work / "demo-project" / "task-abc" / "2026" / "10" / "23"
    art_dir.mkdir(parents=True)

    rep = Report()
    print(f"临时根目录 {base}")
    print(f"  可写区   {work}")
    print(f"  目录外   {outside}（含 outside-marker.txt）")
    print()

    common = dict(payload=payload, timeout=20.0)
    last_full = None

    try:
        print("1. 允许的目录内执行命令")
        res = sandbox_run.run_sandbox(["/bin/echo", "hello-from-aevora-sandbox"], work, **common)
        last_full = res
        rep.add("echo 在沙盒内执行", "stdout 命中",
                res.exit_code == 0 and "hello-from-aevora-sandbox" in res.stdout,
                f"rc={res.exit_code} out={res.stdout.strip()!r}")

        print("2. 允许的目录内写文件")
        res = sandbox_run.run_sandbox(_probe("write", "/work/inside.txt", "written-inside"), work, **common)
        landed = work / "inside.txt"
        rep.add("写 /work/inside.txt", "落在宿主目录",
                "WRITE_OK" in res.stdout and landed.is_file() and "written-inside" in landed.read_text(),
                f"{res.stdout.strip()!r} host={landed.is_file()}")

        print("3. 产物路径符合 artifacts 约定")
        res = sandbox_run.run_sandbox(
            _probe("write", "/work/demo-project/task-abc/2026/10/23/job-0001__note.txt", "body"), work, **common)
        art_file = art_dir / "job-0001__note.txt"
        rep.add("写 artifacts 形状路径", "rel_path 一致",
                art_file.is_file() and "WRITE_OK" in res.stdout,
                f"rel_path={art_file.relative_to(work)} exists={art_file.is_file()}")

        print("4. 沙盒内 /tmp 是私有 tmpfs")
        res = sandbox_run.run_sandbox(_probe("write", "/tmp/scratch.txt", "scratch"), work, **common)
        rep.add("写 /tmp/scratch.txt", "宿主 /tmp 无此文件",
                "WRITE_OK" in res.stdout and not Path("/tmp/scratch.txt").exists(),
                f"{res.stdout.strip()!r} host_leak={Path('/tmp/scratch.txt').exists()}")

        print("5. 目录之外读不到（命名空间 + chroot）")
        res = sandbox_run.run_sandbox(_probe("read", str(marker)), work, **common)
        rep.add("读目录外文件 [both]", "READ_DENIED",
                "READ_DENIED" in res.stdout, res.stdout.strip() or res.stderr.strip()[:80])

        print("6. 目录之外写不进去（命名空间 + chroot）")
        escape = outside / "escaped.txt"
        res = sandbox_run.run_sandbox(_probe("write", str(escape), "escaped"), work, **common)
        rep.add("写目录外文件 [both]", "WRITE_DENIED 且宿主无文件",
                "WRITE_DENIED" in res.stdout and not escape.exists(),
                f"{res.stdout.strip()!r} host_created={escape.exists()}")

        print("7. 只套 Landlock 时对照（看得见、打不开）")
        res = sandbox_run.run_sandbox(
            ["/usr/bin/python3", str(payload / "demo_probe.py"), "read", str(marker)],
            work, payload=payload, timeout=20.0, mode="landlock", policy="permissive",
        )
        rep.add("读目录外文件 [landlock]", "READ_DENIED EACCES",
                "READ_DENIED" in res.stdout and "EACCES" in res.stdout,
                res.stdout.strip() or res.stderr.strip()[:80])

        print("8. 父进程继承的 fd 不能带进沙盒")
        fd = os.open(str(marker), os.O_RDONLY)
        try:
            os.set_inheritable(fd, True)
            res = sandbox_run.run_sandbox(_probe("read-fd", str(fd)), work, **common)
        finally:
            os.close(fd)
        rep.add("读父进程传入的 fd", "FD_DENIED EBADF",
                "FD_DENIED" in res.stdout and "EBADF" in res.stdout,
                res.stdout.strip() or res.stderr.strip()[:80])

        print("9. 沙盒内无网络")
        res = sandbox_run.run_sandbox(_probe("net", "1.1.1.1", "80"), work, **common)
        rep.add("TCP 连 1.1.1.1:80", "NET_DENIED",
                "NET_DENIED" in res.stdout, res.stdout.strip() or res.stderr.strip()[:80])

        print("10. 超时杀整族（普通后台子进程）")
        before = _leftovers(SLEEP_MARKER)
        started = time.monotonic()
        res = sandbox_run.run_sandbox(
            ["/bin/sh", "-c", f"{SLEEP_MARKER} & {SLEEP_MARKER}"], work, payload=payload, timeout=args.timeout)
        elapsed = time.monotonic() - started
        time.sleep(0.3)
        after = _leftovers(SLEEP_MARKER)
        rep.add("超时后无孤儿", f"timed_out 且 <{args.timeout + 5:g}s",
                res.timed_out and elapsed < args.timeout + 5 and not after,
                f"timed_out={res.timed_out} {elapsed:.2f}s {res.kill_signal} 残留={len(after)}")

        print("11. setsid 脱离进程组后，主进程退出仍要收干净")
        before = _leftovers(SLEEP_MARKER)
        res = sandbox_run.run_sandbox(
            ["/bin/sh", "-c", f"setsid {SLEEP_MARKER} >/dev/null 2>&1 & sleep 0.3; exit 0"],
            work, payload=payload, timeout=15.0)
        time.sleep(0.5)
        after = _leftovers(SLEEP_MARKER)
        rep.add("setsid 子进程随主进程退出被清", "无残留",
                res.exit_code == 0 and not after,
                f"rc={res.exit_code} 残留={len(after)} {after[:1]}")

        print("12. setsid 脱离进程组后，超时仍要收干净")
        before = _leftovers(SLEEP_MARKER)
        res = sandbox_run.run_sandbox(
            ["/bin/sh", "-c", f"setsid {SLEEP_MARKER} >/dev/null 2>&1 & sleep 600"],
            work, payload=payload, timeout=args.timeout)
        time.sleep(0.5)
        after = _leftovers(SLEEP_MARKER)
        rep.add("setsid 子进程随超时被清", "无残留",
                res.timed_out and not after,
                f"timed_out={res.timed_out} {res.kill_signal} 残留={len(after)} {after[:1]}")

        print("13. seccomp：管理类 syscall 应当 EPERM")
        res = sandbox_run.run_sandbox(_probe("admin"), work, **common)
        out = res.stdout.strip()
        rep.add("unshare/mount/chroot", "全部 EPERM",
                out.count("EPERM") >= 3, out or res.stderr.strip()[:80])

        print("14. capability bounding set 里没有 CAP_SYS_ADMIN")
        res = sandbox_run.run_sandbox(_probe("caps"), work, **common)
        rep.add("CapBnd 检查", "CAPPED_SYS_ADMIN=False",
                "CAPPED_SYS_ADMIN=False" in res.stdout, res.stdout.strip()[:120])

        print("15. /etc 已收窄成白名单")
        res = sandbox_run.run_sandbox(_probe("read", "/etc/shadow"), work, **common)
        shadow_gone = "READ_DENIED ENOENT" in res.stdout
        res2 = sandbox_run.run_sandbox(_probe("read", "/etc/passwd"), work, **common)
        passwd_ok = "READ_OK" in res2.stdout
        res3 = sandbox_run.run_sandbox(["/usr/bin/awk", 'BEGIN{print "awk-ok"}'], work, **common)
        rep.add("/etc/shadow 不存在、passwd/awk 可用", "ENOENT + 仍可用",
                shadow_gone and passwd_ok and "awk-ok" in res3.stdout,
                f"shadow={res.stdout.strip()!r} passwd_ok={passwd_ok} awk={res3.stdout.strip()!r}")

        print("16. strict 策略拒绝 mode=none")
        rc, out = _refuse(["--mode", "none", "--", "/bin/true"], work)
        rep.add("拒绝 mode=none", "rc=125 且拒绝启动",
                rc == 125 and "拒绝启动" in out, f"rc={rc}")

        print("17. strict 策略拒绝「内存上限不可用」")
        rc, out = _refuse(["--memory", "256M", "--", "/bin/true"], work,
                          env_extra={"XDG_RUNTIME_DIR": None, "DBUS_SESSION_BUS_ADDRESS": None})
        rep.add("拒绝无内存上限的运行", "rc=125 且拒绝启动",
                rc == 125 and "拒绝启动" in out, f"rc={rc}")

        print("18. 沙盒内的视图（仅信息输出，不产生断言）")
        res = sandbox_run.run_sandbox(_probe("info"), work, **common)
        for line in res.stdout.splitlines():
            print(f"       {line}")

        # ── 以下针对本轮审阅意见 ──

        print("19. strict 拒绝 --caps none（不许悄悄报 full）")
        rc, out = _refuse(["--caps", "none", "--", "/bin/true"], work)
        rep.add("拒绝 --caps none", "rc=125 且点名 capability",
                rc == 125 and "拒绝启动" in out and "capability" in out,
                f"rc={rc}")

        print("20. init 闸：摘不掉 capability 时，载荷一个字节都不执行")
        # 以宿主 uid 1000 直接跑 init.py（没有 CAP_SETPCAP），要求 admin。
        # 正确行为：prctl 全部 EPERM → 自检不过 → exit 78，且 echo 绝不执行。
        proc = subprocess.run(
            [sys.executable, str(INIT_PY), "--caps", "admin", "--", "/bin/echo", "SHOULD_NOT_RUN"],
            capture_output=True, text=True, timeout=30,
        )
        attested = "AEVORA_INIT_ATTEST" in (proc.stderr or "") and '"ok": false' in (proc.stderr or "")
        rep.add("init 拒绝且不执行载荷", "rc=78 且无载荷输出",
                proc.returncode == 78 and "SHOULD_NOT_RUN" not in (proc.stdout or "") and attested,
                f"rc={proc.returncode} 载荷输出={(proc.stdout or '').strip()!r} 回执={attested}")

        print("21. 资源要求可单独提，缺了照样拒绝（CPU 就是缺的那项）")
        rc, out = _refuse(["--require-resources", "memory,pids,cpu", "--", "/bin/true"], work)
        rep.add("拒绝缺 CPU 配额的运行", "rc=125 且点名 cpu",
                rc == 125 and "cpu" in out.lower(), f"rc={rc}")

        print("22. isolation 与 resources 是两个独立结论（caps=none 时只降隔离）")
        res = sandbox_run.run_sandbox(["/bin/true"], work, **common,
                                     caps="none", policy="permissive", allow_no_caps=True)
        rep.add("caps=none → isolation≠full 而 resources 仍满足",
                "isolation=degraded 且 resources.satisfied=True",
                res.isolation == "degraded" and res.resources["satisfied"],
                f"isolation={res.isolation} resources.satisfied={res.resources['satisfied']}")

        print("23. full 模式下 CPU 在 unenforced、磁盘在 watchdog（两种都不是配额）")
        unenf = (last_full.resources or {}).get("unenforced", {})
        wdblock = (last_full.resources or {}).get("watchdog", {})
        enfblock = (last_full.resources or {}).get("enforced", {})
        rep.add("full 不冒充资源受限", "cpu 在 unenforced、disk 在 watchdog",
                last_full.isolation == "full" and "cpu" in unenf
                and "disk" in wdblock and "disk" not in enfblock,
                f"isolation={last_full.isolation} unenforced={sorted(unenf)} watchdog={sorted(wdblock)}")

        print("24. full 的 capability 结论是按掩码复核过的，不是照请求填的")
        capf = last_full.isolation_features.get("caps", {})
        rep.add("caps 经 CapBnd 复核", "verified=True 且 dropped>0",
                capf.get("verified") is True and (capf.get("dropped") or 0) > 0,
                f"verified={capf.get('verified')} dropped={capf.get('dropped')} "
                f"{str(capf.get('detail'))[:46]}")

        print("25. pids 上限真的挡住 fork 炸弹")
        res = sandbox_run.run_sandbox(
            ["/bin/sh", "-c", "for i in $(seq 1 60); do sleep 3 & done; wait"],
            work, **common, pids=32)
        blob = res.stdout + res.stderr
        rep.add("TasksMax=32 挡住 60 个并发", "Cannot fork 或非零退出",
                "Cannot fork" in blob or res.exit_code != 0,
                f"rc={res.exit_code} {(blob.strip()[:70] or '(无输出)')!r}")

        # ── 以下针对 P0-1 / P0-2 / P0-6 ──

        print("26. 启动器把进程身份报出来（P0-2）")
        proc = subprocess.run(
            [sys.executable, str(RUN_PY), "--work", str(work), "--token", "demotok26",
             "--", "/bin/true"],
            capture_output=True, text=True, timeout=90,
        )
        line = next((ln for ln in (proc.stderr or "").splitlines()
                     if ln.startswith("AEVORA_SBX_PID ")), "")
        ident, detail = {}, "stderr 里没有 AEVORA_SBX_PID 行"
        if line:
            try:
                ident = json.loads(line[len("AEVORA_SBX_PID "):])
                missing = [k for k in ("pid", "pgid", "boot_id", "start_ticks", "token") if not ident.get(k)]
                detail = f"pid={ident.get('pid')} ticks={ident.get('start_ticks')} 缺={missing}"
            except ValueError as exc:
                detail = f"JSON 解析失败：{exc}"
        rep.add("stderr 有可解析的身份行", "四元组齐全且 token 一致",
                bool(ident) and not [k for k in ("pid", "pgid", "boot_id", "start_ticks", "token")
                                     if not ident.get(k)] and ident.get("token") == "demotok26",
                detail)

        print("27. token 出现在 init.py 的 cmdline 里（恢复时靠它认人）")
        p = subprocess.Popen(
            [sys.executable, str(RUN_PY), "--work", str(work), "--timeout", "20",
             "--token", "demotok27", "--", "/bin/sh", "-c", "sleep 6"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        hits: list[int] = []
        try:
            for _ in range(50):
                time.sleep(0.1)
                hits = _grep_cmdline("demotok27")
                if hits:
                    break
        finally:
            try:
                p.wait(timeout=25)
            except subprocess.TimeoutExpired:
                p.kill()
        rep.add("按 token 能在 /proc 里定位进程", "至少 1 个命中",
                bool(hits), f"命中 {len(hits)} 个 pid={hits[:3]}")

        print("28. SIGTERM 掉 run.py：取消立刻生效、无孤儿（P0-1）")
        # 早期版本只给 run.py 发 SIGTERM，unshare→init→载荷 会全被 PID 1 收养，
        # 一直跑到墙钟到期。这里量三件事：退出码、耗时、有没有残留。
        marker28 = "sleep 779"
        p = subprocess.Popen(
            [sys.executable, str(RUN_PY), "--work", str(work), "--timeout", "60",
             "--", "/bin/sh", "-c", marker28],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        elapsed = 99.0
        try:
            time.sleep(2.5)
            t0 = time.monotonic()
            p.terminate()
            p.wait(timeout=25)
            elapsed = time.monotonic() - t0
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
        time.sleep(0.4)
        left = _leftovers(marker28)
        rep.add("取消后 3s 内结束且无残留", "rc=143、<6s、无残留",
                p.returncode == 143 and elapsed < 6 and not left,
                f"rc={p.returncode} {elapsed:.2f}s 残留={len(left)}")

        print("29. 磁盘余量闸门：不足则 125，载荷零执行（P0-6 闸门）")
        canary = work / "gate-should-not-exist.txt"
        rc, out = _refuse(["--disk-gate-gib", "999999", "--",
                           "/bin/sh", "-c", f"echo ran > {canary}"], work)
        rep.add("余量不足拒绝启动", "rc=125 且载荷零执行",
                rc == 125 and "磁盘余量不足" in out and not canary.exists(),
                f"rc={rc} 载荷留痕={canary.exists()}")

        print("30. 磁盘 watchdog：越线硬杀并记录采样峰值（P0-6 watchdog）")
        wd_work = base / "wd"
        wd_work.mkdir()
        res = sandbox_run.run_sandbox(
            ["/usr/bin/python3", "-c",
             "open('/work/big.bin','wb').write(b'0'*(4<<20)); import time; time.sleep(20)"],
            wd_work, **common, disk_limit_bytes=1 << 20)
        dw = (res.disk or {}).get("watchdog") or {}
        rep.add("越线硬杀且记账", "disk_exceeded、SIGKILL、sampled_peak>0",
                res.disk_exceeded and res.kill_signal == "SIGKILL"
                and (dw.get("sampled_peak_bytes") or 0) > 0,
                f"exceeded={res.disk_exceeded} sig={res.kill_signal} "
                f"sampled_peak={dw.get('sampled_peak_bytes')}")

        print("31. 磁盘口径：字段名带 sampled，且 disk 绝不落进 enforced")
        rep.add("sampled 命名 + 三区划分", "sampled_peak_bytes 在、disk 只在 watchdog",
                "sampled_peak_bytes" in dw and "peak_bytes" not in dw
                and "disk" not in ((res.resources or {}).get("enforced") or {})
                and "disk" in ((res.resources or {}).get("watchdog") or {}),
                f"watchdog keys={sorted(dw)}")

        if last_full is not None:
            print()
            print("最后一次完整运行的结论（两套状态分开看）：")
            print(f"  · 隔离 {last_full.isolation}（访问边界）")
            for k, v in last_full.isolation_features.items():
                print(f"      {k}: {v}")
            print(f"  · 资源 {'满足要求' if last_full.resources['satisfied'] else '不满足要求'}"
                  f"（配额，与隔离无关；要求 {', '.join(last_full.resources['required']) or '无'}）")
            for k, v in last_full.resources["enforced"].items():
                print(f"      ✓ {k}: {v}")
            for k, v in (last_full.resources.get("watchdog") or {}).items():
                print(f"      ~ {k}: {v}")
            for k, v in last_full.resources["unenforced"].items():
                print(f"      ✗ {k}: {v}")

    finally:
        if args.keep:
            print(f"\n临时目录已保留：{base}")
        else:
            shutil.rmtree(base, ignore_errors=True)
            print(f"\n临时目录已清理：{base}")

    return rep.summary()


if __name__ == "__main__":
    raise SystemExit(main())
