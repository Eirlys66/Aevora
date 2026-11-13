"""只改变本次出站副本；持久化原始工具结果由调用方先完成。"""
from __future__ import annotations

import hashlib
import json

from . import token_count


def fold_old_results(messages, tools, *, start: int, limit: int, image_tokens=1024, eligible_ids=None) -> int:
    if token_count.with_margin(token_count.count_payload_tokens(
            messages, tools, image_tokens=image_tokens)) <= limit * 0.7:
        return 0
    results = [message for message in messages[start:] if message.get("role") == "tool"
               and (eligible_ids is None or message.get("tool_call_id") in eligible_ids)]
    folded = 0
    for message in results[:-5]:
        content = str(message.get("content") or "")
        if "[已折叠，完整结果在数据库]" in content or len(content) <= 300:
            continue
        message["content"] = content[:300] + "\n[已折叠，完整结果在数据库]"
        folded += 1
    return folded


class LoopDetector:
    def __init__(self):
        self.last_call = None
        self.repeats = 0
        self.seen_results = set()
        self.round_new = False
        self.empty_rounds = 0

    def before_call(self, call) -> bool:
        function = call.get("function") or {}
        arguments = function.get("arguments", "{}")
        try:
            arguments = json.dumps(json.loads(arguments), sort_keys=True, ensure_ascii=False)
        except (ValueError, TypeError):
            arguments = str(arguments)
        key = (function.get("name"), arguments)
        self.repeats = self.repeats + 1 if key == self.last_call else 1
        self.last_call = key
        return self.repeats >= 3

    def result(self, content):
        def stable(value):
            if isinstance(value, dict):
                return {key: stable(item) for key, item in value.items() if key not in {
                    "execution_id", "request_id", "call_id", "tool_call_id", "trace_id",
                    "created_at", "updated_at", "timestamp", "duration_ms", "elapsed_seconds"}}
            if isinstance(value, list):
                return [stable(item) for item in value]
            return value
        try:
            normalized = json.dumps(stable(json.loads(content)), sort_keys=True, ensure_ascii=False)
        except (ValueError, TypeError):
            normalized = str(content).strip()
        digest = hashlib.sha256(normalized.encode()).digest()
        if digest not in self.seen_results:
            self.round_new = True
            self.seen_results.add(digest)

    def end_round(self) -> bool:
        self.empty_rounds = 0 if self.round_new else self.empty_rounds + 1
        self.round_new = False
        return self.empty_rounds >= 3


def complete_pairs(messages, reason):
    answered = {m.get("tool_call_id") for m in messages if m.get("role") == "tool"}
    missing = []
    for message in messages:
        for call in message.get("tool_calls") or []:
            if call.get("id") not in answered:
                missing.append(call["id"])
                answered.add(call["id"])
    messages.extend({"role": "tool", "tool_call_id": call_id,
                     "content": json.dumps({"ok": False, "error": reason}, ensure_ascii=False)}
                    for call_id in missing)
