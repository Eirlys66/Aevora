"""Thoth 开放获取学术专著适配器（punctum books / LSE Press）。

- 元数据检索走官方免 Key GraphQL API：https://api.thoth.pub/graphql（CC0 元数据）。
- 仅允许已实测无 WAF 验证码且返回有效 EPUB 的官方 CDN 白名单主机下载；
  排除 Open Book Publishers（CloudFront WAF 405）及仅提供 PDF 的条目。
- 流式下载限制 20 MB、禁跳转、校验 CC 许可与 ZIP 魔数，复用 Aevora EPUB 安全解析器。
"""

from __future__ import annotations

import html
import json
import re
from typing import Any
from urllib.parse import urlparse

import httpx

from ..errors import InvalidRequest

SOURCE_ID = "thoth_oa"
SOURCE_LABEL = "Thoth 开放专著（punctum / LSE Press）"
API_URL = "https://api.thoth.pub/graphql"
USER_AGENT = "AevoraBookshop/1.0 (https://github.com/Eirlys66/Aevora)"
LICENSE_NOTE = "Thoth 元数据为 CC0；正书版权按单本 Creative Commons 许可（每本随书附带许可链接）。"

PUBLISHER_IDS = (
    "9c41b13c-cecc-4f6a-a151-be4682915ef5",  # punctum books
    "5da5617c-306b-4f68-b60b-abc74faf49f8",  # LSE Press
)
ALLOWED_PUBLISHER_SET = frozenset(PUBLISHER_IDS)
ALLOWED_EPUB_HOSTS = frozenset({"books.punctumbooks.com", "books.press.lse.ac.uk"})
SEARCH_MODES = frozenset({"all", "title", "author"})
WORK_ID_RE = re.compile(r"^thoth:([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$", re.I)

TIMEOUT_SECONDS = 20.0
MAX_GRAPHQL_BYTES = 512 * 1024
MAX_EPUB_BYTES = 20 * 1024 * 1024
ZIP_MAGIC = b"PK\x03\x04"

SEARCH_QUERY = """
query($pubs: [Uuid!], $filter: String, $limit: Int!, $offset: Int!) {
  works(publishers: $pubs, workTypes: [MONOGRAPH], workStatus: ACTIVE, filter: $filter, limit: $limit, offset: $offset) {
    workId
    fullTitle
    shortAbstract
    doi
    license
    publicationDate
    imprint { publisher { publisherId publisherName } }
    contributions(limit: 4) { fullName contributionType }
    publications {
      publicationType
      locations { locationPlatform fullTextUrl }
    }
  }
  workCount(publishers: $pubs, workTypes: [MONOGRAPH], workStatus: ACTIVE, filter: $filter)
}
"""

DETAIL_QUERY = """
query($id: Uuid!) {
  work(workId: $id) {
    workId
    workType
    workStatus
    fullTitle
    shortAbstract
    doi
    license
    publicationDate
    imprint { publisher { publisherId publisherName } }
    contributions(limit: 6) { fullName contributionType }
    publications {
      publicationType
      locations { locationPlatform fullTextUrl }
    }
  }
}
"""


def _clean_text(value: str | None, *, max_len: int = 0) -> str:
    text = html.unescape(re.sub(r"<[^>]+>", "", value or ""))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_len] if max_len and len(text) > max_len else text


def _is_open_license(license_url: str | None) -> bool:
    clean = (license_url or "").strip().lower()
    return clean.startswith("https://creativecommons.org/") or clean.startswith("http://creativecommons.org/")


def _is_allowed_epub_url(url: str | None) -> bool:
    if not url:
        return False
    parsed = urlparse(url.strip())
    return parsed.scheme == "https" and parsed.netloc.lower() in ALLOWED_EPUB_HOSTS and parsed.path.lower().endswith(".epub")


def _pick_open_epub_url(work: dict[str, Any]) -> str:
    for pub in work.get("publications") or []:
        if not isinstance(pub, dict) or pub.get("publicationType") != "EPUB":
            continue
        for loc in pub.get("locations") or []:
            if not isinstance(loc, dict):
                continue
            url = str(loc.get("fullTextUrl") or "").strip()
            if _is_allowed_epub_url(url):
                return url
    return ""


def _author_summary(work: dict[str, Any]) -> str:
    contribs = work.get("contributions") or []
    names = [_clean_text(c.get("fullName")) for c in contribs if isinstance(c, dict) and c.get("fullName")]
    return "、".join(n for n in names if n)[:160]


