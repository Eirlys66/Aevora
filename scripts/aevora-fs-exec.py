#!/usr/bin/python3
"""受限执行视图内的文件操作（broker 的 ``fs`` 动作）。

由 ``aevora-exec`` 在挂载隔离之后拉起：人格工作区可写，白名单源码树与附件
视图只读。请求体经 systemd credential 传入，不落在 argv 里。

路径边界不靠「先算路径、再按路径打开」——那中间有一段时间可被换掉父目录。
这里改成：先用**词法**比较选出所属根（工作区／附件视图／白名单条目），随后
从该根的目录描述符开始**逐段下钻**，每段 ``O_NOFOLLOW`` 打开、拿到描述符后
再走下一段。路径字符串只用于第一段，之后内核按描述符定位——父目录被换成外部
链接也带不走，因为链在打开的一瞬间就被 ELOOP 拒掉。

为什么不用 ``openat2(RESOLVE_BENEATH)``：本机沙箱的 seccomp 把它拦成 ENOSYS
（实测 ``Seccomp: 2``），所以这里用等价语义的用户态实现，而不是留一条在该
环境里永远走不通的路径。链接只允许指向根内：绝对目标按根前缀比对，相对目标
不允许 ``..``，层数上限 8。

写入只发生在工作区：临时文件用随机名字 + ``O_EXCL`` 独占创建，写完 fsync 后
在同一父目录内 rename 覆盖，并再次校验字节数。
"""
from __future__ import annotations

import errno
import fcntl
import fnmatch
import hashlib
import io
import json
import os
import re
import secrets
import stat
import sys

WORKSPACE = os.path.realpath(
    os.environ.get("AEVORA_WORKSPACE") or os.environ.get("HOME") or "/")
ATTACH_ROOT = "/mnt/aevora-attachments"
RO_CONF = os.environ.get("AEVORA_RO_CONF", "/etc/aevora/exec-ro-mounts.conf")

MAX_READ_BYTES = 1_600_000
MAX_WRITE_BYTES = 2_000_000
MAX_EDIT_BYTES = 2_000_000
MAX_RESULT_CHARS = 40_000
MAX_GLOB_RESULTS = 500
MAX_GREP_RESULTS = 200
MAX_GREP_FILE_BYTES = 2_000_000
MAX_WALK_FILES = 20_000
MAX_ENTRIES = 500
MAX_PATH_PARTS = 64
MAX_LINK_DEPTH = 8

TEXT_SUFFIXES = frozenset({
    ".txt", ".md", ".markdown", ".py", ".js", ".ts", ".tsx", ".jsx", ".json",
    ".jsonl", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".csv", ".tsv",
    ".html", ".htm", ".css", ".scss", ".sh", ".bash", ".zsh", ".sql", ".go",
    ".rs", ".java", ".kt", ".c", ".h", ".cpp", ".hpp", ".rb", ".php", ".lua",
    ".xml", ".svg", ".log", ".env", ".gitignore", ".dockerfile",
})

#: 遍历时整体跳过的目录：锁目录是执行器自己的，.git 体积与噪声都大。
SKIP_DIRS = frozenset({".aevora"})


class Fail(Exception):
    """请求被拒绝；消息会原样回到模型，必须说清原因、不泄漏内容。"""


