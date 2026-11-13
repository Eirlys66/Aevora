"""产物（Artifact）：工作区里的文件与执行产物登记。

边界（与设计文档一致）：
1. **只登记用户上传**。执行器还没接，``job_id`` 字段为将来预留，当前恒为空；
   ``kind='job_output'`` 目前没有写入路径。
2. 文件本体落在 ``AEVORA_ARTIFACTS_DIR``，**存储路径由服务端生成**：
   ``<artifacts>/<项目名>/<任务 id 或 _unassigned>/<YYYY>/<MM>/<DD>/<产物 id>__<文件名>``。
   客户端只能给文件名，且要过 :func:`app.security.sanitize_filename` 的白名单。
3. 数据库里存 ``storage_path``（绝对路径）只给自己用，任何接口都不外发；
   下载时再 ``realpath`` 校验一次，即使库被改也读不到产物根之外的文件。
4. 先写文件、后写库，写库失败就删文件；写文件中途失败就删临时文件。
   顺序反了会留下"库里说有、磁盘上没有"的记录，比多余文件更难查。

为什么不把文件放进项目工作目录（``projects/<name>``）：
那是将来执行器要读写的目录，产物混进去会被误当成"待处理输入"。
产物目录独立，将来接沙盒时挂载策略也清楚。
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import stat
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO

from ..clock import utcnow, utcnow_iso
from ..config import Settings
from ..db import tx
from ..errors import Conflict, Forbidden, InvalidRequest, NotFound, PayloadTooLarge
from ..events import EventType, append_event
from ..ids import new_id
from ..security import PathSecurityError, resolve_within, sanitize_filename, validate_project_name
from .common import db, load_job, load_project, load_task, require_row, row_to_dict

# 读取分块大小。256 KiB 在 2 核小机上足够快，又能让大小上限在超限时
# 立刻中断，而不是先把整个文件读进内存。
CHUNK_BYTES = 256 * 1024

# 未归属任务的产物放在这个目录下。用下划线开头，与 task id（task_xxx）区分。
_UNASSIGNED = "_unassigned"

_MIME_TOKEN = r"[A-Za-z0-9!#$&^_.+-]{1,64}"
_MIME_RE = re.compile(rf"^{_MIME_TOKEN}/{_MIME_TOKEN}$")


def normalize_content_type(raw: str | None) -> str:
    """只保留 ``type/subtype``。

    浏览器会送 ``text/plain; charset=utf-8`` 之类，参数部分不落库：
    一是没有用处，二是原样回显到响应头里容易被塞进奇怪的东西。
    """
    value = (raw or "").split(";", 1)[0].strip().lower()
    if not value or len(value) > 130 or not _MIME_RE.match(value):
        return "application/octet-stream"
    return value


def _serialize(row: sqlite3.Row) -> dict[str, Any]:
    data = row_to_dict(row) or {}
    # 绝对路径不外发；前端拿 id 走下载接口即可。
    data.pop("storage_path", None)
    data["download_url"] = f"/api/artifacts/{data['id']}/download"
    return data


def _project_dir_name(project: sqlite3.Row) -> str:
    """项目名既是目录名，过一遍白名单（库被手改也不会拼出奇怪路径）。"""
    try:
        return validate_project_name(project["name"])
    except PathSecurityError as exc:  # pragma: no cover - 正常流程不可能走到
        raise Conflict(f"项目名不合法，无法生成产物路径：{project['name']!r}") from exc


def _ensure_scope(
    conn: sqlite3.Connection, project: sqlite3.Row, task_id: str | None, job_id: str | None
) -> tuple[str | None, str | None]:
    """校验任务 / 作业归属，返回规范化后的 (task_id, job_id)。"""
    if task_id:
        task = load_task(conn, task_id)
        if task["project_id"] != project["id"]:
            raise InvalidRequest("任务不属于该项目", detail={"task_id": task_id})

    if job_id:
        if not task_id:
            raise InvalidRequest("指定作业时必须同时指定任务")
        job = load_job(conn, job_id)
        if job["task_id"] != task_id:
            raise InvalidRequest("作业不属于该任务", detail={"job_id": job_id})

    return (task_id or None, job_id or None)


def save_upload(
    settings: Settings,
    project_id: str,
    *,
    stream: BinaryIO,
    filename: str,
    content_type: str | None = None,
    declared_size: int | None = None,
    task_id: str | None = None,
    job_id: str | None = None,
    actor: str | None = None,
    kind: str = "upload",
    lease_token: str | None = None,
) -> dict[str, Any]:
    """把一条上传流写进产物目录并登记。

    ``declared_size`` 来自客户端（Content-Length / UploadFile.size），
    只是"早点拒绝"的提示，**真正的上限在写盘循环里按实际字节数判定**——
    Content-Length 可以撒谎，实际字节数不会。
    """
    if kind not in {"upload", "job_output"}:
        raise InvalidRequest("不支持的产物类型")
    max_bytes = settings.max_upload_bytes

    try:
        safe_name = sanitize_filename(filename)
    except PathSecurityError as exc:
        raise InvalidRequest(str(exc), detail={"filename": filename}) from exc

    if declared_size is not None and declared_size > max_bytes:
        raise PayloadTooLarge(
            f"文件超过上传上限：{declared_size} 字节 > {max_bytes} 字节", max_bytes=max_bytes
        )

    task_id = task_id or None
    job_id = job_id or None

    # 第一段：只读校验，不持有写锁——上传可能很慢，不能一直占着数据库。
    with db(settings) as conn:
        project = load_project(conn, project_id)
        if project["status"] == "archived":
            raise Conflict("项目已归档，不能新增产物")
        task_id, job_id = _ensure_scope(conn, project, task_id, job_id)
        project_dir = _project_dir_name(project)

    artifact_id = new_id("art")
    now: datetime = utcnow()
    scope = task_id or _UNASSIGNED
    rel_dir = f"{scope}/{now:%Y/%m/%d}"
    stored_name = f"{artifact_id}__{safe_name}"
    rel_path = f"{rel_dir}/{stored_name}"

    try:
        # 即使上面每一段都是自己拼的，这里仍按"根内解析"兜底一次。
        target_dir = resolve_within(settings.artifacts_dir, settings.artifacts_dir / project_dir / rel_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        target = resolve_within(settings.artifacts_dir, target_dir / stored_name)
    except PathSecurityError as exc:  # pragma: no cover - 正常流程不可能走到
        raise Forbidden(f"产物路径越界：{exc}") from exc

    # 临时文件以点开头，崩溃后也能一眼认出是残留。
    tmp_path = target_dir / f".{stored_name}.part"
    digest = hashlib.sha256()
    size = 0

    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            while True:
                chunk = stream.read(CHUNK_BYTES)
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:
                    raise PayloadTooLarge(
                        f"文件超过上传上限：已写入 {size} 字节，上限 {max_bytes} 字节",
                        max_bytes=max_bytes,
                    )
                digest.update(chunk)
                handle.write(chunk)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise

    # 第二段：写库。失败就把已落盘的文件删掉，不留孤儿。
    try:
        with db(settings) as conn, tx(conn):
            project = load_project(conn, project_id)
            if project["status"] == "archived":
                raise Conflict("项目已归档，不能新增产物")
            task_id, job_id = _ensure_scope(conn, project, task_id, job_id)
            if kind == "job_output":
                from .jobs import require_lease
                require_lease(conn, job_id, lease_token)

            conn.execute(
                "INSERT INTO artifacts (id, project_id, task_id, job_id, filename, rel_path, "
                "content_type, kind, size_bytes, sha256, storage_path, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    artifact_id,
                    project_id,
                    task_id,
                    job_id,
                    safe_name,
                    rel_path,
                    normalize_content_type(content_type),
                    kind,
                    size,
                    digest.hexdigest(),
                    str(target),
                    utcnow_iso(),
                ),
            )
            append_event(
                conn,
                type_=EventType.ARTIFACT_CREATED,
                project_id=project_id,
                task_id=task_id,
                payload={
                    "artifact_id": artifact_id,
                    "filename": safe_name,
                    "size_bytes": size,
                    "kind": kind,
                    "job_id": job_id,
                },
                actor=actor or settings.owner_id,
            )
            row = require_row(
                conn.execute("SELECT * FROM artifacts WHERE id = ?", (artifact_id,)).fetchone(),
                "产物",
                artifact_id,
            )
            return _serialize(row)
    except BaseException:
        target.unlink(missing_ok=True)
        raise


def register_job_output(
    settings: Settings, project_id: str, task_id: str, job_id: str, source: Path, *, lease_token: str
) -> dict[str, Any]:
    """安全地把项目目录内一个普通文件复制到产物库并登记。"""
    from ..security import PathSecurityError, resolve_within

    try:
        with db(settings) as conn:
            project = load_project(conn, project_id)
            if task_id and load_task(conn, task_id)["project_id"] != project_id:
                raise InvalidRequest("任务不属于该项目")
            if load_job(conn, job_id)["task_id"] != task_id:
                raise InvalidRequest("作业不属于该任务")
            project_root = resolve_within(settings.projects_dir, project["work_root"])
        candidate = resolve_within(project_root, source)
    except PathSecurityError as exc:
        raise Forbidden("作业产物越出项目工作目录") from exc
    if candidate != source.resolve(strict=True) or not candidate.is_file():
        raise Forbidden("作业产物不是项目目录内的普通文件")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(candidate, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise Forbidden("拒绝登记非普通文件")
        if st.st_size > settings.max_upload_bytes:
            raise PayloadTooLarge("单个作业产物超过登记上限", max_bytes=settings.max_upload_bytes)
        # fdopen 让复制循环读取已核实 inode，避免 path 被替换后改读别的文件。
        with os.fdopen(fd, "rb", closefd=False) as stream:
            return save_upload(
                settings,
                project_id,
                stream=stream,
                filename=candidate.name,
                content_type="application/octet-stream",
                declared_size=st.st_size,
                task_id=task_id,
                job_id=job_id,
                actor="worker",
                kind="job_output",
                lease_token=lease_token,
            )
    finally:
        os.close(fd)


def list_artifacts(
    settings: Settings,
    *,
    project_id: str | None = None,
    task_id: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """按项目或任务列产物。两者都给时校验归属，避免跨项目串数据。"""
    if not project_id and not task_id:
        raise InvalidRequest("必须指定 project_id 或 task_id")

    with db(settings) as conn:
        if task_id:
            task = load_task(conn, task_id)
            if project_id and task["project_id"] != project_id:
                raise InvalidRequest("任务不属于该项目", detail={"task_id": task_id})
            project_id = task["project_id"]
        else:
            load_project(conn, project_id)

        limit = max(1, min(int(limit), 500))
        rows = conn.execute(
            "SELECT * FROM artifacts WHERE project_id = ?"
            + (" AND task_id = ?" if task_id else "")
            + " ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (project_id, task_id, limit) if task_id else (project_id, limit),
        ).fetchall()
        return [_serialize(r) for r in rows]


def get_artifact(settings: Settings, artifact_id: str) -> dict[str, Any]:
    with db(settings) as conn:
        row = require_row(
            conn.execute("SELECT * FROM artifacts WHERE id = ?", (artifact_id,)).fetchone(),
            "产物",
            artifact_id,
        )
        return _serialize(row)


def resolve_download(settings: Settings, artifact_id: str) -> tuple[dict[str, Any], Path]:
    """返回 (元数据, 真实路径)。路径每次都重新按产物根校验。"""
    with db(settings) as conn:
        row = require_row(
            conn.execute("SELECT * FROM artifacts WHERE id = ?", (artifact_id,)).fetchone(),
            "产物",
            artifact_id,
        )
        data = _serialize(row)
        stored = str(row["storage_path"])

    try:
        path = resolve_within(settings.artifacts_dir, stored)
    except PathSecurityError as exc:
        # 记录被改成产物根之外 → 拒绝，而不是去读那个文件。
        raise Forbidden(
            "产物路径越出产物根，已拒绝下载",
            detail={"artifact_id": artifact_id},
        ) from exc

    if not path.is_file():
        raise NotFound(
            "产物文件缺失：数据库有记录，磁盘上找不到",
            detail={"artifact_id": artifact_id},
        )
    return data, path