def _graphql_post(query: str, variables: dict[str, Any]) -> dict[str, Any]:
    headers = {"User-Agent": USER_AGENT, "Content-Type": "application/json", "Accept": "application/json"}
    payload = {"query": query, "variables": variables}
    try:
        with httpx.stream(
            "POST", API_URL, json=payload, headers=headers,
            follow_redirects=False, timeout=TIMEOUT_SECONDS, trust_env=False,
        ) as resp:
            if resp.status_code == 429:
                raise InvalidRequest("Thoth 书目服务当前访问较忙，请稍后再试或先留书单")
            if 300 <= resp.status_code < 400:
                raise InvalidRequest("书源返回了跳转响应，已出于安全原因停止请求")
            resp.raise_for_status()
            buf = bytearray()
            for chunk in resp.iter_bytes(chunk_size=8192):
                buf.extend(chunk)
                if len(buf) > MAX_GRAPHQL_BYTES:
                    raise InvalidRequest("书源元数据响应超出安全大小上限")
        data = json.loads(buf.decode("utf-8"))
        if not isinstance(data, dict) or data.get("errors"):
            raise InvalidRequest("Thoth 未能返回有效书目数据，请稍后再试或先留书单")
        return data.get("data") or {}
    except InvalidRequest:
        raise
    except httpx.TimeoutException as exc:
        raise InvalidRequest("连接 Thoth 开放书目超时，请稍后再试或先留书单") from exc
    except (httpx.HTTPError, UnicodeDecodeError, ValueError, TypeError) as exc:
        raise InvalidRequest("Thoth 开放书目暂时无法访问，请稍后再试或先留书单") from exc


def _download_epub(url: str) -> bytes:
    if not _is_allowed_epub_url(url):
        raise InvalidRequest("该作品的 EPUB 下载地址不在已验证的开放 CDN 白名单内，可留下书单")
    headers = {"User-Agent": USER_AGENT, "Accept": "application/epub+zip,application/octet-stream"}
    try:
        with httpx.stream(
            "GET", url, headers=headers,
            follow_redirects=False, timeout=TIMEOUT_SECONDS, trust_env=False,
        ) as resp:
            if resp.headers.get("x-amzn-waf-action"):
                raise InvalidRequest("出版方 CDN 启用了人机验证，不能自动下载，可留下书单")
            if 300 <= resp.status_code < 400:
                raise InvalidRequest("EPUB 下载返回了跳转响应，已出于安全原因停止取书")
            if resp.status_code != 200:
                raise InvalidRequest(f"EPUB 文件暂不可获取（HTTP {resp.status_code}），可留书单")
            ct = (resp.headers.get("content-type") or "").lower()
            if ct.startswith("text/html"):
                raise InvalidRequest("出版方返回了网页而非 EPUB 文件，已停止导入")
            cl = resp.headers.get("content-length")
            if cl and cl.isdigit() and int(cl) > MAX_EPUB_BYTES:
                raise InvalidRequest("该 EPUB 文件超过单本 20 MB 安全上限，可留书单自行导入")
            buf = bytearray()
            for chunk in resp.iter_bytes(chunk_size=16384):
                buf.extend(chunk)
                if len(buf) > MAX_EPUB_BYTES:
                    raise InvalidRequest("该 EPUB 文件超过单本 20 MB 安全上限，可留书单自行导入")
        raw = bytes(buf)
        if not raw.startswith(ZIP_MAGIC):
            raise InvalidRequest("下载内容不是有效的 EPUB/ZIP 文件，已停止导入")
        return raw
    except InvalidRequest:
        raise
    except httpx.TimeoutException as exc:
        raise InvalidRequest("下载开放专著 EPUB 超时，请稍后再试或留书单") from exc
    except httpx.HTTPError as exc:
        raise InvalidRequest("下载开放专著 EPUB 失败，请稍后再试或留书单") from exc


def _hit_sort_key(item: dict[str, Any], clean_q: str, mode: str) -> tuple[int, int]:
    q_low = clean_q.lower()
    direct_rank = 0 if item["direct_bring"] else 1
    if mode == "author":
        mode_rank = 0 if q_low in item["author"].lower() else 1
    elif mode == "title":
        mode_rank = 0 if q_low in item["title"].lower() else 1
    else:
        mode_rank = 0
    return (direct_rank, mode_rank)


def _format_search_item(work: dict[str, Any]) -> dict[str, Any]:
    title = _clean_text(work.get("fullTitle"), max_len=200) or "Untitled"
    author = _author_summary(work)
    pub_name = _clean_text(((work.get("imprint") or {}).get("publisher") or {}).get("publisherName"))
    year = str(work.get("publicationDate") or "")[:4]
    lic = str(work.get("license") or "").strip()
    epub_url = _pick_open_epub_url(work)
    has_pdf = any(isinstance(p, dict) and p.get("publicationType") == "PDF" for p in (work.get("publications") or []))
    if epub_url and _is_open_license(lic):
        direct, hint = True, f"{pub_name or '开放出版社'} · 可以尝试带回 EPUB（以实际下载与解析为准）"
    elif not _is_open_license(lic):
        direct, hint = False, "未标明开放 Creative Commons 许可，暂不自动带回，可留书单"
    elif has_pdf:
        direct, hint = False, "该专著暂仅提供 PDF（无已验证开放 EPUB），可留书单"
    else:
        direct, hint = False, "暂无已验证开放 EPUB 直链，可留书单"
    summary_parts = [p for p in (pub_name, year, _clean_text(work.get("shortAbstract"), max_len=90)) if p]
    return {
        "source": SOURCE_ID, "work_id": f"thoth:{str(work.get('workId') or '').lower()}",
        "title": title, "author": author, "summary": " · ".join(summary_parts)[:140],
        "formats": ["epub"] if direct else ["pdf"] if has_pdf else [],
        "direct_bring": direct, "bring_hint": hint,
    }


