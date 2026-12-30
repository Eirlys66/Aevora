"""列车读书室第三期收尾：超长章节与阶段摘要分块汇总及覆盖度精确计量（P3-06）。"""

from __future__ import annotations

from typing import Any, Callable, Sequence

from ..config import Settings
from ..errors import InvalidRequest
from .reading_organizer import call_organizer_json

DEFAULT_CHUNK_CHARS = 6000
DEFAULT_MAX_CHUNKS = 12


def split_paragraphs_into_chunks(
    paragraphs: Sequence[dict[str, Any]],
    *,
    max_chunk_chars: int = DEFAULT_CHUNK_CHARS,
) -> list[list[dict[str, Any]]]:
    """按字符预算切分段落（超长单段按切片拆分并保留精确 slice_start_cp/slice_end_cp）。"""
    limit = max(200, int(max_chunk_chars))
    chunks: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    cur_len = 0

    for p in paragraphs:
        text = str(p.get("text") or "")
        if not text:
            continue
        base_start = int(p.get("slice_start_cp", 0))
        offset = 0
        while offset < len(text):
            avail = limit - cur_len
            if avail <= 0:
                chunks.append(cur)
                cur = []
                cur_len = 0
                avail = limit
            take = min(avail, len(text) - offset)
            piece = {
                **p,
                "text": text[offset : offset + take],
                "char_count": take,
                "slice_start_cp": base_start + offset,
                "slice_end_cp": base_start + offset + take,
            }
            cur.append(piece)
            cur_len += take
            offset += take
            if cur_len >= limit:
                chunks.append(cur)
                cur = []
                cur_len = 0
    if cur:
        chunks.append(cur)
    return chunks


def _tag_chunk_facts(raw_facts: Any, chunk: Sequence[dict[str, Any]], default_chapter: int) -> list[dict[str, Any]]:
    if not isinstance(raw_facts, list) or not chunk:
        return []
    # 模型负责转述，事实最早可用位置由实际发送的分块决定。
    last_p = chunk[-1]
    out: list[dict[str, Any]] = []
    for f in raw_facts:
        if isinstance(f, dict):
            out.append({
                **f,
                "known_at_chapter": default_chapter,
                "known_at_para": int(last_p["para_index"]),
                "known_at_char": int(last_p.get("slice_end_cp", last_p.get("char_count", 0))),
            })
    return out


def summarize_chapter_chunked(
    settings: Settings,
    profile: dict[str, Any],
    chapter_index: int,
    chapter_title: str,
    paragraphs: Sequence[dict[str, Any]],
    *,
    before_send: Callable[[], None],
    model_fn: Callable[[dict[str, Any], list[dict[str, Any]]], dict[str, Any]] | None = None,
    max_chunk_chars: int = DEFAULT_CHUNK_CHARS,
    max_chunks: int = DEFAULT_MAX_CHUNKS,
) -> dict[str, Any]:
    """对章节正文执行分块整理与汇总；若受 max_chunks 限制则只将已发送分块计入覆盖范围。"""
    chunks = split_paragraphs_into_chunks(paragraphs, max_chunk_chars=max_chunk_chars)
    if not chunks:
        raise InvalidRequest("该章节在当前可读范围内没有可整理的正文")
    total_chunks = len(chunks)
    sent_chunks = chunks[: max(1, int(max_chunks))]
    total_chars = sum(len(str(p.get("text") or "")) for c in chunks for p in c) or 1
    sent_chars = sum(len(str(p.get("text") or "")) for c in sent_chunks for p in c)
    covered_paras = [p for c in sent_chunks for p in c]
    complete = len(sent_chunks) == total_chunks
    ratio = round(min(1.0, sent_chars / total_chars), 4)

    part_summaries: list[str] = []
    key_points: list[str] = []
    facts_raw: list[dict[str, Any]] = []
    last_model = ""
    for idx, ch_items in enumerate(sent_chunks):
        body = "\n".join(str(p.get("text") or "") for p in ch_items)
        tag = f"（分块 {idx+1}/{total_chunks}）" if total_chunks > 1 else ""
        msgs = [
            {"role": "system", "content": "你是严谨的读书室章节整理助手。仅根据给定可读原文输出 JSON：{summary, key_points: [...], facts: [{entity_kind, entity_name, fact_key, fact_value, source_excerpt}]}，严禁推测未提供剧情。"},
            {"role": "user", "content": f"章节：{chapter_title}{tag}\n正文：\n{body}"},
        ]
        before_send()
        parsed, last_model = call_organizer_json(settings, profile, msgs, model_fn=model_fn)
        txt = str(parsed.get("summary") or parsed.get("summary_text") or "").strip()
        if txt:
            part_summaries.append(txt)
        for kp in (parsed.get("key_points") or []):
            s_kp = str(kp).strip()[:200]
            if s_kp and s_kp not in key_points:
                key_points.append(s_kp)
        facts_raw.extend(_tag_chunk_facts(parsed.get("facts"), ch_items, chapter_index))

    if len(sent_chunks) == 1:
        final_summary = (part_summaries[0] if part_summaries else "").strip()[:4000]
    else:
        merge_msgs = [
            {"role": "system", "content": "请把给定章节各分块摘要合并为一份连贯简洁的总摘要，返回 JSON：{summary, key_points: [...]}，严禁添加未出现剧情。"},
            {"role": "user", "content": f"章节：{chapter_title}\n" + "\n".join(f"[{i+1}] {s}" for i, s in enumerate(part_summaries))},
        ]
        before_send()
        merged, last_model = call_organizer_json(settings, profile, merge_msgs, model_fn=model_fn)
        final_summary = str(merged.get("summary") or merged.get("summary_text") or "；".join(part_summaries)).strip()[:4000]
        for kp in (merged.get("key_points") or []):
            s_kp = str(kp).strip()[:200]
            if s_kp and s_kp not in key_points:
                key_points.append(s_kp)
    if not final_summary:
        raise InvalidRequest("阅读整理模型未生成摘要正文")
    return {
        "summary_text": final_summary,
        "key_points": key_points[:12],
        "facts_raw": facts_raw,
        "model_name": last_model,
        "covered_paragraphs": covered_paras,
        "coverage_complete": complete,
        "coverage_ratio": ratio,
        "chunks_sent": len(sent_chunks),
        "chunks_total": total_chunks,
    }


