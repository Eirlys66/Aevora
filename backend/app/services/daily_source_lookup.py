"""Local, derived browsing groups and lexical search over already-authorized T0.

No database writes, network requests, embeddings or language models. Keywords
describe browsing groups only; search always tokenizes the original content.
"""
from __future__ import annotations

import json
import logging
import math
import re
import unicodedata
from collections import Counter
from functools import lru_cache
from typing import Any

import jieba

jieba.setLogLevel(logging.WARNING)

MAX_GROUP_MESSAGES = 8
MAX_GROUP_CHARS = 6000
MAX_BRIDGE_MESSAGES = 2
MAX_KEYWORD_INPUT_CHARS = 12000
MAX_SEARCH_CHARS = 12000
MAX_WINDOW_CHARS = 6000
MAX_RETURNED_MESSAGES = 20
_STOP = frozenset("的 了 是 在 和 与 或 就 都 也 还 有 没有 不 一个 一些 这个 那个 这些 那些 "
                  "我 你 他 她 它 我们 你们 他们 自己 现在 之前 以后 今天 昨天 当时 然后 因为 所以 "
                  "如果 但是 不过 什么 为什么 怎么 如何 是否 哪个 哪些 多少 可以 需要 觉得 知道 "
                  "一下 一次 一起 已经 进行 关于 对于 时候 这样 那样 这 那 吗 呢 啊 吧 的话 "
                  "the a an is are was were be been to of in on at for and or it this that "
                  "we you i he she they why how what when please".split())
_BROAD = frozenset("工具 模型 内容 事情 问题 情况 东西 部分 方面 系统 测试 回复 消息 讨论 说明 "
                   "功能 处理 使用 操作 相关 结果 方法 方案 记录 确认 决定 继续".split())
_ACKS = frozenset("好 好的 是的 嗯 嗯嗯 行 可以 等会 等一下 稍等 收到 明白 知道了 对 对的 ok yes".split())
_WORD = re.compile(r"^[\w\u3400-\u9fff]+$", re.UNICODE)
_ENDS = re.compile(r"[。！？!?；;\n]+|(?<=\.)\s+")


@lru_cache(maxsize=1)
def _tokenizer() -> jieba.Tokenizer:
    tokenizer = jieba.Tokenizer()
    for word in ("小花园", "心语卡", "原文索引", "主题摘要", "自动整理"):
        tokenizer.add_word(word)
    return tokenizer


def _normal(text: str) -> str:
    # Per-character normalization also gives clipping an exact original offset
    # map when a character expands (e.g. the ligature ﬃ or casefolded ß).
    return "".join(unicodedata.normalize("NFKC", char).casefold() for char in text)


def _match_span(text: str, terms: set[str], budget: int) -> tuple[int, int] | None:
    normalized = _normal(text)
    positions = [i for i, char in enumerate(text) for _ in _normal(char)]
    matches = sorted((normalized.find(term), term) for term in terms if term in normalized)
    for position, term in matches:
        start, end = positions[position], positions[position + len(term) - 1] + 1
        if end - start <= budget:
            return start, end
    return None


def _words(text: str) -> list[str]:
    return [word for word in _tokenizer().cut(_normal(text), HMM=False)
            if len(word) >= 2 and _WORD.fullmatch(word) and word not in _STOP]


def _ack(text: str) -> bool:
    return len(text) <= 24 and re.sub(r"[\W_]+", "", _normal(text)) in _ACKS


def _neighbors(left: dict, right: dict) -> bool:
    """Never bridge an omitted message, conversation or unknown turn ordering."""
    if left["conversation_id"] != right["conversation_id"]:
        return False
    if left.get("turn_seq") is None or right.get("turn_seq") is None:
        return False
    left_pos = 2 * int(left["turn_seq"]) + (left["role"] == "assistant")
    right_pos = 2 * int(right["turn_seq"]) + (right["role"] == "assistant")
    return right_pos == left_pos + 1


def _keywords(rows: list[dict]) -> list[list[str]]:
    counts = [Counter(word for word in _words(str(row["content"])[:MAX_KEYWORD_INPUT_CHARS])
                      if word not in _BROAD and not word.isdigit()) for row in rows]
    df = Counter(word for count in counts for word in count)
    return [sorted(count, key=lambda word: (
        -(1 + math.log(count[word])) * (1 + math.log((len(rows) + 1) / (df[word] + 1)))
        * (1 + min(len(word), 6) / 6), word,
    ))[:8] if not _ack(str(row["content"])) else [] for row, count in zip(rows, counts)]


def _shared(left: set[str], right: set[str]) -> set[str]:
    common = left & right
    return common if len(common) >= 2 or any(len(word) >= 3 for word in common) else set()