def search_thoth_oa(query: str, *, search_mode: str = "all", page: int = 1, limit: int = 6) -> dict[str, Any]:
    clean_q = (query or "").strip()
    if not clean_q or len(clean_q) > 120:
        raise InvalidRequest("请输入 1–120 字的检索关键词、书名或作者")
    mode = (search_mode or "all").strip().lower()
    if mode not in SEARCH_MODES:
        raise InvalidRequest("search_mode 仅支持 all、title 或 author")
    safe_page = max(1, min(int(page), 20))
    safe_limit = max(1, min(int(limit), 10))
    offset = (safe_page - 1) * safe_limit

    data = _graphql_post(SEARCH_QUERY, {
        "pubs": list(PUBLISHER_IDS), "filter": clean_q, "limit": safe_limit, "offset": offset,
    })
    total_hits = int(data.get("workCount") or 0)
    raw_works = [w for w in (data.get("works") or []) if isinstance(w, dict) and w.get("workId")]
    items = [_format_search_item(w) for w in raw_works]
    items.sort(key=lambda it: _hit_sort_key(it, clean_q, mode))
    search_note = ""
    if mode in {"author", "title"}:
        search_note = "Thoth 接口联合匹配书名、作者与简介，已在当前页内优先排列匹配项"
    return {
        "source": SOURCE_ID, "source_label": SOURCE_LABEL,
        "query": clean_q, "search_mode": mode, "matched_author": "",
        "fallback_used": mode in {"author", "title"}, "search_note": search_note,
        "page": safe_page, "limit": safe_limit, "total_hits": total_hits,
        "has_more": bool(raw_works) and (offset + len(raw_works) < total_hits) and safe_page < 20,
        "items": items,
    }


def fetch_thoth_oa(work_id: str) -> dict[str, Any]:
    match = WORK_ID_RE.match((work_id or "").strip())
    if not match:
        raise InvalidRequest("只能使用 Thoth 作品编号（thoth:UUID）取书，不接受任意网址")
    uuid = match.group(1).lower()
    data = _graphql_post(DETAIL_QUERY, {"id": uuid})
    work = data.get("work")
    if not isinstance(work, dict) or not work.get("workId"):
        raise InvalidRequest("未在 Thoth 开放书目中找到该作品")
    if work.get("workType") != "MONOGRAPH" or work.get("workStatus") != "ACTIVE":
        raise InvalidRequest("该条目不是有效的开放获取专著，请换一本或留书单")
    pub_info = ((work.get("imprint") or {}).get("publisher") or {})
    if str(pub_info.get("publisherId") or "").lower() not in ALLOWED_PUBLISHER_SET:
        raise InvalidRequest("该出版社尚未列入可自动下载白名单（如存在人机验证），可留书单")
    lic = str(work.get("license") or "").strip()
    if not _is_open_license(lic):
        raise InvalidRequest("该作品未标明开放 Creative Commons 许可，暂不自动带回，可留书单")
    epub_url = _pick_open_epub_url(work)
    if not epub_url:
        raise InvalidRequest("该专著暂无已验证开放 EPUB 直链（可能仅提供 PDF），可留书单")

    raw_bytes = _download_epub(epub_url)
    title = _clean_text(work.get("fullTitle"), max_len=200) or uuid
    author = _author_summary(work)
    pub_name = _clean_text(pub_info.get("publisherName")) or "Thoth OA"
    year = str(work.get("publicationDate") or "")[:4]
    doi = str(work.get("doi") or "").strip()
    edition = f"{pub_name} · EPUB" + (f" · {year}" if year else "")
    attribution_lines = [
        f"{author} · 《{title}》" if author else f"《{title}》",
        f"出版社：{pub_name}" + (f"（{year}）" if year else ""),
        f"DOI：{doi}" if doi else "",
        f"许可：{lic}",
        f"来源：{epub_url}",
        LICENSE_NOTE,
    ]
    return {
        "source": SOURCE_ID, "work_id": f"thoth:{uuid}", "format": "epub",
        "title": title, "author": author, "revision": doi or uuid[:8],
        "edition_label": edition, "raw_bytes": raw_bytes,
        "attribution": "\n".join(line for line in attribution_lines if line),
        "chapter_count": 0, "kind": "monograph",
    }