def summarize_stage_chunked(
    settings: Settings,
    profile: dict[str, Any],
    start_chapter: int,
    end_chapter: int,
    chapter_summaries: Sequence[dict[str, Any]],
    *,
    before_send: Callable[[], None],
    model_fn: Callable[[dict[str, Any], list[dict[str, Any]]], dict[str, Any]] | None = None,
    max_chunk_chars: int = DEFAULT_CHUNK_CHARS,
    max_chunks: int = DEFAULT_MAX_CHUNKS,
) -> dict[str, Any]:
    """对多章摘要分批汇总成阶段摘要，绝不静默截断章节文本。"""
    limit = max(300, int(max_chunk_chars))
    batches: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    cur_len = 0
    for c in chapter_summaries:
        line = f"第{c['chapter_index']+1}章 {c['chapter_title']}：{c['summary_text']}"
        if cur and cur_len + len(line) > limit:
            batches.append(cur)
            cur = []
            cur_len = 0
        cur.append(c)
        cur_len += len(line) + 1
    if cur:
        batches.append(cur)

    total_b = len(batches)
    sent_b = batches[: max(1, int(max_chunks))]
    covered = [c for b in sent_b for c in b]
    complete = len(sent_b) == total_b
    ratio = round(len(covered) / max(1, len(chapter_summaries)), 4)

    part_texts: list[str] = []
    last_model = ""
    for idx, batch in enumerate(sent_b):
        blob = "\n".join(f"第{c['chapter_index']+1}章 {c['chapter_title']}：{c['summary_text']}" for c in batch)
        msgs = [
            {"role": "system", "content": "请把给定章节摘要整合为精炼的阶段脉络摘要，返回 JSON：{summary}，不得引入未给出的剧情。"},
            {"role": "user", "content": f"范围：第 {start_chapter+1}–{end_chapter+1} 章（批次 {idx+1}/{total_b}）\n{blob}"},
        ]
        before_send()
        parsed, last_model = call_organizer_json(settings, profile, msgs, model_fn=model_fn)
        txt = str(parsed.get("summary") or parsed.get("summary_text") or "").strip()
        if txt:
            part_texts.append(txt)

    if len(sent_b) == 1:
        final_text = (part_texts[0] if part_texts else "").strip()[:4000]
    else:
        merge_msgs = [
            {"role": "system", "content": "请合并以下分批阶段摘要为一份连贯的总阶段摘要，返回 JSON：{summary}。"},
            {"role": "user", "content": "\n".join(f"[{i+1}] {s}" for i, s in enumerate(part_texts))},
        ]
        before_send()
        merged, last_model = call_organizer_json(settings, profile, merge_msgs, model_fn=model_fn)
        final_text = str(merged.get("summary") or merged.get("summary_text") or "；".join(part_texts)).strip()[:4000]
    if not final_text:
        raise InvalidRequest("阶段摘要生成为空")
    return {
        "summary_text": final_text,
        "model_name": last_model,
        "covered_summaries": covered,
        "coverage_complete": complete,
        "coverage_ratio": ratio,
        "chunks_sent": len(sent_b),
        "chunks_total": total_b,
    }
