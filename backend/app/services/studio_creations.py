"""人格创作工作室基础服务（A2）：持久目录、归属校验、版本快照、单写锁、冲突保护与重启恢复。

核心边界：
- 作品目录复用现有人格持久工作区 ``<exec_root>/<persona_id>/workspace/creations/<creation_id>/``；
  服务端分配不可变 ``creation_id``，改名不迁目录。
- 复用 ``daily_executor`` 安全目录权限机制：在 ``UMask=0077`` 下显式使用 ``fchown`` / ``fchmod``
  确保父目录、作品目录与回写子目录为 ``0o2770``（属 ``aevora-runner`` 组）、回写文件为 ``0o660``，
  禁止放宽全局权限（``o=---``）。
- 候选快照保存在人格创作进程不可写的受保护目录 ``<data_dir>/studio_snapshots/<creation_id>/<version_id>/``，
  复制后对实际快照目录与源目录重新校验摘要，发现复制期间漂移立即中止并清理，不沿用旧摘要。
- 写锁申请在单一 ``BEGIN IMMEDIATE`` 事务内原子条件更新；回写与释放均核验持有者与有效期。
- 全通道写入协调：
  1. ``daily_executor.call("run_shell")`` 持有工作区共享锁 ``_workspace_shell.lock``（``LOCK_SH``）；
  2. ``aevora-fs-exec.py``（``write_file`` / ``edit_file``）持有单作品互斥锁 ``<creation_id>.lock``（``LOCK_EX``）；
  3. ``merge_staged_changes`` 持有两把 ``LOCK_EX``，且在 ``os.rename(ws_dir, backup_dir)`` 将工作目录摘离后
     对 ``backup_dir`` 复核 ``base_sha256``；即使有未协调的独立进程在切换前写入，也立即恢复原目录并将
     Codex 隔离副本保全到冲突快照，绝不丢失双方成果。
- 数据库与文件统一提交边界：快照落盘后，写锁校验 + 版本入库 + ``latest_version_id`` 更新 + 释放锁在
  **同一** ``BEGIN IMMEDIATE`` 事务原子提交；任一步失败则 DB 整体回滚、快照清理、目录恢复原版。
- 持久化回写阶段日志（``<data_dir>/studio_journals/<creation_id>.json``，fsync 落盘）：
  记录 ``prepared -> backed_up -> swapped`` 阶段与目标 ``version_id``；``recover_on_restart``
  按日志与数据库中 ``version_id`` 是否已提交做确定性前滚清理或回滚还原，不依赖目录是否存在猜测状态。
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import grp
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
from typing import Any, Iterator

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, Forbidden, InvalidRequest, NotFound
from ..ids import new_id
from . import daily_executor

VALID_KINDS = frozenset({
    "web", "interactive", "animation", "game", "tool", "ebook", "visualization", "other",
})
VALID_LIFECYCLE = frozenset({"active", "paused", "archived"})
VALID_SOURCE_KINDS = frozenset({"self", "codex", "rollback"})

MAX_SNAPSHOT_BYTES = 50 * 1024 * 1024  # 50 MiB per package
MAX_SNAPSHOT_FILES = 2000
MAX_READ_FILE_BYTES = 512 * 1024
SHARED_DIR_MODE = 0o2770
SHARED_FILE_MODE = 0o660
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,80}$")


def _iso_after(seconds: int) -> str:
    return (
        (datetime.now(timezone.utc) + timedelta(seconds=seconds))
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _valid_id(value: str, label: str) -> str:
    if not isinstance(value, str) or not _ID_RE.match(value):
        raise InvalidRequest(f"不合法的 {label}")
    return value


def _validate_rel_path(rel_path: str) -> str:
    if not isinstance(rel_path, str):
        raise InvalidRequest("相对路径必须是字符串")
    cleaned = rel_path.strip().replace("\\", "/")
    if not cleaned or cleaned.startswith("/") or "\x00" in cleaned:
        raise InvalidRequest("路径不允许绝对路径、空值或空字符")
    parts = [p for p in cleaned.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        raise InvalidRequest("路径不允许包含 . 或 .. 越界片段")
    return "/".join(parts)


def _runner_gid() -> int | None:
    try:
        gid = grp.getgrnam(daily_executor.RUNNER_USER).gr_gid
        if gid in os.getgroups() or os.getegid() == gid or os.geteuid() == 0:
            return gid
    except KeyError:
        pass
    return None


def _ensure_shared_dir(path: Path, mode: int = SHARED_DIR_MODE) -> Path:
    """Create directory via descriptor-safe open_directory and set runner group + mode (immune to umask 0077)."""
    gid = _runner_gid()
    fd = daily_executor.open_directory(path, create=True)
    try:
        st = os.fstat(fd)
        if st.st_uid == os.getuid():
            if gid is not None:
                os.fchown(fd, -1, gid)
            os.fchmod(fd, mode)
    finally:
        os.close(fd)
    return path


def _apply_shared_file_perms(path: Path) -> None:
    """Ensure written-back file is group-rw (0o660) for aevora-runner and never world-accessible."""
    gid = _runner_gid()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if st.st_uid == os.getuid():
            if gid is not None:
                os.fchown(fd, -1, gid)
            os.fchmod(fd, SHARED_FILE_MODE)
    finally:
        os.close(fd)


def _open_shared_lockfile(lock_path: Path) -> int:
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, SHARED_FILE_MODE)
    try:
        st = os.fstat(fd)
        if st.st_uid == os.getuid():
            gid = _runner_gid()
            if gid is not None:
                os.fchown(fd, -1, gid)
            os.fchmod(fd, SHARED_FILE_MODE)
        return fd
    except Exception:
        os.close(fd)
        raise


def creation_workspace_dir(persona_id: str, creation_id: str) -> Path:
    """Return ``<exec_root>/<persona_id>/workspace/creations/<creation_id>``."""
    ws = daily_executor.workspace_path(persona_id)
    cid = _valid_id(creation_id, "creation_id")
    return ws / "creations" / cid


def creation_rel_workspace_path(creation_id: str) -> str:
    cid = _valid_id(creation_id, "creation_id")
    return f"creations/{cid}"


def snapshots_root(settings: Settings) -> Path:
    """Protected snapshot storage outside persona workspace (unwritable by persona exec)."""
    return settings.db_path.parent / "studio_snapshots"


def journals_root(settings: Settings) -> Path:
    """Durable writeback stage journals outside persona workspace."""
    return settings.db_path.parent / "studio_journals"


def _journal_path(settings: Settings, creation_id: str) -> Path:
    return journals_root(settings) / f"{_valid_id(creation_id, 'creation_id')}.json"


def has_unrecovered_journal(settings: Settings, creation_id: str) -> bool:
    return _journal_path(settings, creation_id).exists()



_EXECUTOR_READONLY_TOOLS = frozenset({
    "read_file", "list_dir", "search_files", "glob_files", "view_image", "host_inspect",
})


def _preserved_scenes_root(settings: Settings) -> Path:
    root = settings.db_path.parent / "studio_recovery_preserved"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _preserve_unrecovered_scene(settings: Settings, persona_id: str, creation_id: str) -> None:
    """Best-effort read-only preservation of an unrecovered creation workspace inside API-private storage."""
    try:
        src_dir = creation_workspace_dir(persona_id, creation_id)
        if not src_dir.is_dir():
            return
        dest_root = _preserved_scenes_root(settings) / creation_id
        if dest_root.exists():
            return
        shutil.copytree(src_dir, dest_root, symlinks=False)
    except Exception:
        pass


def list_recovery_blocked_creations(settings: Settings, persona_id: str) -> list[dict[str, str]]:
    """Return all creations of ``persona_id`` currently under unrecovered-journal write protection."""
    blocked: list[dict[str, str]] = []
    conn = connect(settings.db_path)
    try:
        try:
            rows = conn.execute(
                "SELECT id, delegation_status FROM studio_creations WHERE persona_id=?",
                (persona_id,),
            ).fetchall()
        except Exception as exc:
            if "no such table" in str(exc).lower():
                return []
            raise
    finally:
        conn.close()
    seen: set[str] = set()
    for row in rows:
        cid = str(row["id"])
        if has_unrecovered_journal(settings, cid) or row["delegation_status"] == "needs_verification":
            seen.add(cid)
            blocked.append({
                "id": cid,
                "rel_path": creation_rel_workspace_path(cid).strip("/"),
            })
    # Also scan orphan journal files on disk in case DB row was not marked yet
    jroot = journals_root(settings)
    if jroot.is_dir():
        for jf in jroot.glob("*.json"):
            cid = jf.stem
            if cid in seen:
                continue
            ws = creation_workspace_dir(persona_id, cid)
            if ws.exists():
                blocked.append({"id": cid, "rel_path": creation_rel_workspace_path(cid).strip("/")})
    return blocked


def assert_executor_write_allowed(
    settings: Settings,
    persona_id: str,
    tool_name: str,
    arguments: dict[str, Any],
) -> None:
    """Enforce persistent needs_verification write protection across write_file/edit_file/run_shell.

    - Read-only tools are always allowed (preserve read-only inspection).
    - Healthy sibling creations remain writable.
    - Never grants the executor access to API DB or journal files.
    """
    if tool_name in _EXECUTOR_READONLY_TOOLS:
        return
    ws_root = daily_executor.workspace_path(persona_id).resolve()

    def _norm_rel_pre(raw_path: Any) -> Path | None:
        if not raw_path or not isinstance(raw_path, str):
            return None
        p = Path(raw_path)
        try:
            return (p if p.is_absolute() else (ws_root / p)).resolve()
        except OSError:
            return None

    from . import studio_controls
    studio_enabled, dis_reason = studio_controls.is_persona_studio_enabled(settings, persona_id)
    if not studio_enabled:
        creations_root = (ws_root / "creations").resolve()
        if tool_name in ("write_file", "edit_file"):
            target_p = _norm_rel_pre(arguments.get("path"))
            if target_p is not None and (target_p == creations_root or creations_root in target_p.parents):
                raise Conflict(
                    studio_controls.format_disabled_message(dis_reason),
                    detail={"code_hint": "persona_studio_disabled", "disabled_reason": dis_reason or "user_paused"},
                )
        elif tool_name == "run_shell":
            cwd_p = _norm_rel_pre(arguments.get("cwd")) if arguments.get("cwd") else None
            if cwd_p is not None and (cwd_p == creations_root or creations_root in cwd_p.parents):
                raise Conflict(
                    studio_controls.format_disabled_message(dis_reason),
                    detail={"code_hint": "persona_studio_disabled", "disabled_reason": dis_reason or "user_paused"},
                )

    blocked = list_recovery_blocked_creations(settings, persona_id)
    if not blocked:
        return

    ws_root = daily_executor.workspace_path(persona_id).resolve()

    def _norm_rel(raw_path: Any) -> Path | None:
        if not raw_path or not isinstance(raw_path, str):
            return None
        p = Path(raw_path)
        try:
            resolved = (p if p.is_absolute() else (ws_root / p)).resolve()
        except OSError:
            return None
        return resolved

    blocked_dirs = [(item["id"], (ws_root / item["rel_path"]).resolve(), item["rel_path"]) for item in blocked]

    if tool_name == "run_shell":
        raw_cwd = arguments.get("cwd")
        cwd_resolved = _norm_rel(raw_cwd) if raw_cwd else ws_root
        cmd_text = str(arguments.get("command") or "")
        for cid, bdir, rel in blocked_dirs:
            # 1. cwd is inside blocked creation dir, or is an ancestor of it (e.g. workspace root / studio/)
            if cwd_resolved is not None:
                if cwd_resolved == bdir or bdir in cwd_resolved.parents or cwd_resolved in bdir.parents:
                    raise Conflict(
                        f"作品 {cid} 存在未恢复的异常现场（待核实），已禁止在相关目录执行 Shell 命令；"
                        "可先只读检查或在明确隔离的其他健康目录内操作，或经人工核实后解除保护",
                        detail={"code_hint": "creation_recovery_blocked", "creation_id": cid},
                    )
            # 2. command explicitly references blocked creation id / rel path or uses parent traversal
            if cid in cmd_text or rel in cmd_text or ".." in cmd_text or "/creations/" in cmd_text:
                raise Conflict(
                    f"作品 {cid} 存在未恢复的异常现场（待核实），已拦截可能触及该现场的 Shell 命令",
                    detail={"code_hint": "creation_recovery_blocked", "creation_id": cid},
                )
        return

    # File write/edit/delete/move/mkdir tools: check every path-like argument
    path_keys = ("path", "target", "dest", "destination", "src", "source", "from_path", "to_path")
    for key in path_keys:
        resolved = _norm_rel(arguments.get(key))
        if resolved is None:
            continue
        for cid, bdir, _rel in blocked_dirs:
            if resolved == bdir or bdir in resolved.parents or resolved in bdir.parents:
                raise Conflict(
                    f"作品 {cid} 存在未恢复的异常现场（待核实），已禁止通过 {tool_name} 修改该目录；"
                    "保留只读访问，其他健康作品不受影响，请先人工核实解除保护",
                    detail={"code_hint": "creation_recovery_blocked", "creation_id": cid},
                )


def _require_no_unrecovered_journal(settings: Settings, creation_id: str) -> None:
    if has_unrecovered_journal(settings, creation_id):
        raise Conflict(
            "该作品存在未核实的异常回写日志，已禁止新的修改与回写以保留现场；请先人工核实并显式解除。",
            detail={"code_hint": "unrecovered_journal_pending_verification", "creation_id": creation_id},
        )


def _write_journal(settings: Settings, creation_id: str, payload: dict[str, Any], *, allow_overwrite: bool = True) -> Path:
    jdir = journals_root(settings)
    jdir.mkdir(parents=True, exist_ok=True)
    jpath = _journal_path(settings, creation_id)
    if not allow_overwrite and jpath.exists():
        raise Conflict(
            "该作品已有未处理的回写日志，拒绝覆盖现场",
            detail={"code_hint": "unrecovered_journal_pending_verification", "creation_id": creation_id},
        )
    tmp = jpath.with_name(f".{jpath.name}.{new_id('jtmp')}")
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, raw)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, jpath)
    return jpath


def _remove_journal(settings: Settings, creation_id: str) -> None:
    try:
        _journal_path(settings, creation_id).unlink(missing_ok=True)
    except OSError:
        pass


def _ensure_locks_dir(persona_id: str) -> Path:
    ws = daily_executor.ensure_persona_workspace(persona_id)
    creations_root = _ensure_shared_dir(ws / "creations", SHARED_DIR_MODE)
    return _ensure_shared_dir(creations_root / ".locks", SHARED_DIR_MODE)


def _ensure_creation_dir(persona_id: str, creation_id: str) -> Path:
    """Ensure persona workspace, creations/, .locks/, and creations/<id>/ with 0o2770 + runner group."""
    ws = daily_executor.ensure_persona_workspace(persona_id)
    creations_root = _ensure_shared_dir(ws / "creations", SHARED_DIR_MODE)
    _ensure_shared_dir(creations_root / ".locks", SHARED_DIR_MODE)
    return _ensure_shared_dir(creations_root / _valid_id(creation_id, "creation_id"), SHARED_DIR_MODE)


@contextmanager
def workspace_shell_lock(persona_id: str) -> Iterator[None]:
    """Shared lock held by ``daily_executor`` while ``run_shell`` executes in a persona workspace.

    Mutually exclusive with ``creation_io_lock`` (which takes ``LOCK_EX`` on the same file).
    """
    locks_dir = _ensure_locks_dir(persona_id)
    fd = _open_shared_lockfile(locks_dir / "_workspace_shell.lock")
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextmanager
def creation_io_lock(persona_id: str, creation_id: str) -> Iterator[None]:
    """Exclusive cross-process advisory locks coordinating both ``run_shell`` and ``aevora-fs-exec.py``."""
    locks_dir = _ensure_locks_dir(persona_id)
    cid = _valid_id(creation_id, "creation_id")
    shell_fd = _open_shared_lockfile(locks_dir / "_workspace_shell.lock")
    try:
        fcntl.flock(shell_fd, fcntl.LOCK_EX)
        try:
            item_fd = _open_shared_lockfile(locks_dir / f"{cid}.lock")
            try:
                fcntl.flock(item_fd, fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(item_fd, fcntl.LOCK_UN)
            finally:
                os.close(item_fd)
        finally:
            fcntl.flock(shell_fd, fcntl.LOCK_UN)
    finally:
        os.close(shell_fd)


def _assert_inside_root(root: Path, candidate: Path) -> Path:
    resolved_root = root.resolve()
    resolved_cand = candidate.resolve()
    try:
        resolved_cand.relative_to(resolved_root)
    except ValueError as exc:
        raise InvalidRequest("路径越界：目标不在作品目录内") from exc
    return resolved_cand


def _walk_safe_files(root: Path) -> list[tuple[str, Path, int]]:
    """Walk regular files under ``root``, strictly rejecting symlinks escaping ``root``."""
    if not root.exists():
        return []
    if root.is_symlink():
        raise InvalidRequest("作品根目录不允许为符号链接")
    resolved_root = root.resolve()
    collected: list[tuple[str, Path, int]] = []
    total_bytes = 0

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        cur_dir = Path(dirpath)
        for dname in list(dirnames):
            dpath = cur_dir / dname
            if dpath.is_symlink():
                raise InvalidRequest(f"作品目录内禁止外部或目录符号链接：{dpath.relative_to(root)}")
        for fname in filenames:
            fpath = cur_dir / fname
            st = os.lstat(fpath)
            if stat.S_ISLNK(st.st_mode):
                target = fpath.resolve()
                try:
                    target.relative_to(resolved_root)
                except ValueError as exc:
                    raise InvalidRequest(f"符号链接越界：{fpath.relative_to(root)}") from exc
                raise InvalidRequest(f"作品目录内禁止符号链接：{fpath.relative_to(root)}")
            if not stat.S_ISREG(st.st_mode):
                continue
            rel = fpath.relative_to(root).as_posix()
            size = int(st.st_size)
            total_bytes += size
            if len(collected) + 1 > MAX_SNAPSHOT_FILES:
                raise InvalidRequest(f"作品文件数量超过上限（{MAX_SNAPSHOT_FILES}）")
            if total_bytes > MAX_SNAPSHOT_BYTES:
                raise InvalidRequest(f"作品总大小超过上限（{MAX_SNAPSHOT_BYTES // (1024 * 1024)} MB）")
            collected.append((rel, fpath, size))

    collected.sort(key=lambda item: item[0])
    return collected


def compute_directory_digest(root: Path) -> tuple[str, int, int, list[tuple[str, Path, int]]]:
    """Compute deterministic SHA-256 over sorted relative paths and file bytes."""
    files = _walk_safe_files(root)
    hasher = hashlib.sha256()
    total_bytes = 0
    for rel, fpath, size in files:
        file_hash = hashlib.sha256(fpath.read_bytes()).hexdigest()
        hasher.update(f"{rel}\x00{size}\x00{file_hash}\n".encode("utf-8"))
        total_bytes += size
    return hasher.hexdigest(), len(files), total_bytes, files


def _serialize_creation(row: Any, *, session_id: str | None = None) -> dict[str, Any]:
    cid = row["id"]
    return {
        "id": cid,
        "persona_id": row["persona_id"],
        "title": row["title"],
        "summary": row["summary"],
        "kind": row["kind"],
        "lifecycle_status": row["lifecycle_status"],
        "delegation_status": row["delegation_status"],
        "entry_path": row["entry_path"],
        "cover_path": row["cover_path"],
        "workspace_rel_path": creation_rel_workspace_path(cid),
        "latest_version_id": row["latest_version_id"],
        "published_version_id": row["published_version_id"],
        "published_at": row["published_at"],
        "write_lock_owner": row["write_lock_owner"],
        "write_lock_expires_at": row["write_lock_expires_at"],
        "session_id": session_id,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "archived_at": row["archived_at"],
    }


def _serialize_version(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "creation_id": row["creation_id"],
        "persona_id": row["persona_id"],
        "version_no": int(row["version_no"]),
        "source_kind": row["source_kind"],
        "snapshot_rel_path": row["snapshot_rel_path"],
        "entry_path": row["entry_path"],
        "content_sha256": row["content_sha256"],
        "file_count": int(row["file_count"]),
        "total_bytes": int(row["total_bytes"]),
        "check_status": row["check_status"],
        "review_status": row["review_status"],
        "review_note": row["review_note"],
        "reviewed_at": row["reviewed_at"],
        "created_at": row["created_at"],
    }


def _require_creation(conn, creation_id: str, *, persona_id: str | None = None) -> Any:
    _valid_id(creation_id, "creation_id")
    row = conn.execute("SELECT * FROM studio_creations WHERE id=?", (creation_id,)).fetchone()
    if row is None:
        raise NotFound(f"作品不存在：{creation_id}")
    if persona_id is not None and row["persona_id"] != persona_id:
        raise Forbidden("无权访问其他人格的作品")
    return row


def _verify_active_write_lock(conn, creation_id: str, owner_token: str, now: str) -> None:
    row = conn.execute(
        "SELECT write_lock_owner, write_lock_expires_at FROM studio_creations WHERE id=?",
        (creation_id,),
    ).fetchone()
    if row is None:
        raise NotFound(f"作品不存在：{creation_id}")
    if row["write_lock_owner"] != owner_token:
        raise Conflict("写锁归属不匹配，拒绝操作", detail={"code_hint": "write_lock_mismatch"})
    if not row["write_lock_expires_at"] or row["write_lock_expires_at"] <= now:
        raise Conflict("写锁已过期，拒绝继续写入", detail={"code_hint": "write_lock_expired"})


def _session_id_for(conn, creation_id: str) -> str | None:
    row = conn.execute("SELECT id FROM studio_sessions WHERE creation_id=?", (creation_id,)).fetchone()
    return str(row["id"]) if row else None


def create_creation(
    settings: Settings,
    persona_id: str,
    *,
    title: str,
    summary: str = "",
    kind: str = "web",
    entry_path: str = "index.html",
) -> dict[str, Any]:
    clean_title = (title or "").strip()
    if not clean_title or len(clean_title) > 120:
        raise InvalidRequest("作品标题不能为空且不超过 120 字")
    clean_summary = (summary or "").strip()
    if len(clean_summary) > 1000:
        raise InvalidRequest("作品介绍不能超过 1000 字")
    if kind not in VALID_KINDS:
        raise InvalidRequest(f"不支持的作品类型：{kind}")
    clean_entry = _validate_rel_path(entry_path or "index.html")

    conn = connect(settings.db_path)
    try:
        persona = conn.execute("SELECT id FROM daily_personas WHERE id=?", (persona_id,)).fetchone()
        if persona is None:
            raise NotFound(f"人格不存在：{persona_id}")
        creation_id = new_id("creation")
        session_id = new_id("csess")
        now = utcnow_iso()
        _ensure_creation_dir(persona_id, creation_id)
        with tx(conn):
            conn.execute(
                "INSERT INTO studio_creations ("
                "id, persona_id, title, summary, kind, lifecycle_status, delegation_status, "
                "entry_path, cover_path, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, 'active', 'idle', ?, '', ?, ?)",
                (creation_id, persona_id, clean_title, clean_summary, kind, clean_entry, now, now),
            )
            conn.execute(
                "INSERT INTO studio_sessions ("
                "id, creation_id, persona_id, active_thread_id, thread_generation, status, created_at, updated_at"
                ") VALUES (?, ?, ?, NULL, 0, 'ready', ?, ?)",
                (session_id, creation_id, persona_id, now, now),
            )
        row = conn.execute("SELECT * FROM studio_creations WHERE id=?", (creation_id,)).fetchone()
        return _serialize_creation(row, session_id=session_id)
    finally:
        conn.close()


def list_creations(
    settings: Settings,
    *,
    persona_id: str | None = None,
    lifecycle_status: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    limit = max(1, min(int(limit), 100))
    offset = max(0, int(offset))
    clauses = []
    params: list[Any] = []
    if persona_id is not None:
        clauses.append("c.persona_id = ?")
        params.append(persona_id)
    if lifecycle_status is not None:
        if lifecycle_status not in VALID_LIFECYCLE:
            raise InvalidRequest(f"不合法的生命周期状态：{lifecycle_status}")
        clauses.append("c.lifecycle_status = ?")
        params.append(lifecycle_status)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    conn = connect(settings.db_path)
    try:
        total = int(conn.execute(f"SELECT COUNT(*) FROM studio_creations c {where}", params).fetchone()[0])
        rows = conn.execute(
            f"SELECT c.*, s.id AS session_id FROM studio_creations c "
            f"LEFT JOIN studio_sessions s ON s.creation_id = c.id "
            f"{where} ORDER BY c.updated_at DESC, c.id DESC LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
        return {
            "creations": [_serialize_creation(r, session_id=r["session_id"]) for r in rows],
            "total": total,
            "limit": limit,
            "offset": offset,
        }
    finally:
        conn.close()


def get_creation(
    settings: Settings,
    creation_id: str,
    *,
    persona_id: str | None = None,
) -> dict[str, Any]:
    conn = connect(settings.db_path)
    try:
        row = _require_creation(conn, creation_id, persona_id=persona_id)
        session_id = _session_id_for(conn, creation_id)
        versions = conn.execute(
            "SELECT * FROM studio_versions WHERE creation_id=? ORDER BY version_no DESC LIMIT 20",
            (creation_id,),
        ).fetchall()
        data = _serialize_creation(row, session_id=session_id)
        data["versions"] = [_serialize_version(v) for v in versions]
        from . import studio_controls
        rework = studio_controls.compute_creation_rework_streak(conn, creation_id)
        data["rework_streak"] = rework["rework_streak"]
        data["rework_warning"] = rework["rework_warning"]
        return data
    finally:
        conn.close()


def update_creation(
    settings: Settings,
    creation_id: str,
    *,
    persona_id: str | None = None,
    title: str | None = None,
    summary: str | None = None,
    kind: str | None = None,
    entry_path: str | None = None,
) -> dict[str, Any]:
    updates: list[str] = []
    params: list[Any] = []
    if title is not None:
        clean_title = title.strip()
        if not clean_title or len(clean_title) > 120:
            raise InvalidRequest("作品标题不能为空且不超过 120 字")
        updates.append("title = ?")
        params.append(clean_title)
    if summary is not None:
        clean_summary = summary.strip()
        if len(clean_summary) > 1000:
            raise InvalidRequest("作品介绍不能超过 1000 字")
        updates.append("summary = ?")
        params.append(clean_summary)
    if kind is not None:
        if kind not in VALID_KINDS:
            raise InvalidRequest(f"不支持的作品类型：{kind}")
        updates.append("kind = ?")
        params.append(kind)
    if entry_path is not None:
        updates.append("entry_path = ?")
        params.append(_validate_rel_path(entry_path))

    conn = connect(settings.db_path)
    try:
        _require_creation(conn, creation_id, persona_id=persona_id)
        if updates:
            now = utcnow_iso()
            updates.append("updated_at = ?")
            params.append(now)
            params.append(creation_id)
            with tx(conn):
                conn.execute(f"UPDATE studio_creations SET {', '.join(updates)} WHERE id = ?", params)
        row = _require_creation(conn, creation_id, persona_id=persona_id)
        return _serialize_creation(row, session_id=_session_id_for(conn, creation_id))
    finally:
        conn.close()


def set_lifecycle_status(
    settings: Settings,
    creation_id: str,
    lifecycle_status: str,
    *,
    persona_id: str | None = None,
) -> dict[str, Any]:
    if lifecycle_status not in VALID_LIFECYCLE:
        raise InvalidRequest(f"不合法的生命周期状态：{lifecycle_status}")
    conn = connect(settings.db_path)
    try:
        _require_creation(conn, creation_id, persona_id=persona_id)
        now = utcnow_iso()
        with tx(conn):
            if lifecycle_status == "archived":
                conn.execute(
                    "UPDATE studio_creations SET lifecycle_status='archived', "
                    "published_version_id=NULL, published_at=NULL, archived_at=?, updated_at=? WHERE id=?",
                    (now, now, creation_id),
                )
            elif lifecycle_status == "active":
                conn.execute(
                    "UPDATE studio_creations SET lifecycle_status='active', "
                    "archived_at=NULL, updated_at=? WHERE id=?",
                    (now, creation_id),
                )
            else:
                conn.execute(
                    "UPDATE studio_creations SET lifecycle_status='paused', updated_at=? WHERE id=?",
                    (now, creation_id),
                )
        row = _require_creation(conn, creation_id, persona_id=persona_id)
        return _serialize_creation(row, session_id=_session_id_for(conn, creation_id))
    finally:
        conn.close()


def list_creation_files(
    settings: Settings,
    creation_id: str,
    *,
    persona_id: str | None = None,
) -> dict[str, Any]:
    conn = connect(settings.db_path)
    try:
        row = _require_creation(conn, creation_id, persona_id=persona_id)
        owner = row["persona_id"]
    finally:
        conn.close()
    root = creation_workspace_dir(owner, creation_id)
    digest, count, total_bytes, files = compute_directory_digest(root)
    return {
        "creation_id": creation_id,
        "workspace_rel_path": creation_rel_workspace_path(creation_id),
        "content_sha256": digest,
        "file_count": count,
        "total_bytes": total_bytes,
        "files": [{"path": rel, "size": size} for rel, _, size in files],
    }


def read_creation_file(
    settings: Settings,
    creation_id: str,
    rel_path: str,
    *,
    persona_id: str | None = None,
) -> dict[str, Any]:
    clean_rel = _validate_rel_path(rel_path)
    conn = connect(settings.db_path)
    try:
        row = _require_creation(conn, creation_id, persona_id=persona_id)
        owner = row["persona_id"]
    finally:
        conn.close()
    root = creation_workspace_dir(owner, creation_id)
    candidate = root / clean_rel
    if candidate.is_symlink():
        raise InvalidRequest("不允许通过符号链接读取文件")
    resolved = _assert_inside_root(root, candidate)
    if not resolved.exists() or not resolved.is_file():
        raise NotFound(f"文件不存在：{clean_rel}")
    size = resolved.stat().st_size
    if size > MAX_READ_FILE_BYTES:
        raise InvalidRequest(f"文件过大（>{MAX_READ_FILE_BYTES} 字节），请分段查看")
    raw = resolved.read_bytes()
    try:
        content = raw.decode("utf-8")
        encoding = "utf-8"
    except UnicodeDecodeError:
        content = ""
        encoding = "binary"
    return {
        "path": clean_rel,
        "size": size,
        "encoding": encoding,
        "content": content,
    }


def acquire_write_lock(
    settings: Settings,
    creation_id: str,
    owner_token: str,
    *,
    persona_id: str | None = None,
    ttl_seconds: int = 1800,
) -> dict[str, Any]:
    """Atomically acquire creation write lock inside a single BEGIN IMMEDIATE transaction."""
    if not owner_token or len(owner_token) > 120:
        raise InvalidRequest("不合法的写锁持有者标识")
    _require_no_unrecovered_journal(settings, creation_id)
    conn = connect(settings.db_path)
    try:
        now = utcnow_iso()
        expires = _iso_after(max(5, int(ttl_seconds)))
        with tx(conn):
            row = _require_creation(conn, creation_id, persona_id=persona_id)
            if row["delegation_status"] == "needs_verification":
                raise Conflict(
                    f"作品 {creation_id} 当前处于待核实保护状态（needs_verification），已禁止获取写锁和修改现场；请先人工核实解除",
                    detail={"code_hint": "creation_recovery_blocked", "creation_id": creation_id},
                )
            cur = conn.execute(
                "UPDATE studio_creations SET write_lock_owner=?, write_lock_expires_at=?, updated_at=? "
                "WHERE id=? AND ("
                "  write_lock_owner IS NULL "
                "  OR write_lock_owner = ? "
                "  OR write_lock_expires_at IS NULL "
                "  OR write_lock_expires_at <= ?"
                ")",
                (owner_token, expires, now, creation_id, owner_token, now),
            )
            if cur.rowcount == 0:
                holder = conn.execute(
                    "SELECT write_lock_owner, write_lock_expires_at FROM studio_creations WHERE id=?",
                    (creation_id,),
                ).fetchone()
                raise Conflict(
                    "当前作品正在被另一个写入任务占用，请稍后再试",
                    detail={
                        "code_hint": "creation_write_locked",
                        "owner": holder["write_lock_owner"] if holder else None,
                        "expires_at": holder["write_lock_expires_at"] if holder else None,
                    },
                )
        return {"creation_id": creation_id, "owner_token": owner_token, "expires_at": expires}
    finally:
        conn.close()


def release_write_lock(
    settings: Settings,
    creation_id: str,
    owner_token: str,
    *,
    persona_id: str | None = None,
) -> bool:
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            _require_creation(conn, creation_id, persona_id=persona_id)
            cur = conn.execute(
                "UPDATE studio_creations SET write_lock_owner=NULL, write_lock_expires_at=NULL, updated_at=? "
                "WHERE id=? AND write_lock_owner=?",
                (utcnow_iso(), creation_id, owner_token),
            )
        return cur.rowcount > 0
    finally:
        conn.close()


def _write_verified_snapshot_files(
    settings: Settings,
    creation_id: str,
    version_id: str,
    src_dir: Path,
    *,
    expected_base_sha256: str | None = None,
) -> tuple[Path, str, str, int, int]:
    """Copy ``src_dir`` into protected ``snap_dir`` and verify no source drift occurred during copy."""
    pre_sha, _, _, files = compute_directory_digest(src_dir)
    if expected_base_sha256 is not None and pre_sha != expected_base_sha256:
        raise Conflict(
            "作品目录在操作期间已被修改，已拒绝覆盖并保留当前内容",
            detail={
                "code_hint": "workspace_conflict",
                "expected_base_sha256": expected_base_sha256,
                "current_sha256": pre_sha,
            },
        )

    rel_snap = f"{creation_id}/{version_id}"
    snap_dir = snapshots_root(settings) / rel_snap
    snap_dir.mkdir(parents=True, exist_ok=False)
    try:
        for rel, src_path, _ in files:
            dst = snap_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_path, dst)

        snap_sha, snap_count, snap_bytes, _ = compute_directory_digest(snap_dir)
        post_src_sha, _, _, _ = compute_directory_digest(src_dir)
        if snap_sha != pre_sha or post_src_sha != pre_sha:
            raise Conflict(
                "快照复制期间源目录发生变更，已中止本次快照并保留原状态",
                detail={
                    "code_hint": "snapshot_source_drift",
                    "pre_sha256": pre_sha,
                    "snapshot_sha256": snap_sha,
                    "post_source_sha256": post_src_sha,
                },
            )
        return snap_dir, rel_snap, snap_sha, snap_count, snap_bytes
    except Exception:
        shutil.rmtree(snap_dir, ignore_errors=True)
        raise


def _insert_version_in_tx(
    conn,
    *,
    version_id: str,
    creation_id: str,
    owner: str,
    source_kind: str,
    rel_snap: str,
    entry_path: str,
    snap_sha: str,
    snap_count: int,
    snap_bytes: int,
    now: str,
) -> dict[str, Any]:
    next_no = int(
        conn.execute(
            "SELECT COALESCE(MAX(version_no), 0) + 1 FROM studio_versions WHERE creation_id=?",
            (creation_id,),
        ).fetchone()[0]
    )
    conn.execute(
        "INSERT INTO studio_versions ("
        "id, creation_id, persona_id, version_no, source_kind, snapshot_rel_path, "
        "entry_path, content_sha256, file_count, total_bytes, check_status, "
        "check_report_json, review_status, review_note, created_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', '{}', 'unreviewed', '', ?)",
        (
            version_id, creation_id, owner, next_no, source_kind, rel_snap,
            entry_path, snap_sha, snap_count, snap_bytes, now,
        ),
    )
    conn.execute(
        "UPDATE studio_creations SET latest_version_id=?, updated_at=? WHERE id=?",
        (version_id, now, creation_id),
    )
    ver_row = conn.execute("SELECT * FROM studio_versions WHERE id=?", (version_id,)).fetchone()
    return _serialize_version(ver_row)


def create_snapshot(
    settings: Settings,
    creation_id: str,
    *,
    persona_id: str | None = None,
    source_kind: str = "self",
    expected_base_sha256: str | None = None,
) -> dict[str, Any]:
    """Copy current workspace into protected immutable snapshot directory & record verified version."""
    if source_kind not in VALID_SOURCE_KINDS:
        raise InvalidRequest(f"不支持的版本来源：{source_kind}")
    conn = connect(settings.db_path)
    try:
        row = _require_creation(conn, creation_id, persona_id=persona_id)
        owner = row["persona_id"]
        entry_path = row["entry_path"]
    finally:
        conn.close()

    with creation_io_lock(owner, creation_id):
        ws_dir = creation_workspace_dir(owner, creation_id)
        version_id = new_id("cver")
        snap_dir, rel_snap, snap_sha, snap_count, snap_bytes = _write_verified_snapshot_files(
            settings, creation_id, version_id, ws_dir, expected_base_sha256=expected_base_sha256
        )
        now = utcnow_iso()
        conn = connect(settings.db_path)
        try:
            with tx(conn):
                _require_creation(conn, creation_id, persona_id=persona_id)
                return _insert_version_in_tx(
                    conn,
                    version_id=version_id,
                    creation_id=creation_id,
                    owner=owner,
                    source_kind=source_kind,
                    rel_snap=rel_snap,
                    entry_path=entry_path,
                    snap_sha=snap_sha,
                    snap_count=snap_count,
                    snap_bytes=snap_bytes,
                    now=now,
                )
        except Exception:
            shutil.rmtree(snap_dir, ignore_errors=True)
            raise
        finally:
            conn.close()


def _populate_shared_tree(dest_root: Path, files: list[tuple[str, Path, int]]) -> None:
    """Populate a sibling directory tree with 0o2770 dirs and 0o660 files (runner-group accessible)."""
    _ensure_shared_dir(dest_root, SHARED_DIR_MODE)
    for rel, src_path, _ in files:
        dst = dest_root / rel
        rel_parts = Path(rel).parts[:-1]
        cur = dest_root
        for part in rel_parts:
            cur = _ensure_shared_dir(cur / part, SHARED_DIR_MODE)
        shutil.copy2(src_path, dst)
        _apply_shared_file_perms(dst)


def _save_conflict_outcome(
    settings: Settings,
    *,
    creation_id: str,
    owner_token: str,
    base_sha256: str,
    current_sha256: str,
    staged_sha256: str,
    staged_count: int,
    staged_bytes: int,
    staged_files: list[tuple[str, Path, int]],
) -> dict[str, Any]:
    """Unified conflict handler: ALWAYS preserves Codex staged files in conflict snapshot & marks conflict."""
    conflict_id = new_id("cconflict")
    rel_conflict = f"{creation_id}/conflicts/{conflict_id}"
    conflict_dir = snapshots_root(settings) / rel_conflict
    conflict_dir.mkdir(parents=True, exist_ok=False)
    try:
        for rel, src_path, _ in staged_files:
            dst = conflict_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_path, dst)
        now = utcnow_iso()
        conn = connect(settings.db_path)
        try:
            with tx(conn):
                _verify_active_write_lock(conn, creation_id, owner_token, now)
                conn.execute(
                    "UPDATE studio_creations SET delegation_status='conflict', "
                    "write_lock_owner=NULL, write_lock_expires_at=NULL, updated_at=? WHERE id=?",
                    (now, creation_id),
                )
        finally:
            conn.close()
    except Exception:
        shutil.rmtree(conflict_dir, ignore_errors=True)
        raise
    return {
        "status": "conflict",
        "base_sha256": base_sha256,
        "current_sha256": current_sha256,
        "staged_sha256": staged_sha256,
        "conflict_snapshot_rel_path": rel_conflict,
        "staged_file_count": staged_count,
        "staged_total_bytes": staged_bytes,
    }


def merge_staged_changes(
    settings: Settings,
    creation_id: str,
    *,
    persona_id: str,
    staged_dir: Path,
    base_sha256: str,
    owner_token: str,
) -> dict[str, Any]:
    """Project-level atomic, journaled, crash-recoverable writeback coordinated across all write channels."""
    with creation_io_lock(persona_id, creation_id):
        _require_no_unrecovered_journal(settings, creation_id)
        now = utcnow_iso()
        conn = connect(settings.db_path)
        try:
            row = _require_creation(conn, creation_id, persona_id=persona_id)
            _verify_active_write_lock(conn, creation_id, owner_token, now)
            entry_path = row["entry_path"]
        finally:
            conn.close()

        ws_dir = _ensure_creation_dir(persona_id, creation_id)
        current_sha, _, _, _ = compute_directory_digest(ws_dir)
        staged_sha, staged_count, staged_bytes, staged_files = compute_directory_digest(staged_dir)

        if current_sha != base_sha256:
            return _save_conflict_outcome(
                settings,
                creation_id=creation_id,
                owner_token=owner_token,
                base_sha256=base_sha256,
                current_sha256=current_sha,
                staged_sha256=staged_sha,
                staged_count=staged_count,
                staged_bytes=staged_bytes,
                staged_files=staged_files,
            )

        creations_root = ws_dir.parent
        swap_id = new_id("swap")
        version_id = new_id("cver")
        new_dir = creations_root / f".merge_new_{creation_id}_{swap_id}"
        backup_dir = creations_root / f".merge_bak_{creation_id}_{swap_id}"
        snap_dir = snapshots_root(settings) / f"{creation_id}/{version_id}"

        journal_data = {
            "creation_id": creation_id,
            "persona_id": persona_id,
            "swap_id": swap_id,
            "version_id": version_id,
            "base_sha256": base_sha256,
            "staged_sha256": staged_sha,
            "ws_dir": str(ws_dir),
            "new_dir": str(new_dir),
            "backup_dir": str(backup_dir),
            "snap_dir": str(snap_dir),
            "stage": "prepared",
            "updated_at": utcnow_iso(),
        }

        swapped = False
        moved_to_backup = False
        snap_written = False
        db_committed = False
        try:
            _populate_shared_tree(new_dir, staged_files)
            built_sha, _, _, _ = compute_directory_digest(new_dir)
            if built_sha != staged_sha:
                raise OSError("回写暂存目录校验不一致，已中止回写")

            _write_journal(settings, creation_id, journal_data, allow_overwrite=False)

            # Detach live workspace atomically FIRST, then verify backup_dir against base_sha256!
            # Even an uncoordinated external writer hitting ws_dir right before os.rename is caught here.
            os.rename(ws_dir, backup_dir)
            moved_to_backup = True
            journal_data["stage"] = "backed_up"
            journal_data["updated_at"] = utcnow_iso()
            _write_journal(settings, creation_id, journal_data)

            backup_sha, _, _, _ = compute_directory_digest(backup_dir)
            if backup_sha != base_sha256:
                # Immediately restore persona's modified/added directory and preserve Codex staged copy!
                os.rename(backup_dir, ws_dir)
                moved_to_backup = False
                shutil.rmtree(new_dir, ignore_errors=True)
                _remove_journal(settings, creation_id)
                return _save_conflict_outcome(
                    settings,
                    creation_id=creation_id,
                    owner_token=owner_token,
                    base_sha256=base_sha256,
                    current_sha256=backup_sha,
                    staged_sha256=staged_sha,
                    staged_count=staged_count,
                    staged_bytes=staged_bytes,
                    staged_files=staged_files,
                )

            os.rename(new_dir, ws_dir)
            swapped = True
            journal_data["stage"] = "swapped"
            journal_data["updated_at"] = utcnow_iso()
            _write_journal(settings, creation_id, journal_data)

            # Write verified snapshot files (NO DB commit yet!)
            snap_dir, rel_snap, snap_sha, snap_count, snap_bytes = _write_verified_snapshot_files(
                settings, creation_id, version_id, ws_dir
            )
            snap_written = True

            # SINGLE atomic DB transaction: verify active lock + insert version + update latest_version_id + release lock!
            now = utcnow_iso()
            conn = connect(settings.db_path)
            try:
                with tx(conn):
                    _require_creation(conn, creation_id, persona_id=persona_id)
                    _verify_active_write_lock(conn, creation_id, owner_token, now)
                    version = _insert_version_in_tx(
                        conn,
                        version_id=version_id,
                        creation_id=creation_id,
                        owner=persona_id,
                        source_kind="codex",
                        rel_snap=rel_snap,
                        entry_path=entry_path,
                        snap_sha=snap_sha,
                        snap_count=snap_count,
                        snap_bytes=snap_bytes,
                        now=now,
                    )
                    conn.execute(
                        "UPDATE studio_creations SET delegation_status='idle', "
                        "write_lock_owner=NULL, write_lock_expires_at=NULL, updated_at=? WHERE id=?",
                        (now, creation_id),
                    )
                db_committed = True
            finally:
                conn.close()

            shutil.rmtree(backup_dir, ignore_errors=True)
            _remove_journal(settings, creation_id)
            return {"status": "merged", "version": version}
        except Exception:
            if not db_committed:
                if snap_written and snap_dir.exists():
                    shutil.rmtree(snap_dir, ignore_errors=True)
                if swapped and ws_dir.exists() and backup_dir.exists():
                    shutil.rmtree(ws_dir, ignore_errors=True)
                if moved_to_backup and backup_dir.exists() and not ws_dir.exists():
                    os.rename(backup_dir, ws_dir)
                if new_dir.exists():
                    shutil.rmtree(new_dir, ignore_errors=True)
                _remove_journal(settings, creation_id)
            raise


def _safe_cleanup_dir(target: Path, expected_parent: Path) -> None:
    """Refuse to remove anything outside ``expected_parent``, or '.', '/', or a symlink."""
    if not str(target) or target == Path(".") or target == Path("/"):
        raise InvalidRequest(f"拒绝清理非法路径：{target}")
    if target.is_symlink():
        raise InvalidRequest(f"拒绝清理符号链接：{target}")
    resolved_parent = expected_parent.resolve()
    resolved_target = target.resolve()
    if resolved_target == resolved_parent:
        raise InvalidRequest(f"拒绝清理父目录本身：{target}")
    try:
        resolved_target.relative_to(resolved_parent)
    except ValueError as exc:
        raise InvalidRequest(f"拒绝清理越界目录：{target}") from exc
    if target.exists():
        shutil.rmtree(target, ignore_errors=True)


def _validate_and_derive_journal(
    settings: Settings, conn, jfile: Path
) -> dict[str, Any] | None:
    """Strictly validate journal JSON, DB ownership, IDs, and derive canonical paths.

    Returns ``None`` on ANY corruption, missing required fields, ID/DB mismatch, or path mismatch
    so caller preserves the scene and performs ZERO destructive cleanup.
    """
    try:
        raw = json.loads(jfile.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None

    cid = raw.get("creation_id")
    pid = raw.get("persona_id")
    swap_id = raw.get("swap_id")
    vid = raw.get("version_id")
    stage = raw.get("stage")

    if not all(isinstance(v, str) and bool(_ID_RE.match(v)) for v in (cid, pid, swap_id, vid)):
        return None
    if stage not in ("prepared", "backed_up", "swapped"):
        return None
    if jfile.stem != cid:
        return None

    row = conn.execute("SELECT id, persona_id FROM studio_creations WHERE id=?", (cid,)).fetchone()
    if row is None or row["persona_id"] != pid:
        return None

    ws_dir = creation_workspace_dir(pid, cid)
    creations_root = ws_dir.parent
    new_dir = creations_root / f".merge_new_{cid}_{swap_id}"
    backup_dir = creations_root / f".merge_bak_{cid}_{swap_id}"
    snap_parent = snapshots_root(settings) / cid
    snap_dir = snap_parent / vid

    derived = {
        "ws_dir": ws_dir,
        "new_dir": new_dir,
        "backup_dir": backup_dir,
        "snap_dir": snap_dir,
    }
    # If journal includes path fields, every single one MUST be a non-empty string matching derived path!
    for key, expected_path in derived.items():
        if key not in raw:
            return None
        val = raw.get(key)
        if not isinstance(val, str) or not val.strip() or Path(val) != expected_path:
            return None

    return {
        "creation_id": cid,
        "persona_id": pid,
        "swap_id": swap_id,
        "version_id": vid,
        "stage": stage,
        "creations_root": creations_root,
        "snap_parent": snap_parent,
        **derived,
    }


def recover_on_restart(settings: Settings) -> dict[str, int]:
    """Deterministic crash recovery using validated journals + live execution & DB state reconciliation."""
    from . import studio_codex

    now = utcnow_iso()
    journals_rolled_back = 0
    journals_completed = 0
    journals_corrupted = 0
    restored_backups = 0
    rolled_back_creations: set[str] = set()
    corrupted_creations: set[str] = set()
    live_turns = studio_codex.active_turn_ids()

    conn = connect(settings.db_path)
    try:
        # 1. Reconcile durable writeback journals with strict validation & derived canonical paths
        jdir = journals_root(settings)
        if jdir.is_dir():
            for jfile in sorted(jdir.glob("*.json")):
                parsed = _validate_and_derive_journal(settings, conn, jfile)
                if parsed is None:
                    # Corrupted, incomplete, or mismatched journal: STOP auto-recovery and preserve scene!
                    journals_corrupted += 1
                    if _ID_RE.match(jfile.stem):
                        exists_row = conn.execute("SELECT id FROM studio_creations WHERE id=?", (jfile.stem,)).fetchone()
                        if exists_row is not None:
                            corrupted_creations.add(jfile.stem)
                    continue

                cid = parsed["creation_id"]
                vid = parsed["version_id"]
                ws_dir: Path = parsed["ws_dir"]
                new_dir: Path = parsed["new_dir"]
                backup_dir: Path = parsed["backup_dir"]
                snap_dir: Path = parsed["snap_dir"]
                creations_root: Path = parsed["creations_root"]
                snap_parent: Path = parsed["snap_parent"]

                committed = bool(
                    conn.execute(
                        "SELECT 1 FROM studio_versions WHERE id=? AND creation_id=?",
                        (vid, cid),
                    ).fetchone()
                )
                if committed:
                    if backup_dir.exists():
                        _safe_cleanup_dir(backup_dir, creations_root)
                    if new_dir.exists():
                        _safe_cleanup_dir(new_dir, creations_root)
                    jfile.unlink(missing_ok=True)
                    journals_completed += 1
                else:
                    if backup_dir.exists() and not backup_dir.is_symlink():
                        if ws_dir.exists():
                            _safe_cleanup_dir(ws_dir, creations_root)
                        os.rename(backup_dir, ws_dir)
                        restored_backups += 1
                    if new_dir.exists():
                        _safe_cleanup_dir(new_dir, creations_root)
                    if snap_dir.exists():
                        _safe_cleanup_dir(snap_dir, snap_parent)
                    jfile.unlink(missing_ok=True)
                    journals_rolled_back += 1
                    rolled_back_creations.add(cid)

        # 2. Fallback check for orphaned backup without journal (only when no corrupted journal exists for cid)
        rows = conn.execute("SELECT id, persona_id FROM studio_creations").fetchall()
        for r in rows:
            cid = r["id"]
            if _journal_path(settings, cid).exists():
                continue  # Preserve scene for any unrecovered/corrupted journal
            ws_dir = creation_workspace_dir(r["persona_id"], cid)
            creations_root = ws_dir.parent
            if creations_root.is_dir():
                if not ws_dir.exists():
                    baks = sorted(creations_root.glob(f".merge_bak_{cid}_*"))
                    if baks and not baks[-1].is_symlink():
                        os.rename(baks[-1], ws_dir)
                        restored_backups += 1
                for leftover in creations_root.glob(f".merge_new_{cid}_*"):
                    _safe_cleanup_dir(leftover, creations_root)

        # 3. Unified task/lock/session/turn state reconciliation (never auto-replays!)
        with tx(conn):
            locks_cleared = 0
            creations_marked = 0
            sessions_marked = 0
            turns_marked = 0

            # 3a-0. Mark creations with unrecovered/corrupted journals as needs_verification (keep scene & journal!)
            for bad_cid in corrupted_creations:
                creations_marked += conn.execute(
                    "UPDATE studio_creations SET delegation_status='needs_verification', updated_at=? "
                    "WHERE id=? AND delegation_status != 'needs_verification'",
                    (now, bad_cid),
                ).rowcount

            # 3a. Clear expired locks unconditionally
            locks_cleared += conn.execute(
                "UPDATE studio_creations SET write_lock_owner=NULL, write_lock_expires_at=NULL, updated_at=? "
                "WHERE write_lock_owner IS NOT NULL AND (write_lock_expires_at IS NULL OR write_lock_expires_at <= ?)",
                (now, now),
            ).rowcount

            # 3b. Reconcile any creation with rolled-back journal OR running delegation without a live turn
            running_creations = conn.execute(
                "SELECT id, write_lock_owner, delegation_status FROM studio_creations "
                "WHERE delegation_status='running' OR write_lock_owner IS NOT NULL"
            ).fetchall()
            for crow in running_creations:
                cid = crow["id"]
                owner = str(crow["write_lock_owner"] or "")
                turn_from_owner = owner[len("codex:"):] if owner.startswith("codex:") else ""
                is_live_codex = bool(turn_from_owner and turn_from_owner in live_turns)
                has_live_turn_for_cid = bool(
                    live_turns
                    and conn.execute(
                        f"SELECT 1 FROM studio_turns WHERE creation_id=? AND id IN ({','.join('?' for _ in live_turns)}) LIMIT 1",
                        [cid, *live_turns],
                    ).fetchone()
                )
                if cid in rolled_back_creations or (crow["delegation_status"] == "running" and not has_live_turn_for_cid):
                    if crow["write_lock_owner"] is not None:
                        locks_cleared += conn.execute(
                            "UPDATE studio_creations SET write_lock_owner=NULL, write_lock_expires_at=NULL, updated_at=? "
                            "WHERE id=? AND write_lock_owner IS NOT NULL",
                            (now, cid),
                        ).rowcount
                    creations_marked += conn.execute(
                        "UPDATE studio_creations SET delegation_status='needs_verification', updated_at=? "
                        "WHERE id=? AND delegation_status != 'needs_verification'",
                        (now, cid),
                    ).rowcount
                elif owner.startswith("codex:") and not is_live_codex:
                    locks_cleared += conn.execute(
                        "UPDATE studio_creations SET write_lock_owner=NULL, write_lock_expires_at=NULL, updated_at=? "
                        "WHERE id=? AND write_lock_owner=?",
                        (now, cid, owner),
                    ).rowcount

            # 3c. Reconcile ALL orphaned running sessions (even if creation.delegation_status is already 'idle'!)
            running_sessions = conn.execute(
                "SELECT id, creation_id FROM studio_sessions WHERE status='running'"
            ).fetchall()
            for srow in running_sessions:
                cid = srow["creation_id"]
                has_live = bool(
                    live_turns
                    and conn.execute(
                        f"SELECT 1 FROM studio_turns WHERE creation_id=? AND id IN ({','.join('?' for _ in live_turns)}) LIMIT 1",
                        [cid, *live_turns],
                    ).fetchone()
                )
                if not has_live:
                    sessions_marked += conn.execute(
                        "UPDATE studio_sessions SET status='needs_verification', updated_at=? WHERE id=?",
                        (now, srow["id"]),
                    ).rowcount

            # 3d. Reconcile ALL orphaned running/queued turns without a live in-memory worker!
            orphan_turns = conn.execute(
                "SELECT id, creation_id FROM studio_turns WHERE status IN ('running', 'queued')"
            ).fetchall()
            for trow in orphan_turns:
                if trow["id"] not in live_turns:
                    turns_marked += conn.execute(
                        "UPDATE studio_turns SET status='needs_verification', updated_at=? WHERE id=?",
                        (now, trow["id"]),
                    ).rowcount

        return {
            "locks_cleared": int(locks_cleared),
            "creations_marked_needs_verification": int(creations_marked),
            "sessions_marked_needs_verification": int(sessions_marked),
            "turns_marked_needs_verification": int(turns_marked),
            "restored_backups": restored_backups,
            "journals_rolled_back": journals_rolled_back,
            "journals_completed": journals_completed,
            "journals_corrupted": journals_corrupted,
        }
    finally:
        conn.close()


def resolve_unrecovered_journal(
    settings: Settings,
    creation_id: str,
    *,
    persona_id: str | None = None,
    actor: str = "owner",
    note: str = "",
) -> dict[str, Any]:
    """Explicit verification resolution path: strictly guarded and DB-committed BEFORE journal cleanup."""
    from . import studio_codex

    if actor not in ("owner", "persona"):
        raise InvalidRequest("actor 必须是 owner 或 persona")
    clean_note = (note or "").strip()[:500]

    conn0 = connect(settings.db_path)
    try:
        row0 = _require_creation(conn0, creation_id, persona_id=persona_id)
        owner_pid = row0["persona_id"]
    finally:
        conn0.close()

    with creation_io_lock(owner_pid, creation_id):
        now = utcnow_iso()
        live_turns = studio_codex.active_turn_ids()
        conn = connect(settings.db_path)
        try:
            with tx(conn):
                row = _require_creation(conn, creation_id, persona_id=persona_id)
                had_journal = has_unrecovered_journal(settings, creation_id)

                # Reject if ANY active live delegation / running status / unexpired active write lock exists!
                has_live_turn = bool(
                    live_turns
                    and conn.execute(
                        f"SELECT 1 FROM studio_turns WHERE creation_id=? AND id IN ({','.join('?' for _ in live_turns)}) LIMIT 1",
                        [creation_id, *live_turns],
                    ).fetchone()
                )
                has_active_lock = bool(
                    row["write_lock_owner"]
                    and row["write_lock_expires_at"]
                    and row["write_lock_expires_at"] > now
                )
                if has_live_turn or row["delegation_status"] == "running" or (has_active_lock and row["delegation_status"] != "needs_verification"):
                    raise Conflict(
                        "当前作品存在进行中的活跃委托或有效写锁，禁止执行待核实解除",
                        detail={"code_hint": "creation_delegation_active"},
                    )
                if row["delegation_status"] != "needs_verification" and not had_journal:
                    raise Conflict(
                        "当前作品不处于待核实状态且无异常回写日志，无需解除",
                        detail={"code_hint": "not_pending_recovery_verification"},
                    )

                conn.execute(
                    "UPDATE studio_creations SET delegation_status='idle', write_lock_owner=NULL, "
                    "write_lock_expires_at=NULL, updated_at=? WHERE id=?",
                    (now, creation_id),
                )
                conn.execute(
                    "UPDATE studio_sessions SET status='ready', updated_at=? "
                    "WHERE creation_id=? AND status='needs_verification'",
                    (now, creation_id),
                )
                eid = new_id("cevt")
                conn.execute(
                    "INSERT INTO studio_events "
                    "(id, creation_id, persona_id, turn_id, version_id, event_type, dedupe_key, payload_json, consumed_at, created_at) "
                    "VALUES (?, ?, ?, NULL, NULL, 'creation.recovery_resolved', ?, ?, ?, ?)",
                    (
                        eid,
                        creation_id,
                        owner_pid,
                        f"recovery-resolved:{creation_id}:{eid}",
                        json.dumps({"actor": actor, "note": clean_note, "had_journal": had_journal}, ensure_ascii=False),
                        now,
                        now,
                    ),
                )
            # Only remove preserved journal AFTER the DB transaction has durably committed!
            if had_journal:
                _remove_journal(settings, creation_id)
            fresh = _require_creation(conn, creation_id, persona_id=persona_id)
            return _serialize_creation(fresh, session_id=_session_id_for(conn, creation_id))
        finally:
            conn.close()
