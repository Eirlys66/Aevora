"""列车读书室定位与已读区间引擎。

规范约定：
- 偏移一律采用 Unicode 码点（Python ``len(str)``），与前端 ``utf16ToCodePointOffset``
  / ``codePointToUtf16Offset`` 严格对齐，覆盖中文、代理对表情与组合字符。
- 跨段落引用以 ``\n`` 拼接，左闭右开 ``[start_char_offset, end_char_offset)``。
- 已读范围用有序不重叠的闭区间 ``[start_para, end_para]`` 列表保存，跳章不补齐中间。
"""

from __future__ import annotations

import hashlib
from typing import Any, Sequence

from .reading_spans import (
    compute_read_ratio,
    merge_read_ranges,
    merge_read_spans,
    parse_read_ranges,
    parse_read_spans,
)

from ..errors import InvalidRequest

CONTEXT_WINDOW = 32


def quote_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _paragraph_map(paragraphs: Sequence[dict[str, Any]]) -> dict[int, str]:
    return {int(p["para_index"]): str(p.get("text") or "") for p in paragraphs}


def extract_quote(
    paragraphs: Sequence[dict[str, Any]],
    start_para: int,
    start_off: int,
    end_para: int,
    end_off: int,
) -> tuple[str, str, str, str]:
    """按规范坐标提取 (quote_text, prefix_context, suffix_context, quote_sha256)。"""
    if start_para < 0 or end_para < start_para:
        raise InvalidRequest("划线段落范围不合法")
    if start_off < 0 or end_off < 0:
        raise InvalidRequest("划线字符偏移不能为负数")
    if start_para == end_para and end_off <= start_off:
        raise InvalidRequest("划线结束位置必须晚于开始位置")

    by_idx = _paragraph_map(paragraphs)
    for idx in range(start_para, end_para + 1):
        if idx not in by_idx:
            raise InvalidRequest(f"段落不存在：{idx}")

    start_text = by_idx[start_para]
    end_text = by_idx[end_para]
    if start_off > len(start_text) or end_off > len(end_text):
        raise InvalidRequest("划线字符偏移超出段落长度")

    if start_para == end_para:
        quote = start_text[start_off:end_off]
        prefix = start_text[max(0, start_off - CONTEXT_WINDOW):start_off]
        suffix = start_text[end_off:end_off + CONTEXT_WINDOW]
    else:
        parts = [start_text[start_off:]]
        for idx in range(start_para + 1, end_para):
            parts.append(by_idx[idx])
        parts.append(end_text[:end_off])
        quote = "\n".join(parts)
        prefix = start_text[max(0, start_off - CONTEXT_WINDOW):start_off]
        suffix = end_text[end_off:end_off + CONTEXT_WINDOW]

    if not quote:
        raise InvalidRequest("划线内容不能为空")
    return quote, prefix, suffix, quote_digest(quote)


def _find_all_occurrences(haystack: str, needle: str) -> list[int]:
    if not needle:
        return []
    hits: list[int] = []
    pos = 0
    while True:
        found = haystack.find(needle, pos)
        if found < 0:
            break
        hits.append(found)
        pos = found + 1
    return hits


def _build_full_text_index(paragraphs: Sequence[dict[str, Any]]) -> tuple[str, list[tuple[int, int, int]]]:
    ordered = sorted(paragraphs, key=lambda item: int(item["para_index"]))
    parts: list[str] = []
    spans: list[tuple[int, int, int]] = []
    cursor = 0
    for i, item in enumerate(ordered):
        if i > 0:
            parts.append("\n")
            cursor += 1
        text = str(item.get("text") or "")
        start = cursor
        end = start + len(text)
        parts.append(text)
        spans.append((int(item["para_index"]), start, end))
        cursor = end
    return "".join(parts), spans


def _global_to_local(spans: Sequence[tuple[int, int, int]], pos: int, *, is_end: bool = False) -> tuple[int, int]:
    for para_index, start, end in spans:
        if start <= pos < end:
            return para_index, pos - start
        if is_end and pos == end:
            return para_index, end - start
    for i in range(len(spans) - 1):
        p_idx, s_start, end = spans[i]
        next_idx, next_start, _ = spans[i + 1]
        if end <= pos <= next_start:
            if is_end:
                return p_idx, end - s_start
            return next_idx, 0
    last_idx, last_start, last_end = spans[-1]
    return last_idx, last_end - last_start


