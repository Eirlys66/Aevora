"""主题摘要文件存储；夜间发布、人工修订与读取共用。"""
from __future__ import annotations

import hashlib

from ..config import Settings
from . import daily_memory_store


def _digest_path(persona_id: str, topic_id: str, revision_id: str) -> str:
    # 路径里带 revision_id：一个产物一个文件，谁写的谁负责，永不覆盖。
    return f"personas/{persona_id}/topic-digests/{topic_id}/revisions/{revision_id}.md"


def _write_digest_file(settings: Settings, relative_path: str, body: str) -> str:
    sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
    daily_memory_store._atomic_write(
        daily_memory_store._memory_root(settings), relative_path, body, sha,
    )
    return sha


def _read_digest_file(settings: Settings, relative_path: str, expected_sha: str) -> str:
    row = {"relative_path": relative_path, "sha256": expected_sha}
    return daily_memory_store._read_revision_file(settings, row)