def source_groups(rows: list[dict], *, offset: int, limit: int) -> dict[str, Any]:
    keywords = _keywords(rows)
    groups: list[dict] = []
    start = 0
    while start < len(rows):
        end = start + 1
        common = set(keywords[start])
        chars = len(str(rows[start]["content"]))
        while common and end < len(rows):
            candidate = end
            while (candidate < len(rows) and candidate - end < MAX_BRIDGE_MESSAGES
                   and _ack(str(rows[candidate]["content"]))):
                candidate += 1
            if candidate >= len(rows) or candidate - start + 1 > MAX_GROUP_MESSAGES:
                break
            if not all(_neighbors(rows[i - 1], rows[i]) for i in range(end, candidate + 1)):
                break
            shared = _shared(common, set(keywords[candidate]))
            extra_chars = sum(len(str(row["content"])) for row in rows[end:candidate + 1])
            if not shared or chars + extra_chars > MAX_GROUP_CHARS:
                break
            end = candidate + 1
            common = shared
            chars += extra_chars
        members = rows[start:end]
        roles = list(dict.fromkeys(row["role"] for row in members))
        groups.append({
            "ref": members[0]["ref"],  # compatible first-source shortcut, not a new identity
            "source_refs": [row["ref"] for row in members],
            "conversation_id": members[0]["conversation_id"],
            "role": roles[0] if len(roles) == 1 else "mixed",
            "created_at": members[0]["created_at"],
            "created_at_end": members[-1]["created_at"],
            "keywords": [word for word in keywords[start] if word in common][:5],
            "keywords_truncated": any(len(str(row["content"])) > MAX_KEYWORD_INPUT_CHARS for row in members),
        })
        start = end
    return {"mode": "index", "source_count": len(rows), "total_groups": len(groups),
            "offset": offset, "limit": limit, "has_more": offset + limit < len(groups),
            "next_offset": min(offset + limit, len(groups)),
            "sources": groups[offset:offset + limit],
            "source_lookup": "source_refs 是原始编号列表；传给同一工具读取整组原文。关键词仅用于浏览，不参与原文搜索。"}