def _score_candidate(full_text: str, pos: int, quote: str, prefix: str, suffix: str) -> tuple[int, int]:
    end = pos + len(quote)
    pre_slice = full_text[max(0, pos - len(prefix)):pos] if prefix else ""
    suf_slice = full_text[end:end + len(suffix)] if suffix else ""
    pre_match = 0
    for a, b in zip(reversed(pre_slice), reversed(prefix)):
        if a == b:
            pre_match += 1
        else:
            break
    suf_match = 0
    for a, b in zip(suf_slice, suffix):
        if a == b:
            suf_match += 1
        else:
            break
    return pre_match + suf_match, min(pre_match, suf_match)


def verify_or_relocate_anchor(
    paragraphs: Sequence[dict[str, Any]],
    anchor: dict[str, Any],
) -> dict[str, Any]:
    """核对既有锚点在指定版本段落中的状态（exact|relocated|unmatched）。"""
    quote = str(anchor.get("quote_text") or "")
    prefix = str(anchor.get("prefix_context") or "")
    suffix = str(anchor.get("suffix_context") or "")
    sp = int(anchor["start_para_index"])
    so = int(anchor["start_char_offset"])
    ep = int(anchor["end_para_index"])
    eo = int(anchor["end_char_offset"])
    chapter_index = int(anchor.get("chapter_index", 0))

    if not paragraphs or not quote:
        return {
            "status": "unmatched",
            "chapter_index": chapter_index,
            "start_para_index": sp,
            "start_char_offset": so,
            "end_para_index": ep,
            "end_char_offset": eo,
        }

    try:
        extracted, _, _, _ = extract_quote(paragraphs, sp, so, ep, eo)
        if extracted == quote:
            ch_by_para = {int(p["para_index"]): int(p.get("chapter_index", chapter_index)) for p in paragraphs}
            return {
                "status": "exact",
                "chapter_index": ch_by_para.get(sp, chapter_index),
                "start_para_index": sp,
                "start_char_offset": so,
                "end_para_index": ep,
                "end_char_offset": eo,
            }
    except InvalidRequest:
        pass

    full_text, spans = _build_full_text_index(paragraphs)
    hits = _find_all_occurrences(full_text, quote)
    if not hits:
        return {
            "status": "unmatched",
            "chapter_index": chapter_index,
            "start_para_index": sp,
            "start_char_offset": so,
            "end_para_index": ep,
            "end_char_offset": eo,
        }

    ch_by_para = {int(p["para_index"]): int(p.get("chapter_index", 0)) for p in paragraphs}
    if len(hits) == 1:
        pos = hits[0]
        nsp, nso = _global_to_local(spans, pos, is_end=False)
        nep, neo = _global_to_local(spans, pos + len(quote), is_end=True)
        return {
            "status": "relocated",
            "chapter_index": ch_by_para.get(nsp, chapter_index),
            "start_para_index": nsp,
            "start_char_offset": nso,
            "end_para_index": nep,
            "end_char_offset": neo,
        }

    scored = sorted(
        ((_score_candidate(full_text, pos, quote, prefix, suffix), pos) for pos in hits),
        key=lambda item: item[0],
        reverse=True,
    )
    best_score, best_pos = scored[0]
    second_score = scored[1][0]
    if best_score[0] > 0 and best_score > second_score:
        nsp, nso = _global_to_local(spans, best_pos, is_end=False)
        nep, neo = _global_to_local(spans, best_pos + len(quote), is_end=True)
        return {
            "status": "relocated",
            "chapter_index": ch_by_para.get(nsp, chapter_index),
            "start_para_index": nsp,
            "start_char_offset": nso,
            "end_para_index": nep,
            "end_char_offset": neo,
        }

    return {
        "status": "unmatched",
        "chapter_index": chapter_index,
        "start_para_index": sp,
        "start_char_offset": so,
        "end_para_index": ep,
        "end_char_offset": eo,
    }



