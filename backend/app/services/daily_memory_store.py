"""共享 Markdown 存储：安全路径、哈希校验与可恢复的原子写入。"""
from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path
from dataclasses import dataclass

from ..ids import new_id

from ..config import Settings
from ..errors import InvalidRequest, ServiceUnavailable
from ..security import PathSecurityError, resolve_within


def _markdown(title: str, body: str) -> tuple[str, str, str]:
    clean_title = " ".join(str(title).split()).strip()
    clean_body = str(body).strip()
    if not clean_title or len(clean_title) > 200:
        raise InvalidRequest("记忆标题不能为空且不得超过 200 个字符")
    if not clean_body or len(clean_body) > 100_000:
        raise InvalidRequest("记忆正文不能为空且不得超过 100000 个字符")
    text = f"# {clean_title}\n\n{clean_body}\n"
    return clean_title, clean_body, text


def markdown_body(markdown: str, title: str) -> str:
    """Remove exactly our storage envelope; preserve headings authored in body."""
    prefix = f'# {title}\n\n'
    if markdown.startswith(prefix):
        return markdown[len(prefix):].removesuffix('\n')
    return markdown


def _memory_root(settings: Settings) -> Path:
    # Store runtime memory documents below the already-private data directory. The
    # systemd unit grants writes there and the repository ignores it as runtime data.
    return settings.db_path.parent / "memories"


def _resolve_memory_path(root: Path, relative_path: str) -> Path:
    if root.is_symlink():
        raise PathSecurityError("记忆存储根目录不能是符号链接")
    return resolve_within(root, relative_path)


def _atomic_write(root: Path, relative_path: str, text: str, expected_sha256: str) -> None:
    try:
        if root.is_symlink():
            raise PathSecurityError("记忆存储根目录不能是符号链接")
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(root, 0o700)
        target = _resolve_memory_path(root, relative_path)
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        for directory in (target.parent, *target.parent.parents):
            if directory == root.parent:
                break
            if directory == root or root in directory.parents:
                os.chmod(directory, 0o700)
        data = text.encode("utf-8")
        if target.exists():
            if hashlib.sha256(target.read_bytes()).hexdigest() == expected_sha256:
                return
            raise ServiceUnavailable("记忆文件与待写入版本冲突；已保留现场")
        fd, temp_name = tempfile.mkstemp(prefix=".memory.", dir=target.parent)
        temp_path = Path(temp_name)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, target)
            dir_fd = os.open(target.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            temp_path.unlink(missing_ok=True)
            raise
    except PathSecurityError as exc:
        raise ServiceUnavailable("记忆存储路径校验失败") from exc


def _read_revision_file(settings: Settings, row) -> str:
    try:
        path = _resolve_memory_path(_memory_root(settings), row["relative_path"])
        data = path.read_bytes()
    except (OSError, PathSecurityError) as exc:
        raise ServiceUnavailable("记忆正文文件缺失或不可读取；已保留 SQL 现场") from exc
    if hashlib.sha256(data).hexdigest() != row["sha256"]:
        raise ServiceUnavailable("记忆正文校验失败；已保留文件与 SQL 现场")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ServiceUnavailable("记忆正文不是有效 UTF-8；已保留现场") from exc


@dataclass(frozen=True)
class PreparedRevision:
    kind: str
    persona_id: str
    entity_id: str
    revision_id: str
    relative_path: str
    sha256: str


def prepare_revision(settings: Settings, persona_id: str, kind: str,
                     title: str, body: str, *, entity_id: str | None = None) -> PreparedRevision:
    """Write an unpublished review artifact before taking the DB lock."""
    if kind not in {'t3', 't4'}:
        raise ValueError('unsupported review product')
    _, _, content = _markdown(title, body)
    entity_id, revision_id = entity_id or new_id(kind), new_id(kind+'rev')
    directory = 'self-awareness' if kind=='t3' else 'core-memories'
    relative_path = f'personas/{persona_id}/{directory}/{entity_id}/revisions/{revision_id}.md'
    sha = hashlib.sha256(content.encode('utf-8')).hexdigest()
    _atomic_write(_memory_root(settings),relative_path,content,sha)
    return PreparedRevision(kind,persona_id,entity_id,revision_id,relative_path,sha)