def _within(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def ro_roots() -> list[str]:
    roots: list[str] = []
    try:
        with open(RO_CONF, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                roots.append(os.path.realpath(line))
    except OSError:
        # 配置缺失等于没有只读源码区：宁可全拒，也不放开。
        pass
    return roots


def locate(raw: str, *, write: bool = False) -> tuple[str, str]:
    """Pick the owning root lexically and return ``(root, relative path)``.

    Paths are normalized but **not** resolved through the filesystem: a symlink
    planted in a parent directory cannot widen the choice of root.
    """
    if not isinstance(raw, str) or not raw.strip():
        raise Fail("路径不能为空")
    text = raw.strip()
    if text.startswith("/"):
        candidate = os.path.normpath(text)
        roots = [WORKSPACE, ATTACH_ROOT, *ro_roots()]
        allowed = [root for root in roots if _within(candidate, root)]
        if not allowed:
            if write:
                if any(_within(candidate, root) for root in [ATTACH_ROOT, *ro_roots()]):
                    raise Fail("该路径只读（源码或附件视图），不能写入")
                raise Fail("写入路径超出执行环境范围，已拒绝")
            raise Fail("路径超出执行环境范围，已拒绝")
        root = max(allowed, key=len)
        relative = os.path.relpath(candidate, root)
    else:
        root = WORKSPACE
        relative = os.path.normpath(text)
    if write and root != WORKSPACE:
        raise Fail("该路径只读（源码或附件视图），不能写入")
    return root, relative


def escape_error(exc: OSError) -> Fail:
    """内核说"越界"时给模型一句人话，别把 errno 原文抛回去。"""
    if exc.errno in (errno.EXDEV, errno.ELOOP):
        return Fail("路径超出执行环境范围，已拒绝")
    if exc.errno == errno.ENOTDIR:
        return Fail("不是目录")
    return Fail("无法访问：%s" % exc.strerror)


def root_fd(root: str) -> int:
    """Open the anchor itself without following a symlink at the last component."""
    try:
        return os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        raise Fail("文件不存在") from None
    except OSError as exc:
        raise Fail("执行视图不可用：%s" % exc.strerror) from None


def _parts(relative: str) -> list[str]:
    return [part for part in relative.split("/") if part not in ("", ".")]


def _expand_link(root: str, walked: list[str], target: str) -> list[str]:
    """Turn a symlink target into path components that are still inside ``root``."""
    if target.startswith("/"):
        normalized = os.path.normpath(target)
        if not _within(normalized, root):
            raise Fail("路径超出执行环境范围，已拒绝")
        return _parts(os.path.relpath(normalized, root))
    if any(part == os.pardir for part in target.split("/")):
        # 相对目标里的 .. 需要回到父描述符，这里没有保留祖先链；直接拒绝，
        # 而不是猜一个可能越界的路径。
        raise Fail("链接指向上级目录，已拒绝")
    return walked + _parts(target)


def _resolve(root: str, relative: str, *, want_dir: bool, create: bool = False) -> int:
    """Descend from the root descriptor, one no-follow component at a time."""
    parts = _parts(relative)
    if len(parts) > MAX_PATH_PARTS:
        raise Fail("路径层级过深，已拒绝")
    if not parts:
        # 白名单里可以把单个文件当作根（README、requirements.txt 等）。
        if os.path.isdir(root):
            return root_fd(root)
        if want_dir:
            raise Fail("不是目录")
        try:
            return os.open(root, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            raise Fail("文件不存在") from None
        except OSError as exc:
            raise escape_error(exc) from None
    fd = root_fd(root)
    depth = 0
    index = 0
    try:
        while index < len(parts):
            part = parts[index]
            if part == os.pardir:
                raise Fail("路径超出执行环境范围，已拒绝")
            last = index == len(parts) - 1
            want = want_dir or not last
            flags = os.O_RDONLY | os.O_NOFOLLOW | (os.O_DIRECTORY if want else 0)
            try:
                nxt = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise Fail("文件不存在") from None
                try:
                    os.mkdir(part, 0o770, dir_fd=fd)
                except FileExistsError:
                    pass        # 竞态：别人刚建好，交给下面的安全打开判定
                # 这里必须同样 O_NOFOLLOW。mkdir 与 open 之间目录可能被换成指向
                # 外部的链接（父目录组可写就够了），跟随一次就等于把后续所有相对
                # 路径操作搬到了根外——新建目录是最容易漏的一处。
                try:
                    nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                  dir_fd=fd)
                except OSError as exc:
                    raise escape_error(exc) from None
                # 权限只按描述符改：按名字 chmod 会跟随链接、改到外部目标。
                # umask 会削掉组写位；setgid 在无 CAP_FSETID 的载荷里设不上
                # （EPERM），失败就退回只保证组写位。
                try:
                    os.fchmod(nxt, 0o2770)
                except OSError:
                    try:
                        os.fchmod(nxt, 0o770)
                    except OSError:
                        pass
            except OSError as exc:
                # O_DIRECTORY|O_NOFOLLOW 撞上链接时内核回 ENOTDIR 而不是 ELOOP，
                # 所以两种都要再看一眼"这是不是链接"，否则会把链接误报成普通文件。
                if exc.errno not in (errno.ELOOP, errno.ENOTDIR):
                    raise escape_error(exc) from None
                try:
                    info = os.stat(part, dir_fd=fd, follow_symlinks=False)
                except OSError:
                    raise escape_error(exc) from None
                if not stat.S_ISLNK(info.st_mode):
                    raise escape_error(exc) from None
                depth += 1
                if depth > MAX_LINK_DEPTH:
                    raise Fail("链接层数过多，已拒绝") from None
                target = os.readlink(part, dir_fd=fd)
                parts = _expand_link(root, parts[:index], target) + parts[index + 1:]
                if len(parts) > MAX_PATH_PARTS:
                    raise Fail("路径层级过深，已拒绝")
                # 链接可能指回上层，统一从根重新下钻；每次下钻仍是逐段不跟随。
                os.close(fd)
                fd = root_fd(root)
                index = 0
                continue
            os.close(fd)
            fd = nxt
            index += 1
        return fd
    except BaseException:
        os.close(fd)
        raise


def open_dir(root: str, relative: str, *, create: bool = False) -> int:
    return _resolve(root, relative, want_dir=True, create=create)


def open_file(root: str, relative: str) -> int:
    return _resolve(root, relative, want_dir=False)


def final_target(root: str, relative: str) -> str:
    """Resolve in-root symlinks at the final component, keep write semantics.

    对 ``alias -> notes/real.txt`` 这种工作区内的显式链接，写入该改的是目标，
    而不是把链接替换成普通文件。链接可以套多层（``a -> b``、``b -> c``），
    必须一直展开到不再是链接：只展开一层会把中间那层链接替换成普通文件，
    真正的目标反而没动，调用方还收到 ok。
    """
    for _ in range(MAX_LINK_DEPTH):
        parent, base = os.path.split(relative)
        try:
            dfd = _resolve(root, parent, want_dir=True, create=False)
        except Fail:
            return relative
        try:
            try:
                info = os.stat(base, dir_fd=dfd, follow_symlinks=False)
            except FileNotFoundError:
                return relative             # 还不存在：它就是最终目标
            if not stat.S_ISLNK(info.st_mode):
                return relative
            target = os.readlink(base, dir_fd=dfd)
        finally:
            os.close(dfd)
        if target.startswith("/"):
            normalized = os.path.normpath(target)
            if not _within(normalized, root):
                raise Fail("路径超出执行环境范围，已拒绝")
            relative = os.path.relpath(normalized, root)
        else:
            if any(part == os.pardir for part in target.split("/")):
                raise Fail("链接指向上级目录，已拒绝")
            relative = os.path.normpath(os.path.join(parent, target))
        if relative in ("", "."):
            raise Fail("链接指向目录，不能当文件写")
    raise Fail("链接层数过多，已拒绝")


def lock_key(root: str, relative: str) -> str:
    """一个文件的所有别名必须落进同一把锁。

    锁键取解析后的真实路径：``alias/doc.txt`` 与 ``real/doc.txt`` 解析后是同
    一串，否则两边各拿一把锁、各读一遍旧内容、各写一遍，最后只剩一次改动。
    这里的 realpath 只用来取锁名，边界安全仍由描述符锚定保证。
    """
    joined = os.path.join(root, relative)
    try:
        return os.path.realpath(joined)
    except OSError:                     # realpath 一般不抛；抛了也不能因此免锁
        return joined


def read_fd(fd: int, limit: int) -> tuple[bytes, bool]:
    """Read at most ``limit`` bytes and report whether the source was longer."""
    chunks: list[bytes] = []
    remaining = limit + 1
    while remaining > 0:
        chunk = os.read(fd, min(65536, remaining))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    data = b"".join(chunks)
    return data[:limit], len(data) > limit


def write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("短写")
        view = view[written:]


def read_regular(root: str, relative: str, limit: int) -> tuple[bytes, bool, int]:
    try:
        fd = open_file(root, relative)
    except IsADirectoryError:
        raise Fail("是目录，不是文件") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise Fail("不是普通文件")
        data, longer = read_fd(fd, limit)
        return data, longer, info.st_size
    finally:
        os.close(fd)


def lock_dir() -> str:
    return os.path.join(WORKSPACE, ".aevora", "locks")


def locked(key: str):
    """同路径写入的文件锁。放在工作区内，才能在多个 transient unit 之间生效。

    只协调本工具的调用；``run_shell`` 里的写入不参与这把锁，跨通道并发仍需
    模型自己避免（文档已写明）。
    """
    directory = lock_dir()
    os.makedirs(directory, exist_ok=True)
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
    fd = os.open(os.path.join(directory, digest + ".lock"),
                 os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def is_text(path: str, data: bytes) -> bool:
    suffix = os.path.splitext(path)[1].lower()
    if suffix:
        return suffix in TEXT_SUFFIXES
    sample = data[:4096]
    if b"\x00" in sample:
        return False
    try:
        sample.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


def commit(root: str, relative: str, key: str, data: bytes, held=None) -> None:
    """Replace ``relative`` atomically, holding the lock across the whole write.

    ``held`` 用于编辑：调用方已经把锁拿到读-改-写全程，这里不能再加一次——
    flock 是「打开描述」级的，同进程再开一次会自己把自己锁死。
    """
    fd = held if held is not None else locked(key)
    try:
        parent, base = os.path.split(relative)
        directory = open_dir(root, parent, create=True)
        try:
            temp = ".aevora-tmp-%s" % secrets.token_hex(8)
            published = False
            handle = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                             | os.O_NOFOLLOW, 0o660, dir_fd=directory)
            try:
                try:
                    write_all(handle, data)
                    # 按描述符改权限，避免临时名被换掉后改到别的 inode 上。
                    try:
                        os.fchmod(handle, 0o660)
                    except OSError:
                        pass
                    os.fsync(handle)
                finally:
                    os.close(handle)
                os.rename(temp, base, src_dir_fd=directory, dst_dir_fd=directory)
                published = True
                os.fsync(directory)
                written = os.stat(base, dir_fd=directory).st_size
                if written != len(data):
                    raise Fail("写入后校验失败：期望 %d 字节，实际 %d"
                               % (len(data), written))
            finally:
                if not published:
                    # 写入/fsync/rename 任一步失败（典型是 ENOSPC）都要清掉本次
                    # 临时文件：原文件保住了，半个正文不该留在工作区里。清理
                    # 本身失败只记录，不能盖住真正的错误。
                    try:
                        os.unlink(temp, dir_fd=directory)
                    except OSError:
                        pass
        finally:
            os.close(directory)
    finally:
        if held is None:
            os.close(fd)


def diff_summary(old: str, new: str, limit: int = 4000) -> str:
    import difflib
    lines = difflib.unified_diff(
        old.splitlines(), new.splitlines(), fromfile="before", tofile="after", lineterm="")
    text = "\n".join(lines)
    return text if len(text) <= limit else text[:limit] + "\n... (差异已截断)"


def op_read_file(req: dict) -> dict:
    root, relative = locate(req.get("path"))
    offset = max(0, int(req.get("offset") or 0))
    limit = max(1, min(int(req.get("limit") or 400), 2000))
    data, longer, total_bytes = read_regular(root, relative, MAX_READ_BYTES)
    path = os.path.join(root, relative)
    if not is_text(path, data):
        raise Fail("不是文本文件；图片请用 view_image")
    lines = data.decode("utf-8", errors="replace").splitlines()
    total = len(lines)
    start = min(offset, total)
    end = min(total, start + limit)
    return {"ok": True, "path": path, "total_lines": total, "offset": start,
            "returned": end - start,
            "content": "\n".join(f"{i + 1}\t{lines[i]}" for i in range(start, end)),
            # 文件本身被读窗口截断时也必须说 truncated，否则模型会以为看得见尾部。
            "truncated": end < total or longer,
            "file_bytes": total_bytes,
            "read_limit_bytes": MAX_READ_BYTES}




def _creation_flock(root: str, relative: str):
    """Acquire shared project-level flock when writing inside WORKSPACE/creations/<creation_id>/."""
    if os.path.realpath(root) != os.path.realpath(WORKSPACE):
        return None
    parts = [seg for seg in relative.replace("\\", "/").split("/") if seg]
    if len(parts) < 2 or parts[0] != "creations" or not re.fullmatch(r"[A-Za-z0-9_-]{4,80}", parts[1]):
        return None
    locks_dir = os.path.join(root, "creations", ".locks")
    os.makedirs(locks_dir, exist_ok=True)
    lock_path = os.path.join(locks_dir, f"{parts[1]}.lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o660)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def _release_creation_flock(fd) -> None:
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def op_write_file(req: dict) -> dict:
    root, relative = locate(req.get("path"), write=True)
    relative = final_target(root, relative)
    content = req.get("content")
    if not isinstance(content, str):
        raise Fail("content 必须是字符串")
    data = content.encode("utf-8")
    if len(data) > MAX_WRITE_BYTES:
        raise Fail(f"内容超过 {MAX_WRITE_BYTES} 字节上限")
    path = os.path.join(root, relative)
    cfd = _creation_flock(root, relative)
    try:
        created = not os.path.exists(path)
        commit(root, relative, lock_key(root, relative), data)
        return {"ok": True, "path": path, "bytes": len(data), "created": created}
    finally:
        _release_creation_flock(cfd)


def op_edit_file(req: dict) -> dict:
    root, relative = locate(req.get("path"), write=True)
    relative = final_target(root, relative)
    old = req.get("old")
    new = req.get("new")
    if not isinstance(old, str) or not old:
        raise Fail("old 不能为空")
    if not isinstance(new, str):
        raise Fail("new 必须是字符串")
    path = os.path.join(root, relative)
    # 锁键也走真实路径：同一文件通过目录别名访问时必须落进同一把锁。
    key = lock_key(root, relative)

    # 单文件编辑要「读—查—改—写」全程持锁：只锁写入时，两个并发编辑会各自
    # 基于旧内容生成新内容，后写的把前一次改动整段覆盖掉，两边还都回 ok。
    cfd = _creation_flock(root, relative)
    try:
        return _op_edit_file_locked(root, relative, old, new, path, key)
    finally:
        _release_creation_flock(cfd)


def _op_edit_file_locked(root: str, relative: str, old: str, new: str, path: str, key: str) -> dict:
    fd = locked(key)
    try:
        data, longer, total_bytes = read_regular(root, relative, MAX_EDIT_BYTES)
        if longer or total_bytes > MAX_EDIT_BYTES:
            raise Fail(f"文件超过 {MAX_EDIT_BYTES} 字节上限，不能整体编辑；"
                       "请分段读取后用 write_file 重建，或用 run_shell 处理")
        if not is_text(path, data):
            raise Fail("不是文本文件")
        current = data.decode("utf-8", errors="replace")
        count = current.count(old)
        if count == 0:
            raise Fail("文件里找不到要替换的片段")
        if count > 1:
            raise Fail(f"片段出现 {count} 次，不唯一；请提供更长的上下文")
        updated = current.replace(old, new, 1)
        commit(root, relative, key, updated.encode("utf-8"), held=fd)
        return {"ok": True, "path": path, "diff": diff_summary(current, updated)}
    finally:
        os.close(fd)


def op_list_dir(req: dict) -> dict:
    root, relative = locate(req.get("path") or ".")
    fd = open_dir(root, relative or ".")
    entries = []
    try:
        with os.scandir(fd) as handle:
            for entry in handle:
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                kind = ("link" if stat.S_ISLNK(info.st_mode)
                        else "dir" if stat.S_ISDIR(info.st_mode) else "file")
                entries.append({"name": entry.name, "type": kind,
                                "size": info.st_size if stat.S_ISREG(info.st_mode) else None})
                if len(entries) >= MAX_ENTRIES:
                    break
    finally:
        os.close(fd)
    entries.sort(key=lambda item: (item["type"] != "dir", item["name"]))
    return {"ok": True,
            "path": os.path.join(root, relative) if relative not in ("", ".") else root,
            "entries": entries, "truncated": len(entries) >= MAX_ENTRIES}


def glob_match(parts: list[str], pattern: list[str]) -> bool:
    previous = [True] + [False] * len(parts)
    for component in pattern:
        current = [component == "**" and previous[0]] + [False] * len(parts)
        for index, part in enumerate(parts, 1):
            current[index] = ((previous[index] or current[index - 1])
                              if component == "**"
                              else previous[index - 1] and fnmatch.fnmatchcase(part, component))
        previous = current
    return previous[-1]


def walk_files_at(dfd: int, prefix: tuple[str, ...], out: list[tuple[str, ...]],
                  limit: int) -> None:
    """从已锚定的目录描述符遍历，绝不按字符串路径重新打开。

    ``os.walk`` 的问题是检查完就把锚定丢回字符串：起始目录（或中途某个目录）
    被换成外部链接后，遍历会跟进去，把根外的文件名列出来。这里每个子目录都用
    ``O_NOFOLLOW`` 从父描述符打开，被换成链接只会让它整个被跳过。链接本身不
    跟随，与 list_dir 的口径一致。
    """
    if len(out) >= limit:
        return
    try:
        with os.scandir(dfd) as handle:
            names = sorted(entry.name for entry in handle)
    except OSError:
        return
    for name in names:
        if len(out) >= limit:
            return
        try:
            info = os.stat(name, dir_fd=dfd, follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISLNK(info.st_mode):
            continue
        if stat.S_ISDIR(info.st_mode):
            if name in SKIP_DIRS:
                continue
            try:
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                dir_fd=dfd)
            except OSError:
                continue
            try:
                walk_files_at(child, prefix + (name,), out, limit)
            finally:
                os.close(child)
        elif stat.S_ISREG(info.st_mode):
            out.append(prefix + (name,))


def op_glob(req: dict) -> dict:
    pattern = req.get("pattern")
    if not isinstance(pattern, str) or not pattern:
        raise Fail("pattern 不能为空")
    if os.path.isabs(pattern) or ".." in pattern.split("/"):
        raise Fail("通配模式必须是相对模式")
    root, relative = locate(req.get("path") or ".")
    dfd = open_dir(root, relative or ".")
    try:
        found: list[tuple[str, ...]] = []
        walk_files_at(dfd, (), found, MAX_WALK_FILES)
    finally:
        os.close(dfd)
    wanted = pattern.split("/")
    base = [relative] if relative not in ("", ".") else []
    matches: list[str] = []
    for parts in found:
        if glob_match(list(parts), wanted):
            matches.append(os.path.join(root, *(base + list(parts))))
            if len(matches) >= MAX_GLOB_RESULTS:
                break
    return {"ok": True, "pattern": pattern, "matches": sorted(matches),
            "truncated": len(matches) >= MAX_GLOB_RESULTS}


def op_grep(req: dict) -> dict:
    pattern = req.get("pattern")
    if not isinstance(pattern, str) or not pattern:
        raise Fail("pattern 不能为空")
    try:
        regex = re.compile(pattern, re.IGNORECASE if req.get("ignore_case") else 0)
    except re.error as exc:
        raise Fail(f"正则表达式无效：{exc}") from None
    limit = max(1, min(int(req.get("max_results") or 50), MAX_GREP_RESULTS))
    root, relative = locate(req.get("path") or ".")
    candidate = os.path.join(root, relative)
    # 单文件/链接路径：错误必须抛给调用方，不能像遍历中那样按"跳过"处理，
    # 否则指向外部的链接会变成"搜了但没命中"。
    single = os.path.isfile(candidate) or os.path.islink(candidate)
    if single:
        targets = [relative]
    else:
        dfd = open_dir(root, relative or ".")
        try:
            found: list[tuple[str, ...]] = []
            walk_files_at(dfd, (), found, MAX_WALK_FILES)
        finally:
            os.close(dfd)
        prefix = [relative] if relative not in ("", ".") else []
        targets = ["/".join(prefix + list(parts)) for parts in found]
    hits: list[dict] = []
    for rel_to_root in targets:
        # 每个文件重新从根下钻打开：枚举之后父目录被换掉时这里会失败并跳过，
        # 不会读到根外同名文件。
        try:
            data, _, size = read_regular(root, rel_to_root, MAX_GREP_FILE_BYTES)
        except Fail:
            if single:
                raise
            continue
        except (ValueError, OSError):
            if single:
                raise Fail("路径超出执行环境范围，已拒绝") from None
            continue
        if size > MAX_GREP_FILE_BYTES:
            continue
        path = os.path.join(root, rel_to_root)
        if not is_text(path, data):
            continue
        for number, line in enumerate(data.decode("utf-8", errors="replace").splitlines(), 1):
            if regex.search(line):
                hits.append({"path": path, "line": number, "text": line[:400]})
                if len(hits) >= limit:
                    break
        if len(hits) >= limit:
            break
    return {"ok": True, "pattern": pattern, "hits": hits,
            "truncated": len(hits) >= limit}


def _image_size(data: bytes):
    """无第三方库的尺寸探测：只读文件头，够用即可。"""
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        width, height = int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
        return width, height, "PNG"
    if data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
        width = int.from_bytes(data[6:8], "little")
        height = int.from_bytes(data[8:10], "little")
        return width, height, "GIF"
    if data[:2] == b"BM" and len(data) >= 26:
        width = int.from_bytes(data[18:22], "little", signed=True)
        height = abs(int.from_bytes(data[22:26], "little", signed=True))
        return width, height, "BMP"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return None, None, "WEBP"
    if data[:2] == b"\xff\xd8":
        index = 2
        while index + 9 < len(data):
            if data[index] != 0xFF:
                index += 1
                continue
            marker = data[index + 1]
            if marker in (0xC0, 0xC1, 0xC2, 0xC3):
                height = int.from_bytes(data[index + 5:index + 7], "big")
                width = int.from_bytes(data[index + 7:index + 9], "big")
                return width, height, "JPEG"
            if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                index += 2
                continue
            length = int.from_bytes(data[index + 2:index + 4], "big")
            index += 2 + max(length, 2)
        return None, None, "JPEG"
    return None, None, None


MAX_VIEW_IMAGE_BROKER_JSON_BYTES = 950_000  # Strictly below broker 1 MiB (1,048,576 B) stdout cap
MAX_VIEW_IMAGE_RAW_PASSTHROUGH_BYTES = 680_000  # ~907 KB after Base64 + JSON envelope


def _encode_pil_under_budget(data: bytes, base_res: dict, label: str):
    import base64
    from PIL import Image, ImageOps  # type: ignore

    with Image.open(io.BytesIO(data), formats=["JPEG", "PNG", "WEBP", "GIF"]) as image:
        width, height = image.size
        fmt = image.format
        if width * height > 12_000_000:
            return width, height, fmt, [], "图片像素超过 1200 万上限，仅返回尺寸与格式"
        rgb_base = ImageOps.exif_transpose(image).convert("RGB")
        rgb_base.info.clear()
        for max_side in (1600, 1200, 960, 720, 512):
            candidate = rgb_base.copy()
            candidate.thumbnail((max_side, max_side))
            for quality in (85, 75, 65, 55, 45):
                buf = io.BytesIO()
                candidate.save(buf, format="JPEG", quality=quality)
                b64 = base64.b64encode(buf.getvalue()).decode("ascii")
                probe = {**base_res, "width": width, "height": height, "format": fmt,
                         "_inline_images": [{"label": label, "jpeg_b64": b64}]}
                if len(json.dumps(probe, ensure_ascii=False).encode("utf-8")) <= MAX_VIEW_IMAGE_BROKER_JSON_BYTES:
                    return width, height, fmt, [{"label": label, "jpeg_b64": b64}], "已生成受控视觉缩略图"
        return width, height, fmt, [], "图片压缩后仍超出 broker 传输预算，仅返回尺寸与格式"


def op_view_image(req: dict) -> dict:
    import base64

    root, relative = locate(req.get("path"))
    data, _, total = read_regular(root, relative, 20 * 1024 * 1024)
    path = os.path.join(root, relative)
    base_res = {"ok": True, "path": path, "bytes": total, "width": None, "height": None, "format": None, "note": ""}
    width = height = fmt = None
    inline_images = []
    note = "已读取图片元信息"

    try:
        import PIL  # type: ignore  # noqa: F401
        has_pil = True
    except Exception:
        has_pil = False

    if has_pil:
        try:
            width, height, fmt, inline_images, note = _encode_pil_under_budget(data, base_res, relative)
        except Exception:
            width, height, fmt = _image_size(data)
            note = "无法转码为受控视觉图片，仅返回文件元信息"
    else:
        width, height, fmt = _image_size(data)
        valid_fmt = fmt in ("PNG", "JPEG", "WEBP", "GIF")
        pixels_ok = (width is not None and height is not None and width * height <= 12_000_000)
        if valid_fmt and pixels_ok and len(data) <= MAX_VIEW_IMAGE_RAW_PASSTHROUGH_BYTES:
            raw_b64 = base64.b64encode(data).decode("ascii")
            probe = {**base_res, "width": width, "height": height, "format": fmt,
                     "_inline_images": [{"label": relative, "raw_b64": raw_b64}]}
            if len(json.dumps(probe, ensure_ascii=False).encode("utf-8")) <= MAX_VIEW_IMAGE_BROKER_JSON_BYTES:
                inline_images = [{"label": relative, "raw_b64": raw_b64}]
                note = "已通过无 Pillow 安全原图通道回传，交由后端受控缩放转码"
            else:
                note = "原图编码后超出 broker 传输预算且执行器缺少 Pillow，仅返回元信息"
        elif valid_fmt and pixels_ok:
            note = "当前执行器解释器缺少 Pillow 且原图超过 680 KB 直传上限，仅返回元信息（请在宿主安装 python3-pil）"
        else:
            note = "图片格式不受支持或像素超限，仅返回元信息"

    res = {"ok": True, "path": path, "bytes": total, "width": width,
           "height": height, "format": fmt, "note": note}
    if inline_images:
        res["_inline_images"] = inline_images
        if len(json.dumps(res, ensure_ascii=False).encode("utf-8")) > MAX_VIEW_IMAGE_BROKER_JSON_BYTES:
            res.pop("_inline_images", None)
            res["note"] = "完整响应超出 broker 1 MiB 传输上限，已剥离图片数据仅返回元信息"
    return res

OPERATIONS = {
    "read_file": op_read_file,
    "write_file": op_write_file,
    "edit_file": op_edit_file,
    "list_dir": op_list_dir,
    "glob": op_glob,
    "grep": op_grep,
    "view_image": op_view_image,
}


def read_request() -> dict:
    directory = os.environ.get("CREDENTIALS_DIRECTORY")
    if directory:
        path = os.path.join(directory, "fs")
        if os.path.exists(path):
            with open(path, "rb") as handle:
                return json.loads(handle.read(2 * 1024 * 1024))
    raise Fail("缺少执行请求")


def main() -> int:
    try:
        req = read_request()
        op = req.get("op")
        handler = OPERATIONS.get(op)
        if handler is None:
            raise Fail("未知的文件操作")
        result = handler(req.get("args") or {})
    except Fail as exc:
        result = {"ok": False, "error": str(exc)}
    except (OSError, ValueError) as exc:
        result = {"ok": False, "error": "文件操作未完成：%s" % type(exc).__name__}
    sys.stdout.write(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