def _sentences(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    start = 0
    for match in _ENDS.finditer(text):
        spans.append((start, match.end()))
        start = match.end()
    if start < len(text) or not spans:
        spans.append((start, len(text)))
    return spans


def _bounded_windows(windows: list[dict], sentences: list[dict]) -> list[dict]:
    """Split long overlap chains so pagination can reach every matched message."""
    result: list[dict] = []
    for window in windows:
        start = window["start"]
        size = 0
        message_rows: set[int] = set()
        ranges: list[tuple[int, int]] = []
        for i in range(start, window["end"] + 1):
            item = sentences[i]
            extra = item["end"] - item["start"]
            if i > start and (size + extra > MAX_WINDOW_CHARS
                              or len(message_rows | {item["row"]}) > MAX_RETURNED_MESSAGES):
                ranges.append((start, i - 1))
                start, size, message_rows = i, 0, set()
            size += extra
            message_rows.add(item["row"])
        ranges.append((start, window["end"]))
        for start, end in ranges:
            hits = [i for i in window["hits"] if start <= i <= end]
            if not hits:
                continue
            anchor = max(hits, key=lambda i: sentences[i]["score"])
            result.append({"start": start, "end": end, "hits": hits, "anchor": anchor,
                           "score": sentences[anchor]["score"],
                           "context_truncated": start != window["start"] or end != window["end"]})
    return result


def search_sources(rows: list[dict], query: str, *, context_sentences: int,
                   offset: int, limit: int, max_chars: int) -> dict[str, Any]:
    query_terms = set(_words(query))
    # An exact short literal (e.g. “是的”) is also a valid lookup.
    literal = _normal(query.strip())
    sentences: list[dict] = []
    run = -1
    for row_no, row in enumerate(rows):
        if row_no == 0 or not _neighbors(rows[row_no - 1], row):
            run += 1
        text = str(row["content"])
        for start, end in _sentences(text):
            body = text[start:end]
            terms = set(_words(body))
            sentences.append({"row": row_no, "start": start, "end": end, "run": run,
                              "terms": terms, "literal": literal in _normal(body)})
    df = Counter(term for sentence in sentences for term in query_terms & sentence["terms"])
    candidates: list[dict] = []
    for i, sentence in enumerate(sentences):
        matched = query_terms & sentence["terms"]
        if not matched and not sentence["literal"]:
            continue
        score = sum(1 + math.log((len(sentences) + 1) / (df[term] + 1)) for term in matched)
        score += 2 if sentence["literal"] else 0
        sentence["score"] = score
        start = end = i
        while start > max(0, i - context_sentences) and sentences[start - 1]["run"] == sentence["run"]:
            start -= 1
        while end < min(len(sentences) - 1, i + context_sentences) and sentences[end + 1]["run"] == sentence["run"]:
            end += 1
        if candidates and start <= candidates[-1]["end"] and sentence["run"] == candidates[-1]["run"]:
            previous = candidates[-1]
            previous["end"] = max(previous["end"], end)
            previous["hits"].append(i)
            if score > previous["score"]:
                previous["score"], previous["anchor"] = score, i
        else:
            candidates.append({"start": start, "end": end, "hits": [i],
                               "score": score, "anchor": i, "run": sentence["run"]})
    candidates = _bounded_windows(candidates, sentences)
    candidates.sort(key=lambda item: (-item["score"], item["start"]))
    messages: list[dict] = []
    remaining = min(max_chars, MAX_SEARCH_CHARS)
    consumed = 0
    truncated = False
    budget_limited = False
    for window in candidates[offset:offset + limit]:
        if remaining <= 0 or len(messages) >= MAX_RETURNED_MESSAGES:
            break
        window_chars = sum(sentences[i]["end"] - sentences[i]["start"]
                           for i in range(window["start"], window["end"] + 1))
        window_rows = {sentences[i]["row"] for i in range(window["start"], window["end"] + 1)}
        if ((len(window["hits"]) > 1 and window_chars > remaining)
                or len(messages) + len(window_rows) > MAX_RETURNED_MESSAGES):
            # Do not consume a partly delivered group of hits. next_offset must
            # still point at this window so the next page cannot skip evidence.
            budget_limited = window_chars > remaining
            break
        truncated = truncated or window["context_truncated"]
        # Center oversized windows around their strongest matched sentence.
        anchor = sentences[window["anchor"]]
        anchor_row = anchor["row"]
        budget = min(remaining, MAX_WINDOW_CHARS)
        span_start, span_end = anchor["start"], anchor["end"]
        text = str(rows[anchor_row]["content"])
        if span_end - span_start > budget:
            # Locate a matched term within a long, unpunctuated sentence.
            match_span = _match_span(text[span_start:span_end], query_terms | {literal}, budget)
            if match_span is None:
                budget_limited = True
                break
            position, match_end = match_span
            span_start += max(0, position - (budget - (match_end - position)) // 2)
            span_end = min(anchor["end"], span_start + budget)
            truncated = True
        chosen = {anchor_row: [span_start, span_end]}
        budget -= span_end - span_start
        # Add context nearest the strongest hit first; never turn a clipped
        # snippet into a disjoint substring or silently concatenate speakers.
        blocked_directions: set[int] = set()
        for distance in range(1, max(window["anchor"] - window["start"], window["end"] - window["anchor"]) + 1):
            for direction in (-1, 1):
                if direction in blocked_directions:
                    continue
                i = window["anchor"] + direction * distance
                if not window["start"] <= i <= window["end"]:
                    continue
                item = sentences[i]
                row_no = item["row"]
                size = item["end"] - item["start"]
                if size > budget or (len(chosen) + len(messages) >= MAX_RETURNED_MESSAGES and row_no not in chosen):
                    truncated = True
                    blocked_directions.add(direction)
                    continue
                old = chosen.get(row_no)
                if old is not None and not (item["end"] == old[0] or item["start"] == old[1]):
                    truncated = True
                    blocked_directions.add(direction)
                    continue
                chosen[row_no] = [min(item["start"], old[0]), max(item["end"], old[1])] if old else [item["start"], item["end"]]
                budget -= size
        for row_no, (start, end) in sorted(chosen.items()):
            row = rows[row_no]
            hits = [sentences[i] for i in window["hits"] if sentences[i]["row"] == row_no]
            visible_hits = [{"char_start": max(start, hit["start"]), "char_end": min(end, hit["end"])}
                            for hit in hits if hit["start"] < end and hit["end"] > start]
            content = str(row["content"])[start:end]
            messages.append({
                **{key: row[key] for key in ("ref", "role", "created_at", "conversation_id")},
                "window": offset + consumed + 1, "content": content,
                "attachments": json.loads(row["attachments"]), "char_start": start, "char_end": end,
                "message_chars": len(str(row["content"])),
                "body_truncated": start > 0 or end < len(str(row["content"])),
                "matched_spans": visible_hits,
            })
            remaining -= len(content)
        consumed += 1
    return {"mode": "search", "query": query, "matched": bool(candidates),
            "search_method": "local_lexical", "total_matches": len(candidates),
            "offset": offset, "limit": limit, "has_more": offset + consumed < len(candidates),
            "next_offset": offset + consumed, "returned_windows": consumed,
            "context_truncated": truncated, "budget_exhausted": remaining <= 0 or budget_limited,
            "messages": messages,
            "message": "已按原文词面检索；可用 ref 读取完整消息。" if candidates else "未找到匹配原文，可换关键词重试。"}
