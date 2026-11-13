"""Descriptor-relative file operations for an untrusted execution directory.

Never resolve a path and reopen it later with API privileges. On Linux openat2
allows ordinary in-root symlinks while the kernel rejects escapes and magic
links. The portable fallback follows no symlinks at all.
"""
from __future__ import annotations

import ctypes
import errno
import os
import platform
import secrets
import stat
from pathlib import Path

from .errors import InvalidRequest

_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
_LIBC = ctypes.CDLL(None, use_errno=True)


class _How(ctypes.Structure):
    _fields_ = [("flags", ctypes.c_uint64), ("mode", ctypes.c_uint64), ("resolve", ctypes.c_uint64)]


def open_directory(path: Path, *, create: bool = False) -> int:
    """Anchor even the configured root through non-following directory opens."""
    path = Path(os.path.abspath(path))
    fd = os.open("/", _DIR)
    try:
        for part in path.parts[1:]:
            if create:
                try:
                    os.mkdir(part, 0o2770, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, _DIR, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


class Directory:
    def __init__(self, root: Path):
        self.root = Path(os.path.abspath(root))
        self.fd = open_directory(self.root)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        os.close(self.fd)

    def relative(self, path: Path | str) -> str:
        candidate = Path(os.path.abspath(self.root / path))
        try:
            return candidate.relative_to(self.root).as_posix()
        except ValueError:
            raise InvalidRequest("路径超出执行环境范围，已拒绝") from None

    def open(self, path: Path | str, flags: int = os.O_RDONLY, *, no_links: bool = False) -> int:
        relative = self.relative(path)
        if platform.machine() in {"x86_64", "aarch64", "riscv64"}:
            how = _How(flags | os.O_CLOEXEC | (0 if flags & getattr(os, "O_PATH", 0) else os.O_NONBLOCK), 0, 0x08 | 0x02 | (0x04 if no_links else 0))
            for _ in range(3):
                fd = _LIBC.syscall(437, self.fd, relative.encode(), ctypes.byref(how), ctypes.sizeof(how))
                if fd >= 0:
                    return fd
                error = ctypes.get_errno()
                if error == errno.EAGAIN:
                    continue
                if error != errno.ENOSYS:
                    raise OSError(error, os.strerror(error), relative)
                break
            else:
                raise OSError(errno.EAGAIN, "目录正在变化，请重试", relative)
        # Older kernels: every component is opened relative to the previous fd.
        parts = Path(relative).parts or (".",)
        current = os.dup(self.fd)
        try:
            for part in parts[:-1]:
                nxt = os.open(part, _DIR, dir_fd=current)
                os.close(current)
                current = nxt
            fd = os.open(parts[-1], flags | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=current)
            if stat.S_ISLNK(os.fstat(fd).st_mode):
                os.close(fd)
                raise OSError(errno.ELOOP, "不跟随符号链接", relative)
            return fd
        finally:
            os.close(current)

    def read(self, path: Path | str, limit: int) -> bytes:
        fd = self.open(path)
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise InvalidRequest("不是普通文件")
            if info.st_size > limit:
                raise InvalidRequest("文件过大，请缩小范围或分页读取")
            content = handle.read(limit + 1)
            if len(content) > limit:
                raise InvalidRequest("文件过大，请缩小范围或分页读取")
            return content

    def write(self, path: Path | str, content: bytes, *, _depth: int = 0) -> bool:
        relative = Path(self.relative(path))
        parts = relative.parts
        if not parts or relative.name == '.':
            raise InvalidRequest("目标不是普通文件")
        # Create only beneath the anchored root. Each next parent is verified by
        # a fresh openat2; a swapped symlink never becomes an absolute write.
        parent = Path('.')
        for component in parts[:-1]:
            fd = self.open(parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                try:
                    os.mkdir(component, 0o2770, dir_fd=fd)
                    created = True
                except FileExistsError:
                    created = False
                if created:
                    child_fd = self.open(parent / component, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        os.fchmod(child_fd, 0o2770)
                    finally:
                        os.close(child_fd)
            finally:
                os.close(fd)
            parent /= component
        parent_fd = self.open(parent, os.O_RDONLY | os.O_DIRECTORY)
        temp = f'.aevora-{secrets.token_hex(16)}.tmp'
        try:
            try:
                info = os.stat(relative.name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                existed = False
            else:
                existed = True
                if stat.S_ISLNK(info.st_mode):
                    if _depth >= 4:
                        raise InvalidRequest("链接目标正在变化，请重试")
                    verified = self.open(path)
                    try:
                        target_info = os.fstat(verified)
                        if not stat.S_ISREG(target_info.st_mode) or target_info.st_nlink == 0:
                            raise InvalidRequest("写入目标不是普通文件")
                        target = self.relative(os.readlink(f"/proc/self/fd/{verified}"))
                    finally:
                        os.close(verified)
                    return self.write(target, content, _depth=_depth + 1)
                if not stat.S_ISREG(info.st_mode):
                    raise InvalidRequest("写入目标不是普通文件")
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o660, dir_fd=parent_fd)
            with os.fdopen(fd, 'wb') as handle:
                os.fchmod(handle.fileno(), 0o660)
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, relative.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            os.fsync(parent_fd)
            return not existed
        finally:
            try:
                if _exists(parent_fd, temp):
                    os.unlink(temp, dir_fd=parent_fd)
            finally:
                os.close(parent_fd)

    def entries(self, path: Path | str):
        fd = self.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            entries = []
            with os.scandir(fd) as iterator:
                for entry in iterator:
                    try:
                        entries.append((entry.name, entry.stat(follow_symlinks=False)))
                    except FileNotFoundError:
                        continue
                    if len(entries) >= 20000:
                        break
            return sorted(entries, key=lambda item: item[0].lower())
        finally:
            os.close(fd)

    def walk(self, base: Path | str, *, limit: int = 20000, include_dirs: bool = False):
        pending = [Path(self.relative(base))]
        visited = 0
        while pending and visited < limit:
            parent = pending.pop()
            try:
                entries = self.entries(parent)
            except OSError:
                continue
            for name, info in entries:
                visited += 1
                if visited > limit:
                    return
                child = parent / name
                if stat.S_ISLNK(info.st_mode):
                    continue
                if stat.S_ISDIR(info.st_mode):
                    if include_dirs:
                        yield child, info
                    pending.append(child)
                elif stat.S_ISREG(info.st_mode):
                    yield child, info


def _exists(fd: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=fd, follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False
