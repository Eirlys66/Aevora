"""列车读书室已读区间与段内字符级防剧透裁剪代数。

统一维护闭区间段落 ``read_ranges`` 与半开 Unicode 码点 ``read_spans`` 的
解析、归一化、合并、占比计算与单段精确裁剪逻辑。
"""

from __future__ import annotations

import json
from typing import Sequence


def parse_read_ranges(raw: str | None) -> list[list[int]]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return []
    if not isinstance(data, list):
        return []
    cleaned: list[list[int]] = []
    for item in data:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            s, e = int(item[0]), int(item[1])
            if 0 <= s <= e:
                cleaned.append([s, e])
    return _normalize_ranges(cleaned)


def _normalize_ranges(ranges: list[list[int]]) -> list[list[int]]:
    if not ranges:
        return []
    ordered = sorted(ranges, key=lambda pair: (pair[0], pair[1]))
    merged: list[list[int]] = [[ordered[0][0], ordered[0][1]]]
    for start, end in ordered[1:]:
        last = merged[-1]
        if start <= last[1] + 1:
            if end > last[1]:
                last[1] = end
        else:
            merged.append([start, end])
    return merged


def merge_read_ranges(existing: Sequence[Sequence[int]], start_para: int, end_para: int) -> list[list[int]]:
    """合并一段显式已读段落区间 [start_para, end_para]，绝不补齐未读空洞。"""
    if start_para < 0 or end_para < start_para:
        return _normalize_ranges([[int(a), int(b)] for a, b in existing])
    items = [[int(a), int(b)] for a, b in existing if int(a) >= 0 and int(b) >= int(a)]
    items.append([int(start_para), int(end_para)])
    return _normalize_ranges(items)


def compute_read_ratio(ranges: Sequence[Sequence[int]], total_paragraphs: int) -> float:
    if total_paragraphs <= 0 or not ranges:
        return 0.0
    covered = 0
    for start, end in _normalize_ranges([[int(a), int(b)] for a, b in ranges]):
        clamped_s = max(0, min(start, total_paragraphs - 1))
        clamped_e = max(0, min(end, total_paragraphs - 1))
        if clamped_e >= clamped_s:
            covered += clamped_e - clamped_s + 1
    return round(min(1.0, covered / total_paragraphs), 4)


def parse_read_spans(raw: str | None) -> list[list[int]]:
    """解析段内字符级已读区间 ``[[start_para, start_char, end_para, end_char], ...]``（左闭右开，Unicode 码点）。"""
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return []
    if not isinstance(data, list):
        return []
    cleaned: list[list[int]] = []
    for item in data:
        if isinstance(item, (list, tuple)) and len(item) == 4:
            sp, so, ep, eo = int(item[0]), int(item[1]), int(item[2]), int(item[3])
            if sp >= 0 and so >= 0 and ep >= 0 and eo >= 0 and (ep, eo) > (sp, so):
                cleaned.append([sp, so, ep, eo])
    return _normalize_spans(cleaned)


def _normalize_spans(spans: list[list[int]]) -> list[list[int]]:
    if not spans:
        return []
    ordered = sorted(spans, key=lambda s: (s[0], s[1], s[2], s[3]))
    merged: list[list[int]] = [list(ordered[0])]
    for sp, so, ep, eo in ordered[1:]:
        last = merged[-1]
        if (sp, so) <= (last[2], last[3]):
            if (ep, eo) > (last[2], last[3]):
                last[2], last[3] = ep, eo
        else:
            merged.append([sp, so, ep, eo])
    return merged


def merge_read_spans(existing: Sequence[Sequence[int]], extra: Sequence[Sequence[int]]) -> list[list[int]]:
    """有序合并字符级已读区间，绝不填补中间未读空洞。"""
    items: list[list[int]] = []
    for seq in (existing, extra):
        for s in seq:
            if len(s) == 4:
                sp, so, ep, eo = int(s[0]), int(s[1]), int(s[2]), int(s[3])
                if sp >= 0 and so >= 0 and ep >= 0 and eo >= 0 and (ep, eo) > (sp, so):
                    items.append([sp, so, ep, eo])
    return _normalize_spans(items)


def spans_to_para_ranges(spans: Sequence[Sequence[int]]) -> list[list[int]]:
    """从字符级 spans 投影出粗粒度段落区间（仅用于展示兼容与粗查索引）。"""
    out: list[list[int]] = []
    for s in spans:
        if len(s) != 4:
            continue
        sp, _, ep, eo = int(s[0]), int(s[1]), int(s[2]), int(s[3])
        end_p = ep if eo > 0 or ep == sp else max(sp, ep - 1)
        out = merge_read_ranges(out, sp, end_p)
    return out


def clip_text_by_spans(
    para_index: int,
    text: str,
    spans: Sequence[Sequence[int]] | None,
    *,
    cap_pos: tuple[int, int] | None = None,
    unrestricted: bool = False,
) -> tuple[str, int, int, bool]:
    """按字符级已读区间与等待书签上限精确裁剪单段正文。

    返回 ``(clipped_text, start_cp, end_cp, was_truncated)``；
    若本段完全不可读，返回 ``("", 0, 0, True)``。
    """
    length = len(text)
    if cap_pos is not None:
        cap_p, cap_c = cap_pos
        if para_index > cap_p:
            return "", 0, 0, True
        cap_end = min(length, max(0, cap_c)) if para_index == cap_p else length
    else:
        cap_end = length

    if unrestricted:
        return text[:cap_end], 0, cap_end, cap_end < length

    if not spans:
        return "", 0, 0, length > 0

    # 取本段内所有重叠字符区间并合并
    local: list[tuple[int, int]] = []
    for s in spans:
        if len(s) != 4:
            continue
        sp, so, ep, eo = int(s[0]), int(s[1]), int(s[2]), int(s[3])
        if para_index < sp or para_index > ep:
            continue
        ls = max(0, so) if para_index == sp else 0
        le = min(length, eo) if para_index == ep else length
        le = min(le, cap_end)
        if le > ls:
            local.append((ls, le))

    if not local:
        return "", 0, 0, length > 0

    local.sort()
    merged_local: list[tuple[int, int]] = [local[0]]
    for ls, le in local[1:]:
        prev_s, prev_e = merged_local[-1]
        if ls <= prev_e:
            merged_local[-1] = (prev_s, max(prev_e, le))
        else:
            merged_local.append((ls, le))

    if len(merged_local) == 1:
        ls, le = merged_local[0]
        return text[ls:le], ls, le, (ls > 0 or le < length)

    # 非连续段内区间：用省略分隔符保留精确已读片段，绝不泄露中间未读字符
    first_s = merged_local[0][0]
    last_e = merged_local[-1][1]
    joined = " … ".join(text[ls:le] for ls, le in merged_local)
    return joined, first_s, last_e, True


def max_pos_from_spans(spans: Sequence[Sequence[int]]) -> tuple[int, int] | None:
    if not spans:
        return None
    norm = _normalize_spans([[int(x) for x in s] for s in spans if len(s) == 4])
    if not norm:
        return None
    return norm[-1][2], norm[-1][3]