def _unique_para_match(
    old_idx: int,
    old_by_idx: dict[int, dict[str, Any]],
    new_by_text: dict[str, list[dict[str, Any]]],
    new_by_idx: dict[int, dict[str, Any]],
) -> dict[str, Any] | None:
    """用旧段落正文（必要时配合前后邻段）在新版中寻找唯一匹配段落；绝不猜测。"""
    old_p = old_by_idx.get(old_idx)
    if not old_p:
        return None
    text = str(old_p.get("text") or "")
    candidates = new_by_text.get(text, [])
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    if not text.strip():
        return None
    old_prev = str(old_by_idx.get(old_idx - 1, {}).get("text") or "")
    old_next = str(old_by_idx.get(old_idx + 1, {}).get("text") or "")
    scored: list[tuple[int, dict[str, Any]]] = []
    for cand in candidates:
        ci = int(cand["para_index"])
        s = 0
        if old_prev and str(new_by_idx.get(ci - 1, {}).get("text") or "") == old_prev:
            s += 1
        if old_next and str(new_by_idx.get(ci + 1, {}).get("text") or "") == old_next:
            s += 1
        scored.append((s, cand))
    scored.sort(key=lambda item: item[0], reverse=True)
    if scored[0][0] > 0 and (len(scored) == 1 or scored[0][0] > scored[1][0]):
        return scored[0][1]
    return None


def _relocate_current_cursor(
    old_by_idx: dict[int, dict[str, Any]],
    new_paras: Sequence[dict[str, Any]],
    new_by_idx: dict[int, dict[str, Any]],
    new_by_text: dict[str, list[dict[str, Any]]],
    progress_row: dict[str, Any],
) -> dict[str, Any]:
    """使用原句与前后文定位当前阅读游标；无法唯一命中则保留原预览并标 unmatched。"""
    old_ch = int(progress_row.get("chapter_index") or 0)
    old_p = int(progress_row.get("para_index") or 0)
    old_off = int(progress_row.get("char_offset") or 0)
    quote_preview = str(progress_row.get("quote_preview") or "")
    prefix_ctx = str(progress_row.get("prefix_context") or "")
    suffix_ctx = str(progress_row.get("suffix_context") or "")

    anchor_status = "unmatched"
    new_ch, new_p, new_off = old_ch, old_p, old_off
    new_quote, new_pre, new_suf = quote_preview, prefix_ctx, suffix_ctx

    def _fill_from_para(target: dict[str, Any], offset: int) -> tuple[int, str, str, str]:
        ttxt = str(target.get("text") or "")
        safe = min(offset, len(ttxt))
        q = ttxt[safe:safe + 48] or ttxt[:48]
        pre = ttxt[max(0, safe - CONTEXT_WINDOW):safe]
        suf = ttxt[safe + len(q):safe + len(q) + CONTEXT_WINDOW]
        return safe, q, pre, suf

    if quote_preview:
        old_end_off = old_off + len(quote_preview)
        old_p_obj = old_by_idx.get(old_p)
        if old_p_obj is not None:
            otxt = str(old_p_obj.get("text") or "")
            old_end_off = min(len(otxt), old_off + len(quote_preview))
            if not prefix_ctx:
                prefix_ctx = otxt[max(0, old_off - CONTEXT_WINDOW):old_off]
            if not suffix_ctx:
                suffix_ctx = otxt[old_end_off:old_end_off + CONTEXT_WINDOW]
            if old_end_off > old_off and otxt[old_off:old_end_off]:
                quote_preview = otxt[old_off:old_end_off]
        res = verify_or_relocate_anchor(
            new_paras,
            {
                "chapter_index": old_ch,
                "start_para_index": old_p,
                "start_char_offset": old_off,
                "end_para_index": old_p,
                "end_char_offset": max(old_off + 1, old_end_off),
                "quote_text": quote_preview,
                "prefix_context": prefix_ctx,
                "suffix_context": suffix_ctx,
            },
        )
        if res["status"] in {"exact", "relocated"}:
            anchor_status = res["status"]
            new_ch, new_p, new_off = int(res["chapter_index"]), int(res["start_para_index"]), int(res["start_char_offset"])
            if new_p in new_by_idx:
                new_off, new_quote, new_pre, new_suf = _fill_from_para(new_by_idx[new_p], new_off)
        else:
            matched = _unique_para_match(old_p, old_by_idx, new_by_text, new_by_idx)
            if matched is not None:
                new_p, new_ch = int(matched["para_index"]), int(matched["chapter_index"])
                new_off, new_quote, new_pre, new_suf = _fill_from_para(matched, old_off)
                anchor_status = "exact" if (new_p == old_p and new_ch == old_ch and new_off == old_off) else "relocated"
    else:
        matched = _unique_para_match(old_p, old_by_idx, new_by_text, new_by_idx)
        if matched is not None:
            new_p, new_ch = int(matched["para_index"]), int(matched["chapter_index"])
            new_off, new_quote, new_pre, new_suf = _fill_from_para(matched, old_off)
            anchor_status = "exact" if (new_p == old_p and new_ch == old_ch) else "relocated"

    if anchor_status == "unmatched" and new_paras:
        valid_max = max(int(p["para_index"]) for p in new_paras)
        new_p = max(0, min(new_p, valid_max))
        if new_p in new_by_idx:
            new_ch = int(new_by_idx[new_p]["chapter_index"])
        new_off = 0

    return {
        "status": anchor_status,
        "chapter_index": new_ch,
        "para_index": new_p,
        "char_offset": new_off,
        "quote_preview": new_quote,
        "prefix_context": new_pre,
        "suffix_context": new_suf,
    }


