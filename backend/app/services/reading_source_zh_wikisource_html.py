"""中文维基文库 HTML 正文提取与客观目录结构识别。

仅使用 Python 标准库 html.parser，不执行脚本，不做全文语义判断或固定字数评分。
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from ..errors import InvalidRequest

MIN_BODY_CHARS = 15
TOC_HEADINGS = frozenset({"目錄", "目录", "目次", "卷目", "章目", "分回", "回目", "篇目", "總目", "总目"})
EN_TOC_HEADINGS = frozenset({"contents", "table of contents", "chapters", "index"})
NON_WORK_PREFIXES = (
    "Author:", "作者:", "Category:", "分類:", "分类:", "File:", "檔案:", "文件:",
    "Special:", "特殊:", "Wikisource:", "Help:", "Template:", "Portal:", "Talk:",
    "Index:", "Page:", "User:",
)
NON_WORK_WIKI_PREFIXES = tuple(f"/wiki/{p}" for p in NON_WORK_PREFIXES)


@dataclass(frozen=True)
class ChapterLink:
    label: str
    title: str
    is_redlink: bool


def normalize_text(text: str) -> str:
    text = html.unescape(text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[ \t\u00a0]+", " ", ln).strip() for ln in text.split("\n")]
    out = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", out).strip()


def validate_clean_text(text: str, *, label: str = "作品正文") -> str:
    if "\x00" in text:
        raise InvalidRequest(f"{label}包含异常二进制字符，已停止导入")
    compact = re.sub(r"\s+", "", text)
    if len(compact) < MIN_BODY_CHARS:
        raise InvalidRequest(f"{label}有效文字过少，不能冒充完整作品")
    bad = text.count("\ufffd")
    if bad > 0 and bad / max(1, len(compact)) > 0.05:
        raise InvalidRequest(f"{label}出现严重乱码，请换其他版本或留书单")
    return text


def dedupe_chapter_links(links: list[ChapterLink]) -> list[ChapterLink]:
    seen: set[str] = set()
    out: list[ChapterLink] = []
    for item in links:
        key = item.title.strip()
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def _is_non_work_title(title: str) -> bool:
    return any(title.startswith(pref) for pref in NON_WORK_PREFIXES)


def _parse_wiki_link(ad: dict[str, str | None], cls: set[str]) -> tuple[str, bool, bool]:
    """解析站内链接。返回 (target_title, is_redlink, is_fragment)。"""
    href = (ad.get("href") or "").strip()
    if href.startswith("#"):
        return "", False, True
    if not href:
        return "", False, False
    parsed = urlparse(href)
    decoded_path = unquote(parsed.path or "")
    qs = parse_qs(parsed.query)
    is_red = "new" in cls or qs.get("redlink") == ["1"]
    target = ""
    if is_red and qs.get("title"):
        target = unquote(qs["title"][0]).replace("_", " ").split("#", 1)[0].strip()
        if _is_non_work_title(target):
            return "", False, False
    elif decoded_path.startswith("/wiki/"):
        if any(decoded_path.startswith(pref) for pref in NON_WORK_WIKI_PREFIXES):
            return "", False, False
        raw_target = ad.get("title") or decoded_path[len("/wiki/"):]
        target = raw_target.replace("_", " ").split("#", 1)[0].strip()
        target = re.sub(r"\s*\(頁面不存在\)\s*$", "", target).strip()
        if _is_non_work_title(target):
            return "", False, False
    return target, is_red, False


def _heading_level(tag: str) -> int:
    if tag == "h2":
        return 2
    if tag == "h3":
        return 3
    return 0


class WikisourceHTMLParser(HTMLParser):
    SKIP_TAGS = {"style", "script", "iframe", "object", "embed", "sup", "noscript"}
    SKIP_CLASSES = {
        "ws-header", "headerContainer", "headertemplate", "ws-noexport", "noprint",
        "references", "licenseContainer", "footertemplate", "navbox", "mw-editsection",
        "plainlinks", "license", "quality", "header_notes", "mw-empty-elt",
        "variant-tooltip", "subNote", "toc", "ws-summary", "mw-references-wrap",
        "mw-ext-cite-error", "ws-pagenum", "pagenum",
    }
    SKIP_IDS = {"ws-header", "headerContainer", "footertemplate", "toc"}
    BLOCK_TAGS = {"p", "div", "h1", "h2", "h3", "h4", "li", "blockquote", "br", "tr"}

    def __init__(self, page_title: str = "") -> None:
        super().__init__()
        self._page_title = (page_title or "").replace("_", " ").strip()
        self._stack: list[tuple[str, bool, bool, bool]] = []
        self._skip_depth = 0
        self._summary_depth = 0
        self._dyn_depth = 0
        self._in_toc_section = False
        self._toc_heading_level = 0
        self._cur_heading_level = 0
        self._cur_heading_chunks: list[str] = []
        self._main_chunks: list[str] = []
        self._dyn_chunks: list[str] = []
        self._cur_link: dict[str, Any] | None = None
        self.chapter_links: list[ChapterLink] = []
        self.toc_section_links: list[ChapterLink] = []
        self.subpage_links: list[ChapterLink] = []
        self.has_summary = False
        self.has_inline_section_links = False
        self.body_total_chars = 0
        self.body_link_chars = 0
        self._body_work_targets: set[str] = set()

    @property
    def body_work_link_count(self) -> int:
        return len(self._body_work_targets)

    def _is_subpage(self, target: str) -> bool:
        if not self._page_title:
            return False
        norm = target.replace("_", " ").strip()
        prefix = f"{self._page_title}/"
        return norm.startswith(prefix) and len(norm) > len(prefix)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        ad = dict(attrs)
        cls = set((ad.get("class") or "").split())
        eid = ad.get("id") or ""
        is_summary = "ws-summary" in cls
        is_dyn = "ws-dynlayout-disable" in cls
        should_skip = tag in self.SKIP_TAGS or bool(cls & self.SKIP_CLASSES) or eid in self.SKIP_IDS

        if is_summary:
            self.has_summary = True
            self._summary_depth += 1
        if self._skip_depth == 0 and self._summary_depth == 0:
            lvl = _heading_level(tag)
            if lvl:
                if self._in_toc_section and lvl <= self._toc_heading_level:
                    self._in_toc_section = False
                    self._toc_heading_level = 0
                self._cur_heading_level = lvl
                self._cur_heading_chunks = []

        if tag == "a":
            self._handle_link_start(ad, cls)

        if is_dyn:
            self._dyn_depth += 1
        if should_skip:
            self._skip_depth += 1
        self._stack.append((tag, should_skip, is_summary, is_dyn))
        if self._skip_depth == 0 and not self._in_toc_section and tag in self.BLOCK_TAGS:
            self._target_chunks().append("\n")

    def _handle_link_start(self, ad: dict[str, str | None], cls: set[str]) -> None:
        in_summary = self._summary_depth > 0
        if not in_summary and self._skip_depth > 0:
            return
        target, is_red, is_frag = _parse_wiki_link(ad, cls)
        if is_frag:
            if in_summary:
                self.has_inline_section_links = True
            return
        if not target or target == self._page_title:
            return
        kind = "summary" if in_summary else ("toc" if self._in_toc_section else "body")
        self._cur_link = {"kind": kind, "title": target, "is_redlink": is_red, "text": []}

    def _finish_link(self) -> None:
        link_data = self._cur_link
        self._cur_link = None
        if not link_data:
            return
        raw_label = re.sub(r"\s+", " ", "".join(link_data["text"])).strip()
        label = raw_label or link_data["title"]
        item = ChapterLink(label=label, title=link_data["title"], is_redlink=link_data["is_redlink"])
        kind = link_data["kind"]
        if kind == "summary":
            self.chapter_links.append(item)
        elif kind == "toc":
            self.toc_section_links.append(item)
            if self._is_subpage(item.title):
                self.subpage_links.append(item)
        else:
            self._body_work_targets.add(item.title)
            self.body_link_chars += len(re.sub(r"\s+", "", raw_label))
            if self._is_subpage(item.title):
                self.subpage_links.append(item)

    def handle_endtag(self, tag: str) -> None:
        if self._cur_link is not None and tag == "a":
            self._finish_link()
        if self._cur_heading_level and _heading_level(tag) == self._cur_heading_level:
            raw_h = re.sub(r"[:：]+", " ", "".join(self._cur_heading_chunks))
            zh_norm = re.sub(r"\s+", "", raw_h).strip()
            en_norm = re.sub(r"\s+", " ", raw_h).strip().lower()
            if zh_norm in TOC_HEADINGS or en_norm in EN_TOC_HEADINGS:
                self._in_toc_section = True
                self._toc_heading_level = self._cur_heading_level
            self._cur_heading_level = 0
            self._cur_heading_chunks = []
        if self._skip_depth == 0 and not self._in_toc_section and tag in self.BLOCK_TAGS:
            self._target_chunks().append("\n")
        for idx in range(len(self._stack) - 1, -1, -1):
            st_tag, _, _, _ = self._stack[idx]
            if st_tag == tag:
                for _, s_flag, sum_flag, d_flag in self._stack[idx:]:
                    if s_flag:
                        self._skip_depth = max(0, self._skip_depth - 1)
                    if sum_flag:
                        self._summary_depth = max(0, self._summary_depth - 1)
                    if d_flag:
                        self._dyn_depth = max(0, self._dyn_depth - 1)
                del self._stack[idx:]
                break

    def handle_data(self, data: str) -> None:
        if self._cur_link is not None:
            self._cur_link["text"].append(data)
        if self._skip_depth == 0 and self._cur_heading_level:
            self._cur_heading_chunks.append(data)
        if self._skip_depth == 0 and not self._in_toc_section:
            self._target_chunks().append(data)
            if self._dyn_depth == 0:
                self.body_total_chars += len(re.sub(r"\s+", "", data))

    def _target_chunks(self) -> list[str]:
        return self._dyn_chunks if self._dyn_depth > 0 else self._main_chunks

    def extract_text(self) -> str:
        main_txt = normalize_text("".join(self._main_chunks))
        dyn_txt = normalize_text("".join(self._dyn_chunks))
        if len(re.sub(r"\s+", "", main_txt)) >= MIN_BODY_CHARS:
            cleaned = re.sub(r"(?m)^\s*(?:豎排|竪排版|橫排|橫排版|摹本|註釋|Layout\s+\d+)\s*$", "", main_txt)
            return normalize_text(cleaned)
        return dyn_txt or main_txt
