"""日常区的 token 近似、请求核账与可持久化校准。估算不是供应商 tokenizer。"""
from __future__ import annotations

import copy
import fcntl
import json
import math
import os
import re
import tempfile
from functools import lru_cache
from pathlib import Path
from threading import RLock
from typing import Any

INITIAL_CJK = 0.6
# 阶段三 5：非中文字符初值 0.3 → 0.22（约 4.5 字符/token 的英文经验值）。
# 校准仍分中文/非中文两组系数各自移动更新，不再共用单一缩放因子。
INITIAL_OTHER = 0.22
SAFETY_FACTOR = 1.1
IMAGE_TOKENS = 1024
_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U000323af]")
_LOCK = RLock()


def calibration_path() -> Path:
    db = os.environ.get("AEVORA_DB_PATH")
    data = Path(db).parent if db else Path(os.environ.get("AEVORA_ROOT", "/opt/Aevora")) / "data"
    return data / "token_calibration.json"


def _state(path: Path) -> dict:
    try:
        value = json.loads(path.read_text())
        a, b = float(value["cjk"]), float(value["other"])
        if not (0.3 <= a <= 1.2 and 0.15 <= b <= 0.6):
            raise ValueError("invalid coefficients")
        return {**value, "cjk": a, "other": b, "samples": max(0, int(value.get("samples", 0)))}
    except (OSError, ValueError, KeyError, TypeError):
        return {"cjk": INITIAL_CJK, "other": INITIAL_OTHER, "samples": 0}


@lru_cache(maxsize=128)
def _estimate(text: str, cjk: float, other: float) -> int:
    n = len(_CJK.findall(text))
    return math.ceil(n * cjk + (len(text) - n) * other)


def estimate_tokens(text: str, *, coefficients: tuple[float, float] | None = None) -> int:
    if coefficients is None:
        state = _state(calibration_path())
        coefficients = state["cjk"], state["other"]
    return _estimate(str(text or ""), *coefficients)


def payload_text(messages: list[dict], tools: list[dict] | None) -> tuple[str, int]:
    parts, images = [], 0
    for message in messages:
        content = message.get("content")
        if isinstance(content, list):
            content = copy.deepcopy(content)
            for block in content:
                if isinstance(block, dict) and block.get("type") == "image_url":
                    images += 1
                    if isinstance(block.get("image_url"), dict):
                        block["image_url"]["url"] = "[media-omitted]"
        if content is not None:
            parts.append(content if isinstance(content, str) else json.dumps(content, ensure_ascii=False))
        parts.append(str(message.get("role") or ""))
        if message.get("tool_calls"):
            parts.append(json.dumps(message["tool_calls"], ensure_ascii=False))
        if message.get("tool_call_id"):
            parts.append(str(message["tool_call_id"]))
    if tools:
        parts.append(json.dumps(tools, ensure_ascii=False))
    return "".join(parts), images


def count_payload_tokens(messages: list[dict], tools: list[dict] | None = None,
                         *, image_tokens: int = IMAGE_TOKENS) -> int:
    text, images = payload_text(messages, tools)
    return estimate_tokens(text) + images * image_tokens


def with_margin(tokens: int) -> int:
    return (tokens * 11 + 9) // 10


def calibrate(messages: list[dict], tools: list[dict] | None, prompt_tokens: int) -> dict | None:
    if isinstance(prompt_tokens, bool) or not isinstance(prompt_tokens, int) or prompt_tokens <= 0:
        return None
    text, images = payload_text(messages, tools)
    if not text:
        return None
    path = calibration_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with _LOCK, (path.parent / ".token_calibration.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = _state(path)
        predicted = _estimate(text, state["cjk"], state["other"]) + images * IMAGE_TOKENS
        observed_text = max(1, prompt_tokens - images * IMAGE_TOKENS)
        predicted_text = max(1, predicted - images * IMAGE_TOKENS)
        cjk_count = len(_CJK.findall(text))
        other_count = len(text) - cjk_count
        denominator = max(1, cjk_count ** 2 + other_count ** 2)
        error = observed_text - predicted_text
        # Normalized moving update: a mostly Chinese sample primarily adjusts
        # its Chinese coefficient instead of forcing the two coefficients to
        # remain in the initial 2:1 ratio forever.
        state.update(cjk=min(1.2, max(0.3, state["cjk"] + 0.1 * error * cjk_count / denominator)),
                     other=min(0.6, max(0.15, state["other"] + 0.1 * error * other_count / denominator)),
                     samples=int(state.get("samples", 0)) + 1,
                     last_estimated=predicted, last_prompt_tokens=prompt_tokens,
                     last_relative_error=(predicted - prompt_tokens) / prompt_tokens)
        fd, name = tempfile.mkstemp(prefix=".token_calibration.", dir=path.parent)
        try:
            with os.fdopen(fd, "w") as handle:
                json.dump(state, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(name, path)
        finally:
            Path(name).unlink(missing_ok=True)
        return state
