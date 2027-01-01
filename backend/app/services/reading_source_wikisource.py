"""维基文库系列书源（zh/en.wikisource.org）共享检索与取书引擎。

- 仅访问配置指定的官方 MediaWiki Action API；遵循 Wikimedia API:Etiquette。
- 支持完整单篇与目录清晰、无红链且 <=30 篇的多章节作品。
- 检索阶段仅对明确重定向、消歧义、版本索引或已确认超限的 ws-summary 返回不可取；
  因首段截断无法提前确认章节的页面（如《朝花夕拾》）返回弱提示「可以尝试带回」。
"""

from __future__ import annotations

import html
import re
import time
from dataclasses import dataclass
from typing import Any, Callable

from ..errors import InvalidRequest
from .reading_source_zh_wikisource_html import (
    MIN_BODY_CHARS,
    ChapterLink,
    WikisourceHTMLParser,
    dedupe_chapter_links,
    validate_clean_text,
)

MAX_SEARCH_BYTES = 256 * 1024
MAX_PAGE_BYTES = 1024 * 1024
MAX_BOOK_TEXT_BYTES = 2 * 1024 * 1024
MAX_MULTI_CHAPTERS = 30
SEARCH_MODES = frozenset({"all", "title", "author"})
PAGE_ID_RE = re.compile(r"^page:([1-9][0-9]{0,11})$")
CHAPTER_HEAD_ZH_RE = re.compile(r"^第[零一二三四五六七八九十百千万两〇0-9]{1,9}[章节回卷部篇集]")
CHAPTER_HEAD_EN_RE = re.compile(r"^(?:chapter|part|book|section|act|scene|stave|letter|prologue|epilogue)\b", re.I)
HEADER_FIELD_RE = re.compile(r"\|\s*([a-zA-Z0-9_一-龥]+)\s*=\s*([^|}\n]+)")

ApiGetFn = Callable[..., dict[str, Any]]


@dataclass(frozen=True)
class WikisourceConfig:
    source_id: str
    label: str
    api_url: str
    site_base: str
    license_text: str
    author_lookup: str  # "category" | "author_links"
    disambig_cats: frozenset[str]
    version_cats: frozenset[str]
    chapter_prefix_zh: bool = True


