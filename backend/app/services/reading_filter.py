"""列车读书室人格侧统一阅读材料过滤与防剧透中心（R2-05 唯一真源）。

集中管理所有人格入口的可读范围判断、章节元数据脱敏、划线/摘抄/讨论串/待读问题/
进度预览/书签预览的裁剪与剥离，并为后续第三期摘要与读书记忆提供统一输入过滤入口。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any, Sequence

from ..errors import Forbidden
from .reading_spans import clip_text_by_spans, merge_read_spans
from .reading_permissions import compute_persona_readable_boundary


def _norm_pos(para_index: int, char_offset: int) -> tuple[int, int]:
    return (int(para_index), int(char_offset))


def _sanitize_context_fields(item: dict[str, Any]) -> dict[str, Any]:
    out = dict(item)
    out["prefix_context"] = ""
    out["suffix_context"] = ""
    return out


def _query_chapters_and_paragraphs(
    conn: sqlite3.Connection,
    book_id: str,
    version_id: str,
    chapter_indices: Sequence[int] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if chapter_indices is not None and len(chapter_indices) == 0:
        return [], []
    params: list[Any] = [book_id, version_id]
    ch_filter = ""
    if chapter_indices is not None:
        idxs = [int(i) for i in chapter_indices]
        ch_filter = f" AND chapter_index IN ({','.join('?' for _ in idxs)})"
        params.extend(idxs)
    ch_rows = [
        dict(r)
        for r in conn.execute(
            f"SELECT chapter_index, book_id, version_id, title, paragraph_start, paragraph_count, char_count "
            f"FROM reading_chapters WHERE book_id = ? AND version_id = ?{ch_filter} ORDER BY chapter_index ASC",
            params,
        ).fetchall()
    ]
    p_rows = [
        dict(r)
        for r in conn.execute(
            f"SELECT id, book_id, version_id, chapter_index, para_index, chapter_para_index, "
            f"block_type, text, char_count, resource_id, image_alt "
            f"FROM reading_paragraphs WHERE book_id = ? AND version_id = ?{ch_filter} ORDER BY para_index ASC",
            params,
        ).fetchall()
    ]
    return ch_rows, p_rows


@dataclass(frozen=True)
class ReadableMaterialFilter:
    space_id: str
    persona_id: str
    mode: str
    unrestricted: bool
    allowed_spans: tuple[tuple[int, int, int, int], ...]
    cap_pos: tuple[int, int] | None
    wait_bookmark: dict[str, Any] | None
    boundary: dict[str, Any]
    book_id: str = ""
    version_id: str = ""
    round_number: int = 1
    opened_chapters: frozenset[int] = frozenset()
    for_user_sharing: bool = False

    @classmethod
    def for_persona(
        cls,
        conn: sqlite3.Connection,
        space_id: str,
        persona_id: str,
        *,
        for_user_sharing: bool = False,
    ) -> "ReadableMaterialFilter":
        boundary = compute_persona_readable_boundary(conn, space_id, persona_id, for_user_sharing=for_user_sharing)
        raw_spans = boundary.get("allowed_spans") or []
        spans = tuple(
            (int(s[0]), int(s[1]), int(s[2]), int(s[3]))
            for s in raw_spans
            if len(s) == 4
        )
        raw_cap = boundary.get("cap_pos")
        cap_pos = (int(raw_cap[0]), int(raw_cap[1])) if raw_cap is not None else None
        raw_bm = boundary.get("wait_bookmark")
        wait_bm = dict(raw_bm) if isinstance(raw_bm, dict) else None
        if wait_bm is not None and "quote_preview" in wait_bm:
            wait_bm["quote_preview"] = ""
        return cls(
            space_id=space_id,
            persona_id=persona_id,
            mode=str(boundary.get("mode") or "accompany"),
            unrestricted=bool(boundary.get("unrestricted")),
            allowed_spans=spans,
            cap_pos=cap_pos,
            wait_bookmark=wait_bm,
            boundary=boundary,
            book_id=str(boundary.get("book_id") or ""),
            version_id=str(boundary.get("version_id") or ""),
            round_number=int(boundary.get("round_number") or 1),
            opened_chapters=frozenset(int(i) for i in (boundary.get("opened_chapters") or ())),
            for_user_sharing=bool(boundary.get("for_user_sharing")),
        )

    def is_chapter_opened(self, chapter_index: int) -> bool:
        """判断章节是否对当前视角开放（各自读允许超前且非面向用户分享时全书开放）。"""
        return self.unrestricted or int(chapter_index) in self.opened_chapters

    def still_covers(self, previous: ReadableMaterialFilter) -> bool:
        """允许继续打开新章。换书、换轮次、换模式/分享视角、改变等待点或丢失已开放章节时拒绝。"""
        for field in ("space_id", "persona_id", "book_id", "version_id", "round_number",
                      "mode", "unrestricted", "for_user_sharing", "cap_pos"):
            if getattr(self, field) != getattr(previous, field):
                return False
        if not previous.opened_chapters.issubset(self.opened_chapters):
            return False
        if self.allowed_spans == previous.allowed_spans:
            return True
        return merge_read_spans(self.allowed_spans, previous.allowed_spans) == [list(s) for s in self.allowed_spans]

    def is_pos_readable(
        self,
        para_index: int,
        char_offset: int = 0,
        *,
        inclusive_end: bool = False,
    ) -> bool:
        """判断单个字符位置是否允许人格触达（光标/书签落点传 inclusive_end=True）。"""
        p, c = int(para_index), int(char_offset)
        if p < 0 or c < 0:
            return False
        pos = (p, c)
        if self.cap_pos is not None:
            if inclusive_end:
                if pos > self.cap_pos:
                    return False
            else:
                if pos >= self.cap_pos:
                    return False
        if self.unrestricted:
            return True
        for sp, so, ep, eo in self.allowed_spans:
            if inclusive_end:
                if (sp, so) <= pos <= (ep, eo):
                    return True
            else:
                if (sp, so) <= pos < (ep, eo):
                    return True
        return False

    def is_span_fully_readable(
        self,
        start_para: int,
        start_off: int,
        end_para: int,
        end_off: int,
    ) -> bool:
        """判断半开区间 [start, end) 是否完全落在单一连续可读区间内且不越过等待书签。

        要求起止坐标同时被同一条归一化 span 完整覆盖，彻底封死同段多段已读间隙泄露。
        """
        sp, so, ep, eo = int(start_para), int(start_off), int(end_para), int(end_off)
        if sp < 0 or so < 0 or ep < 0 or eo < 0:
            return False
        start_pos = (sp, so)
        end_pos = (ep, eo)
        if end_pos <= start_pos:
            return False
        if self.cap_pos is not None and end_pos > self.cap_pos:
            return False
        if self.unrestricted:
            return True
        for asp, aso, aep, aeo in self.allowed_spans:
            if (asp, aso) <= start_pos and end_pos <= (aep, aeo):
                return True
        return False

    def assert_span_readable(
        self,
        start_para: int,
        start_off: int,
        end_para: int,
        end_off: int,
    ) -> None:
        if not self.is_span_fully_readable(start_para, start_off, end_para, end_off):
            raise Forbidden("该内容超出当前允许共读范围或位于等待书签之后")

    def assert_highlight_readable(self, hl: dict[str, Any]) -> None:
        self.assert_span_readable(
            int(hl["start_para_index"]),
            int(hl["start_char_offset"]),
            int(hl["end_para_index"]),
            int(hl["end_char_offset"]),
        )

    def sanitize_highlight(self, hl: dict[str, Any]) -> dict[str, Any]:
        """剥离前后上下文窗口（suffix_context 可能包含划线终点后的未读正文）。"""
        return _sanitize_context_fields(hl)

    def _matches_item_scope(
        self,
        item: dict[str, Any],
        *,
        require_scope: bool,
        check_version: bool,
    ) -> bool:
        if require_scope:
            if str(item.get("space_id") or "") != self.space_id:
                return False
            if self.book_id and str(item.get("book_id") or "") != self.book_id:
                return False
            if check_version and self.version_id and str(item.get("version_id") or "") != self.version_id:
                return False
            if item.get("round_number") is None or int(item["round_number"]) != self.round_number:
                return False
            return True
        if "space_id" in item and str(item.get("space_id") or "") != self.space_id:
            return False
        if self.book_id and "book_id" in item and str(item.get("book_id") or "") != self.book_id:
            return False
        if check_version and self.version_id and "version_id" in item and str(item.get("version_id") or "") != self.version_id:
            return False
        if item.get("round_number") is not None and int(item["round_number"]) != self.round_number:
            return False
        return True

    def _is_visible_to_persona(self, item: dict[str, Any]) -> bool:
        vis = item.get("visibility")
        if vis == "space":
            return True
        if vis == "private":
            return (
                not self.for_user_sharing
                and item.get("author_kind") == "persona"
                and str(item.get("author_id") or "") == self.persona_id
            )
        return False

    def is_highlight_allowed(
        self,
        hl: dict[str, Any],
        *,
        require_scope: bool = False,
    ) -> bool:
        """独立校验划线删除状态、可见性/作者、共读空间、书籍版本、轮次及完整可读区间。"""
        if hl.get("deleted_at") is not None or hl.get("anchor_status") == "unmatched":
            return False
        if not self._is_visible_to_persona(hl):
            return False
        if not self._matches_item_scope(hl, require_scope=require_scope, check_version=True):
            return False
        return self.is_span_fully_readable(
            int(hl["start_para_index"]),
            int(hl["start_char_offset"]),
            int(hl["end_para_index"]),
            int(hl["end_char_offset"]),
        )

    def is_annotation_allowed(
        self,
        ann: dict[str, Any],
        allowed_hl_ids: set[str],
        *,
        require_scope: bool = True,
    ) -> bool:
        """独立校验批注删除状态、所属合法划线、可见性/作者、共读空间、书籍及轮次。"""
        if ann.get("deleted_at") is not None:
            return False
        if str(ann.get("highlight_id") or "") not in allowed_hl_ids:
            return False
        if not self._is_visible_to_persona(ann):
            return False
        return self._matches_item_scope(ann, require_scope=require_scope, check_version=False)

    def _matches_content_scope(self, item: dict[str, Any], *, require_provenance: bool = False) -> bool:
        if "space_id" in item and str(item.get("space_id") or "") != self.space_id:
            return False
        if require_provenance:
            if not self.book_id or str(item.get("book_id") or "") != self.book_id:
                return False
            if not self.version_id or str(item.get("version_id") or "") != self.version_id:
                return False
            return True
        if self.book_id and "book_id" in item and str(item.get("book_id") or "") != self.book_id:
            return False
        if self.version_id and "version_id" in item and str(item.get("version_id") or "") != self.version_id:
            return False
        return True

    def filter_highlights(
        self,
        highlights: Sequence[dict[str, Any]],
        *,
        require_scope: bool = False,
    ) -> list[dict[str, Any]]:
        return [
            self.sanitize_highlight(h)
            for h in highlights
            if self.is_highlight_allowed(h, require_scope=require_scope)
        ]

    def filter_pending_questions(self, rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for r in rows:
            if self.is_span_fully_readable(
                int(r["start_para_index"]),
                int(r["start_char_offset"]),
                int(r["end_para_index"]),
                int(r["end_char_offset"]),
            ):
                item = _sanitize_context_fields(r)
                item.pop("quote_preview", None)
                out.append(item)
        return out

    def chapter_readability(self, ch: dict[str, Any]) -> tuple[bool, str | None]:
        """章节级可读判断：先看章节是否开放，再看是否位于等待书签之后。"""
        if not self.is_chapter_opened(int(ch.get("chapter_index", 0))):
            return False, "unread"
        cs = int(ch["paragraph_start"])
        p_cnt = int(ch.get("paragraph_count") or 0)
        if p_cnt <= 0:
            return False, "unread"
        if self.cap_pos is not None and (cs, 0) >= self.cap_pos:
            return False, "wait_bookmark"
        return True, None

    def filter_chapter_meta(self, ch: dict[str, Any]) -> dict[str, Any]:
        """统一脱敏目录与章节详情元数据（标题、EPUB href、字数与段数）。"""
        readable, reason = self.chapter_readability(ch)
        out = dict(ch)
        if not readable:
            ch_num = int(out.get("chapter_index", 0)) + 1
            if reason == "wait_bookmark":
                out["title"] = f"第 {ch_num} 章（等待书签之后）"
            else:
                out["title"] = f"第 {ch_num} 章（未读章节）"
            out["locked"] = True
            out["lock_reason"] = reason
            out["char_count"] = 0
            out["paragraph_count"] = 0
            if "href" in out:
                out["href"] = ""
        else:
            out["locked"] = False
            out["lock_reason"] = None
        return out

    def clip_paragraph(self, para_index: int, text: str) -> tuple[str, int, int, bool]:
        return clip_text_by_spans(
            int(para_index),
            text,
            self.allowed_spans,
            cap_pos=self.cap_pos,
            unrestricted=self.unrestricted,
        )

    def readable_segments_in_paragraph(self, para_index: int, text: str) -> list[tuple[int, int, str]]:
        """返回单段内所有互不相连的精确可读片段 [(start_cp, end_cp, slice_text), ...]。

        供全文搜索等场景逐段独立匹配，杜绝跨未读空洞匹配或暴露省略号两侧的错误偏移。
        """
        p = int(para_index)
        length = len(text)
        if length == 0:
            return []
        if self.cap_pos is not None:
            cap_p, cap_c = self.cap_pos
            if p > cap_p:
                return []
            cap_end = min(length, max(0, cap_c)) if p == cap_p else length
        else:
            cap_end = length
        if cap_end <= 0:
            return []
        if self.unrestricted:
            return [(0, cap_end, text[:cap_end])]
        if not self.allowed_spans:
            return []
        local: list[tuple[int, int]] = []
        for sp, so, ep, eo in self.allowed_spans:
            if p < sp or p > ep:
                continue
            ls = max(0, so) if p == sp else 0
            le = min(length, eo) if p == ep else length
            le = min(le, cap_end)
            if le > ls:
                local.append((ls, le))
        if not local:
            return []
        local.sort()
        merged: list[tuple[int, int]] = [local[0]]
        for ls, le in local[1:]:
            ps, pe = merged[-1]
            if ls <= pe:
                merged[-1] = (ps, max(pe, le))
            else:
                merged.append((ls, le))
        return [(ls, le, text[ls:le]) for ls, le in merged]

    def sanitize_progress(self, prog: dict[str, Any] | None) -> dict[str, Any] | None:
        """剥离进度对象上的所有原文预览上下文（R2-02），防止通过恢复上下文泄露未读正文。"""
        if prog is None:
            return None
        out = dict(prog)
        out["quote_preview"] = ""
        out["prefix_context"] = ""
        out["suffix_context"] = ""
        if self.cap_pos is not None:
            cur_pos = _norm_pos(int(out.get("para_index", 0)), int(out.get("char_offset", 0)))
            out["beyond_wait_bookmark"] = cur_pos > self.cap_pos
        return out

    def sanitize_bookmark(self, bm: dict[str, Any]) -> dict[str, Any]:
        """剥离书签的 quote_preview（等待书签原预览从 bookmark offset 向后截取，直接泄露未读首句）。"""
        out = dict(bm)
        out["quote_preview"] = ""
        return out

    def filter_summary_inputs(
        self,
        *,
        paragraphs: Sequence[dict[str, Any]] = (),
        highlights: Sequence[dict[str, Any]] = (),
        annotations: Sequence[dict[str, Any]] = (),
        chapters: Sequence[dict[str, Any]] = (),
    ) -> dict[str, Any]:
        """第三期摘要与读书记忆统一输入过滤入口（R2-06 独立防隐私与跨边界泄露，fail-closed）。"""
        safe_chapters = [
            self.filter_chapter_meta(ch)
            for ch in chapters
            if self._matches_content_scope(ch, require_provenance=True)
        ]
        safe_paras: list[dict[str, Any]] = []
        for p in paragraphs:
            if not self._matches_content_scope(p, require_provenance=True):
                continue
            clipped, s_cp, e_cp, trunc = self.clip_paragraph(int(p["para_index"]), str(p.get("text") or ""))
            if clipped:
                safe_paras.append({
                    **p,
                    "text": clipped,
                    "char_count": len(clipped),
                    "slice_start_cp": s_cp,
                    "slice_end_cp": e_cp,
                    "truncated": trunc,
                })
        safe_highlights = self.filter_highlights(highlights, require_scope=True)
        allowed_hl_ids = {str(h["id"]) for h in safe_highlights if "id" in h}
        safe_annotations = [
            dict(a)
            for a in annotations
            if self.is_annotation_allowed(a, allowed_hl_ids, require_scope=True)
        ]
        return {
            "chapters": safe_chapters,
            "paragraphs": safe_paras,
            "highlights": safe_highlights,
            "annotations": safe_annotations,
        }

    @classmethod
    def load_summary_materials(
        cls,
        conn: sqlite3.Connection,
        space_id: str,
        persona_id: str,
        *,
        chapter_indices: Sequence[int] | None = None,
        round_number: int | None = None,
        for_user_sharing: bool = False,
    ) -> dict[str, Any]:
        """P3-01: 从数据库按当前共读空间、书籍、版本与轮次直接读取并经统一过滤器裁剪。"""
        flt = cls.for_persona(conn, space_id, persona_id, for_user_sharing=for_user_sharing)
        target_round = flt.round_number if round_number is None else int(round_number)
        if not flt.book_id or not flt.version_id:
            return {
                "space_id": space_id,
                "book_id": flt.book_id,
                "version_id": flt.version_id,
                "round_number": target_round,
                "chapters": [],
                "paragraphs": [],
                "highlights": [],
                "annotations": [],
                "filter": flt,
            }
        ch_rows, p_rows = _query_chapters_and_paragraphs(conn, flt.book_id, flt.version_id, chapter_indices)

        hl_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT * FROM reading_highlights
                WHERE space_id = ? AND book_id = ? AND version_id = ? AND round_number = ?
                  AND deleted_at IS NULL
                ORDER BY start_para_index ASC, start_char_offset ASC, created_at ASC
                """,
                (space_id, flt.book_id, flt.version_id, target_round),
            ).fetchall()
        ]
        ann_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT * FROM reading_annotations
                WHERE space_id = ? AND book_id = ? AND round_number = ?
                  AND deleted_at IS NULL
                ORDER BY created_at ASC
                """,
                (space_id, flt.book_id, target_round),
            ).fetchall()
        ]
        filtered = flt.filter_summary_inputs(
            chapters=ch_rows,
            paragraphs=p_rows,
            highlights=hl_rows,
            annotations=ann_rows,
        )
        return {
            "space_id": space_id,
            "book_id": flt.book_id,
            "version_id": flt.version_id,
            "round_number": flt.round_number,
            **filtered,
            "filter": flt,
        }
