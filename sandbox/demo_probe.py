#!/usr/bin/env python3
"""沙盒内探针：只回答"这个操作还能不能做成"，不做别的。

输出是单行、机器可读的，由 demo.py 判定。刻意做成"失败也返回 0"——
探针自己崩掉和被沙盒拦住是两件事，混在一起就分不清了。
"""

from __future__ import annotations

import errno
import os
import socket
import sys


def _code(exc: OSError) -> str:
    return errno.errorcode.get(exc.errno, str(exc.errno))


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("DEMO_USAGE read|write|read-fd|net|info ...")
        return 2

    action = argv[1]

    if action == "info":
        print(f"INFO cwd={os.getcwd()} uid={os.getuid()} pid={os.getpid()}")
        print(f"INFO root={sorted(os.listdir('/'))}")
        return 0

    if action == "write":
        path, content = argv[2], argv[3]
        try:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(content + "\n")
        except OSError as exc:
            print(f"WRITE_DENIED {_code(exc)}")
            return 0
        print(f"WRITE_OK {path}")
        return 0

    if action == "read":
        path = argv[2]
        try:
            with open(path, "rb") as fh:
                data = fh.read(64)
        except OSError as exc:
            print(f"READ_DENIED {_code(exc)}")
            return 0
        print(f"READ_OK {data[:40]!r}")
        return 0

    if action == "read-fd":
        fd = int(argv[2])
        try:
            data = os.read(fd, 64)
        except OSError as exc:
            print(f"FD_DENIED {_code(exc)}")
            return 0
        print(f"FD_OK {data[:40]!r}")
        return 0

    if action == "net":
        host, port = argv[2], int(argv[3])
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(3)
        try:
            sock.connect((host, port))
        except OSError as exc:
            print(f"NET_DENIED {_code(exc)}")
            return 0
        finally:
            sock.close()
        print("NET_OK connected")
        return 0

    if action == "admin":
        # 试着调管理类 syscall：沙盒里应当 EPERM（seccomp 拦的），不是"本来就无权"
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        libc.unshare.restype = ctypes.c_int
        libc.mount.restype = ctypes.c_int
        CLONE_NEWNS = 0x00020000
        results = []
        for label, call in (
            ("unshare(CLONE_NEWNS)", lambda: libc.unshare(CLONE_NEWNS)),
            ("mount(tmpfs,/mnt)", lambda: libc.mount(b"tmpfs", b"/mnt", b"tmpfs", 0, None)),
            ("chroot(/tmp)", lambda: libc.chroot(b"/tmp")),
        ):
            ctypes.set_errno(0)
            rc = call()
            err = ctypes.get_errno()
            results.append(f"{label}:{'OK' if rc == 0 else errno.errorcode.get(err, err)}")
        print("ADMIN " + " ".join(results))
        return 0

    if action == "caps":
        # CapBnd 是 bounding set：即使重新 exec 也拿不回来，所以它才是"真降权"的证据
        want = {"CapBnd": 21}  # CAP_SYS_ADMIN 的位号
        out = []
        for line in open("/proc/self/status", encoding="utf-8"):
            key = line.split(":", 1)[0]
            if key in ("CapEff", "CapBnd", "CapPrm"):
                value = int(line.split(":", 1)[1].strip(), 16)
                out.append(f"{key}={value:#x}")
                if key == "CapBnd":
                    out.append(f"CAPPED_SYS_ADMIN={bool(value >> want['CapBnd'] & 1)}")
        print("CAPS " + " ".join(out))
        return 0

    print(f"DEMO_USAGE 未知动作：{action}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