def _clean_wiki_markup(value: str) -> str:
    text = re.sub(r"<!--.*?-->", "", value or "", flags=re.DOTALL)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"\[\[(?:[^|\]]*\|)?([^\]]+)\]\]", r"\1", text)
    text = re.sub(r"\{\{[^{}]*\}\}", "", text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _extract_header_meta(wikitext: str) -> dict[str, str]:
    """尽力解析 {{header}} / {{Collection header}} 元数据；字段缺失不影响检索或取书。"""
    if not wikitext:
        return {"author": "", "times": "", "notes": ""}
    match = re.search(r"\{\{\s*(?:[Cc]ollection[_\s]+header|[Hh]eader)\b", wikitext)
    if not match:
        return {"author": "", "times": "", "notes": ""}
    snippet = wikitext[match.start():match.start() + 2500]
    depth, end_idx = 0, len(snippet)
    for i in range(len(snippet) - 1):
        pair = snippet[i:i + 2]
        if pair == "{{":
            depth += 1
        elif pair == "}}":
            depth -= 1
            if depth == 0:
                end_idx = i
                break
    fields: dict[str, str] = {}
    for key, val in HEADER_FIELD_RE.findall(snippet[:end_idx]):
        norm_key = key.strip().lower()
        clean_val = _clean_wiki_markup(val)
        if clean_val and norm_key not in fields:
            fields[norm_key] = clean_val
    return {
        "author": fields.get("author") or fields.get("作者") or "",
        "times": fields.get("times") or fields.get("y") or fields.get("year") or fields.get("朝代") or "",
        "notes": (fields.get("notes") or fields.get("description") or "")[:120],
    }


def _category_names(raw_cats: Any) -> set[str]:
    names: set[str] = set()
    if not isinstance(raw_cats, list):
        return names
    for c in raw_cats:
        if isinstance(c, dict):
            name = (
                str(c.get("category") or c.get("title") or "")
                .replace("Category:", "").replace("分類:", "").replace("分类:", "").strip()
            )
            if name:
                names.add(name)
    return names


def _classify_search_hit(
    cfg: WikisourceConfig, page_info: dict[str, Any], wt: str, snippet: str,
) -> tuple[str, str, bool, str]:
    meta = _extract_header_meta(wt)
    cats = _category_names(page_info.get("categories"))
    wt_low = wt.lstrip().lower()
    summary = meta["notes"] or _clean_wiki_markup(snippet)[:120]
    if "redirect" in page_info or wt_low.startswith("#redirect"):
        return meta["author"], summary, False, "重定向页，请搜索具体作品名"
    if (cats & cfg.disambig_cats) or "{{disambig" in wt.lower() or "消歧义" in wt or "消歧義" in wt:
        return meta["author"], summary, False, "消歧义页，请选择具体作品"
    if (cats & cfg.version_cats) or "{{versions" in wt.lower():
        return meta["author"], summary, False, "版本目录页，请搜索具体版本或留书单"
    if "ws-summary" in wt:
        links = re.findall(
            r"\[\[(?!#|Author:|作者:|Category:|分類:|File:|Special:)([^|\]]+)",
            wt.split("ws-summary", 1)[1][:10000],
        )
        count = len(set(links))
        if count > MAX_MULTI_CHAPTERS:
            return meta["author"], summary, False, f"多章合集约 {count} 篇（超出单次 {MAX_MULTI_CHAPTERS} 篇上限），可搜单篇或留书单"
        if count >= 1:
            return meta["author"], summary, True, f"可能为多章合集（约 {count} 篇），可以尝试带回，以实际解析为准"
    return meta["author"], summary, True, "可以尝试带回（以实际取书与解析为准）"


def _resolve_author_category(author_name: str, api_get: ApiGetFn) -> str:
    resp = api_get({
        "action": "query",
        "titles": f"Category:{author_name}|Author:{author_name}",
        "converttitles": "1", "redirects": "1", "prop": "categoryinfo|info",
    }, max_bytes=MAX_SEARCH_BYTES)
    for p in (resp.get("query") or {}).get("pages") or []:
        if not isinstance(p, dict) or p.get("missing"):
            continue
        title = str(p.get("title") or "").strip()
        if p.get("ns") == 14 or title.startswith("Category:"):
            if int((p.get("categoryinfo") or {}).get("pages") or 0) > 0:
                return re.sub(r"^(?:Category|分類|分类):", "", title).strip()
    return ""


def _resolve_author_page(author_name: str, api_get: ApiGetFn) -> str:
    resp = api_get({
        "action": "query", "titles": f"Author:{author_name}",
        "redirects": "1", "prop": "info",
    }, max_bytes=MAX_SEARCH_BYTES)
    for p in (resp.get("query") or {}).get("pages") or []:
        if not isinstance(p, dict) or p.get("missing"):
            continue
        title = str(p.get("title") or "").strip()
        if title.startswith("Author:"):
            return title
    return ""


def _build_search_query(
    cfg: WikisourceConfig, clean_q: str, search_mode: str, api_get: ApiGetFn,
) -> tuple[str, str, bool, str]:
    if search_mode == "author":
        if cfg.author_lookup == "category":
            canonical = _resolve_author_category(clean_q, api_get)
            if canonical:
                return f'incategory:"{canonical}"', canonical, False, f"已按作者分类「{canonical}」检索"
            return clean_q, "", True, "未找到该作者的独立分类，已回退为综合检索，结果可能包含相关评论或他人作品"
        author_title = _resolve_author_page(clean_q, api_get)
        if author_title:
            display = author_title[len("Author:"):]
            return f'linksto:"{author_title}"', display, False, f"已按作者页「{display}」关联作品检索"
        return clean_q, "", True, "未找到该作者的独立作者页，已回退为综合检索，结果可能包含相关评论或他人作品"
    if search_mode == "title":
        return f"intitle:{clean_q}", "", False, "已按书名关键词检索（标题包含关键词的其他页面也可能出现）"
    return clean_q, "", False, ""


def _enrich_search_hits(cfg: WikisourceConfig, hits: list[dict[str, Any]], api_get: ApiGetFn) -> list[dict[str, Any]]:
    pageids = "|".join(str(int(h["pageid"])) for h in hits if h.get("pageid"))
    meta_map: dict[int, dict[str, Any]] = {}
    if pageids:
        meta_resp = api_get({
            "action": "query", "pageids": pageids,
            "prop": "categories|info|revisions",
            "rvprop": "content|ids", "rvslots": "main", "rvsection": "0", "cllimit": "max",
        }, max_bytes=MAX_PAGE_BYTES)
        for p in (meta_resp.get("query") or {}).get("pages") or []:
            if isinstance(p, dict) and p.get("pageid"):
                meta_map[int(p["pageid"])] = p
    items = []
    for h in hits:
        pid = int(h["pageid"])
        pinfo = meta_map.get(pid, {})
        revs = pinfo.get("revisions") or []
        wt = ""
        if revs and isinstance(revs[0], dict):
            slots = revs[0].get("slots") or {}
            wt = str((slots.get("main") or {}).get("content") or revs[0].get("content") or "")
        author, summary, direct, hint = _classify_search_hit(cfg, pinfo, wt, str(h.get("snippet") or ""))
        items.append({
            "source": cfg.source_id, "work_id": f"page:{pid}",
            "title": str(h.get("title") or "").strip(),
            "author": author, "summary": summary, "formats": ["txt"],
            "direct_bring": direct, "bring_hint": hint,
        })
    return items


def search_wikisource(
    cfg: WikisourceConfig, query: str, *, search_mode: str = "all",
    page: int = 1, limit: int = 6, api_get: ApiGetFn,
) -> dict[str, Any]:
    clean_q = (query or "").strip()
    if not clean_q or len(clean_q) > 120:
        raise InvalidRequest("请输入 1–120 字的检索关键词、书名或作者")
    mode = (search_mode or "all").strip().lower()
    if mode not in SEARCH_MODES:
        raise InvalidRequest("search_mode 仅支持 all、title 或 author")
    safe_page = max(1, min(int(page), 20))
    safe_limit = max(1, min(int(limit), 10))
    offset = (safe_page - 1) * safe_limit

    srsearch, matched_author, fallback_used, search_note = _build_search_query(cfg, clean_q, mode, api_get)
    data = api_get({
        "action": "query", "list": "search", "srsearch": srsearch,
        "srnamespace": "0", "srlimit": str(safe_limit), "sroffset": str(offset),
        "srprop": "snippet|size|wordcount|timestamp",
    }, max_bytes=MAX_SEARCH_BYTES)
    search_obj = data.get("query") or {}
    hits = search_obj.get("search") or []
    total_hits = int((search_obj.get("searchinfo") or {}).get("totalhits") or 0)
    base = {
        "source": cfg.source_id, "source_label": cfg.label,
        "query": clean_q, "search_mode": mode,
        "matched_author": matched_author, "fallback_used": fallback_used,
        "search_note": search_note, "page": safe_page, "limit": safe_limit,
        "total_hits": total_hits,
    }
    if not hits:
        return {**base, "has_more": False, "items": []}
    return {
        **base,
        "has_more": offset + len(hits) < total_hits and safe_page < 20,
        "items": _enrich_search_hits(cfg, hits, api_get),
    }


def _parse_page(cfg: WikisourceConfig, api_get: ApiGetFn, *, pageid: int | None = None, title: str | None = None) -> dict[str, Any]:
    params: dict[str, Any] = {
        "action": "parse", "prop": "text|wikitext|revid|categories",
        "disableeditsection": "1", "disablelimitreport": "1",
        "disabletoc": "1", "redirects": "1",
    }
    if pageid is not None:
        params["pageid"] = str(pageid)
    elif title:
        params["page"] = title
    else:
        raise InvalidRequest("缺少页面标识")
    data = api_get(params, max_bytes=MAX_PAGE_BYTES)
    parsed = data.get("parse")
    if not isinstance(parsed, dict) or not parsed.get("pageid"):
        raise InvalidRequest(f"未在{cfg.label}找到该页面")
    return parsed


def _check_not_index_page(cfg: WikisourceConfig, parsed: dict[str, Any], *, label: str) -> None:
    cats = _category_names(parsed.get("categories"))
    wt = str(parsed.get("wikitext") or "")
    if (cats & cfg.disambig_cats) or "{{disambig" in wt.lower():
        raise InvalidRequest(f"{label}是消歧义页，请选择具体作品或留书单")
    if (cats & cfg.version_cats) or "{{versions" in wt.lower():
        raise InvalidRequest(f"{label}是版本索引页，请选择具体版本或留书单")


def _format_chapter_heading(cfg: WikisourceConfig, idx: int, label: str) -> str:
    clean = re.sub(r"\s+", " ", label).strip()
    if cfg.chapter_prefix_zh:
        return clean if CHAPTER_HEAD_ZH_RE.match(clean) else f"第{idx}篇 {clean}"
    return clean if CHAPTER_HEAD_EN_RE.match(clean) else f"Chapter {idx}: {clean}"


def _fetch_multi_chapter(
    cfg: WikisourceConfig, index_title: str, raw_links: list[ChapterLink],
    *, include_preface: bool = False, preface_text: str = "", api_get: ApiGetFn,
) -> tuple[str, int]:
    links = dedupe_chapter_links(raw_links)
    if not links:
        raise InvalidRequest("该多章节作品未识别出可获取的目录，可搜索单篇或留书单")
    if any(lk.is_redlink for lk in links):
        raise InvalidRequest("该多章节作品目录存在缺失章节（红链），为避免残篇冒充整本，请搜单篇或留书单")
    if len(links) > MAX_MULTI_CHAPTERS:
        raise InvalidRequest(
            f"该作品目录共 {len(links)} 篇，超出单次带回上限（{MAX_MULTI_CHAPTERS} 篇），"
            "为避免误将目录冒充整本，可搜具体单篇或留书单"
        )
    parts: list[str] = []
    total_bytes = 0
    if include_preface and len(re.sub(r"\s+", "", preface_text)) >= MIN_BODY_CHARS:
        preface_head = "序言" if cfg.chapter_prefix_zh else "Preface"
        parts.append(f"{preface_head}\n\n{preface_text}")
        total_bytes += len(preface_text.encode("utf-8"))
    for idx, lk in enumerate(links, 1):
        time.sleep(0.08)
        ch_parsed = _parse_page(cfg, api_get, title=lk.title)
        _check_not_index_page(cfg, ch_parsed, label=f"章节《{lk.label}》")
        cp = WikisourceHTMLParser(page_title=str(ch_parsed.get("title") or lk.title))
        cp.feed(str(ch_parsed.get("text") or ""))
        if (cp.has_summary and dedupe_chapter_links(cp.chapter_links)) or len(cp.toc_section_links) >= 2:
            raise InvalidRequest(f"《{index_title}》包含多层嵌套目录（{lk.label}），暂不支持整本带回，可搜单篇或留书单")
        body = validate_clean_text(cp.extract_text(), label=f"章节《{lk.label}》")
        block = f"{_format_chapter_heading(cfg, idx, lk.label)}\n\n{body}"
        total_bytes += len(block.encode("utf-8"))
        if total_bytes > MAX_BOOK_TEXT_BYTES:
            raise InvalidRequest(f"《{index_title}》正文总体积超出单次带回上限，可按单篇取回或留书单")
        parts.append(block)
    return "\n\n".join(parts), len(parts)


def _select_chapter_links(parser: WikisourceHTMLParser) -> tuple[list[ChapterLink] | None, bool]:
    """依据客观页面结构判断目录。返回 (chapter_links_or_None, include_preface)。"""
    if parser.has_summary and parser.chapter_links:
        return parser.chapter_links, parser.has_inline_section_links
    if len(parser.toc_section_links) >= 2:
        return parser.toc_section_links, False
    total, link_chars = parser.body_total_chars, parser.body_link_chars
    ratio = (link_chars / total) if total > 0 else 0.0
    if len(parser.subpage_links) >= 2 and (total == 0 or ratio >= 0.45 or (total - link_chars) < 600):
        return parser.subpage_links, False
    if parser.body_work_link_count >= 5 and total > 0 and ratio >= 0.55:
        raise InvalidRequest("该页面主要是目录或作品链接索引，缺少完整正文，可搜索具体单篇或留下书单")
    return None, False


def fetch_wikisource(cfg: WikisourceConfig, work_id: str, *, api_get: ApiGetFn) -> dict[str, Any]:
    match = PAGE_ID_RE.match((work_id or "").strip())
    if not match:
        raise InvalidRequest(f"只能使用{cfg.label}的作品编号（page:数字）取书，不接受任意网址")
    parsed = _parse_page(cfg, api_get, pageid=int(match.group(1)))
    _check_not_index_page(cfg, parsed, label="该页面")

    actual_pageid = int(parsed["pageid"])
    title = str(parsed.get("title") or f"作品 {actual_pageid}").strip()
    revision = str(parsed.get("revid") or "").strip()
    meta = _extract_header_meta(str(parsed.get("wikitext") or ""))
    parser = WikisourceHTMLParser(page_title=title)
    parser.feed(str(parsed.get("text") or ""))

    dir_links, include_preface = _select_chapter_links(parser)
    if dir_links is not None:
        preface_text = parser.extract_text() if include_preface else ""
        body, ch_count = _fetch_multi_chapter(
            cfg, title, dir_links, include_preface=include_preface, preface_text=preface_text, api_get=api_get,
        )
        kind = "collection"
        edition_label = f"rev.{revision} · {ch_count} 篇合集" if revision else f"{ch_count} 篇合集"
        proc_note = f"整理为 UTF-8 纯文本合集（共 {ch_count} 篇），略去版式、异文提示及脚注。"
    else:
        body = validate_clean_text(parser.extract_text())
        ch_count, kind = 1, "single"
        edition_label = f"rev.{revision} · 单篇" if revision else "单篇"
        proc_note = "整理为 UTF-8 纯文本单篇，略去版式、异文提示及脚注。"

    url = f"{cfg.site_base}/w/index.php?oldid={revision}" if revision else f"{cfg.site_base}/?curid={actual_pageid}"
    head_line = f"{meta['author']}《{title}》 · {cfg.label}贡献者" if meta["author"] else f"《{title}》 · {cfg.label}贡献者"
    attribution = f"{head_line}\n{url}\n{proc_note}\n{cfg.license_text}"
    return {
        "source": cfg.source_id, "work_id": f"page:{actual_pageid}", "format": "txt",
        "title": title, "author": meta["author"], "revision": revision,
        "edition_label": edition_label, "raw_bytes": body.encode("utf-8"),
        "attribution": attribution, "chapter_count": ch_count, "kind": kind,
    }