def _relocate_read_ranges_and_spans(
    old_by_idx: dict[int, dict[str, Any]],
    new_by_idx: dict[int, dict[str, Any]],
    new_by_text: dict[str, list[dict[str, Any]]],
    progress_row: dict[str, Any],
) -> tuple[list[list[int]], list[list[int]], int]:
    """逐段保守映射段落级区间与字符级 spans；无法唯一匹配则丢弃，绝不扩大权限。"""
    old_ranges = parse_read_ranges(progress_row.get("read_ranges_json"))
    new_read_paras: list[int] = []
    dropped_paras = 0
    for s, e in old_ranges:
        for oi in range(s, e + 1):
            mp = _unique_para_match(oi, old_by_idx, new_by_text, new_by_idx)
            if mp is not None:
                new_read_paras.append(int(mp["para_index"]))
            else:
                dropped_paras += 1

    new_ranges: list[list[int]] = []
    for np_idx in sorted(set(new_read_paras)):
        new_ranges = merge_read_ranges(new_ranges, np_idx, np_idx)

    old_spans = parse_read_spans(progress_row.get("read_spans_json"))
    new_spans: list[list[int]] = []
    for sp, so, ep, eo in old_spans:
        for oi in range(sp, ep + 1):
            mp = _unique_para_match(oi, old_by_idx, new_by_text, new_by_idx)
            if mp is None:
                continue
            olen = len(str(old_by_idx.get(oi, {}).get("text") or ""))
            nlen = len(str(mp.get("text") or ""))
            ls = max(0, min(so, nlen)) if oi == sp else 0
            le = max(0, min(eo, nlen)) if oi == ep else nlen
            if oi == sp and oi == ep and so >= olen:
                continue
            if le > ls:
                ni = int(mp["para_index"])
                new_spans = merge_read_spans(new_spans, [[ni, ls, ni, le]])

    return new_ranges, new_spans, dropped_paras


def _compute_relocated_furthest(
    new_ranges: list[list[int]],
    new_by_idx: dict[int, dict[str, Any]],
) -> tuple[int, int, int]:
    """最远阅读位置严格取可靠映射后的最大已读段落。"""
    if not new_ranges:
        return 0, 0, 0
    max_read_p = new_ranges[-1][1]
    mp_obj = new_by_idx.get(max_read_p)
    f_ch = int(mp_obj["chapter_index"]) if mp_obj else 0
    f_off = len(str(mp_obj.get("text") or "")) if mp_obj else 0
    return f_ch, max_read_p, f_off


def relocate_progress_for_new_version(
    old_paras: Sequence[dict[str, Any]],
    new_paras: Sequence[dict[str, Any]],
    progress_row: dict[str, Any],
) -> dict[str, Any]:
    """重新解析后迁移单条阅读进度与已读区间。"""
    old_by_idx = {int(p["para_index"]): p for p in old_paras}
    new_by_idx = {int(p["para_index"]): p for p in new_paras}
    new_by_text: dict[str, list[dict[str, Any]]] = {}
    for p in new_paras:
        new_by_text.setdefault(str(p.get("text") or ""), []).append(p)

    cursor = _relocate_current_cursor(old_by_idx, new_paras, new_by_idx, new_by_text, progress_row)
    new_ranges, new_spans, dropped_paras = _relocate_read_ranges_and_spans(
        old_by_idx, new_by_idx, new_by_text, progress_row,
    )
    f_ch, f_p, f_off = _compute_relocated_furthest(new_ranges, new_by_idx)
    new_ratio = compute_read_ratio(new_ranges, len(new_paras))

    return {
        **cursor,
        "furthest_chapter_index": f_ch,
        "furthest_para_index": f_p,
        "furthest_char_offset": f_off,
        "read_ranges": new_ranges,
        "read_spans": new_spans,
        "progress_ratio": new_ratio,
        "dropped_read_paras": dropped_paras,
    }
