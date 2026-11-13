"""ID 生成与摘要工具。"""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:24]}"


def canonical_digest(payload: dict[str, Any]) -> str:
    """对提案内容做规范化摘要，作为授权绑定的指纹。

    规范化 = 键排序 + 紧凑分隔符 + 固定编码。这样同样的内容在不同进程、
    不同序列化路径下必然得到同一个哈希；内容任何实质变化都会改变哈希。
    """
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()
