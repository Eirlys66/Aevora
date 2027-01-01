"""中/英文维基文库（zh/en.wikisource.org）动态检索与取书适配器。

共享引擎位于 reading_source_wikisource.py；保留 _api_get_json、_validate_clean_text、
MAX_SEARCH_BYTES、API_URL 与 httpx 供现有测试直接兼容调用与打桩。
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from ..errors import InvalidRequest
from .reading_source_wikisource import (
    MAX_BOOK_TEXT_BYTES,
    MAX_MULTI_CHAPTERS,
    MAX_PAGE_BYTES,
    MAX_SEARCH_BYTES,
    WikisourceConfig,
    fetch_wikisource,
    search_wikisource,
)
from .reading_source_zh_wikisource_html import (
    normalize_text as _normalize_text,
    validate_clean_text as _validate_clean_text,
)

SOURCE_ID = "zh_wikisource"
SOURCE_LABEL = "中文维基文库"
API_URL = "https://zh.wikisource.org/w/api.php"
EN_SOURCE_ID = "en_wikisource"
EN_SOURCE_LABEL = "英文维基文库"
EN_API_URL = "https://en.wikisource.org/w/api.php"
USER_AGENT = "AevoraBookshop/1.0 (https://github.com/Eirlys66/Aevora)"
LICENSE_TEXT = "原作公有领域；整理版与页面贡献署名 CC BY-SA 4.0（https://creativecommons.org/licenses/by-sa/4.0/）"
TIMEOUT_SECONDS = 12.0

ZH_CONFIG = WikisourceConfig(
    source_id=SOURCE_ID, label=SOURCE_LABEL, api_url=API_URL,
    site_base="https://zh.wikisource.org", license_text=LICENSE_TEXT,
    author_lookup="category",
    disambig_cats=frozenset({"消歧义", "消歧義"}),
    version_cats=frozenset({"版本页", "版本頁"}),
    chapter_prefix_zh=True,
)
EN_CONFIG = WikisourceConfig(
    source_id=EN_SOURCE_ID, label=EN_SOURCE_LABEL, api_url=EN_API_URL,
    site_base="https://en.wikisource.org",
    license_text="原作公有领域；整理版与页面贡献署名 CC BY-SA 4.0（https://creativecommons.org/licenses/by-sa/4.0/）",
    author_lookup="author_links",
    disambig_cats=frozenset({"Disambiguation_pages", "Disambiguation pages"}),
    version_cats=frozenset({"Versions_pages", "Versions pages"}),
    chapter_prefix_zh=False,
)


def _request_api_json(api_url: str, label: str, params: dict[str, Any], *, max_bytes: int = MAX_PAGE_BYTES) -> dict[str, Any]:
    headers = {"User-Agent": USER_AGENT, "Accept-Encoding": "gzip"}
    query = {**params, "format": "json", "formatversion": 2}
    try:
        with httpx.stream(
            "GET", api_url, params=query, headers=headers,
            follow_redirects=False, timeout=TIMEOUT_SECONDS, trust_env=False,
        ) as resp:
            if resp.status_code == 429:
                wait = resp.headers.get("Retry-After", "").strip()
                tip = f"（建议 {wait} 秒后重试）" if wait else ""
                raise InvalidRequest(f"{label}当前访问较忙{tip}，可以稍后再试或先留书单")
            if 300 <= resp.status_code < 400:
                raise InvalidRequest("书源返回了跳转响应，已出于安全原因停止取书")
            resp.raise_for_status()
            buf = bytearray()
            for chunk in resp.iter_bytes(chunk_size=8192):
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    raise InvalidRequest("书源返回内容超出安全大小上限")
        data = json.loads(buf.decode("utf-8"))
        if not isinstance(data, dict):
            raise InvalidRequest("书源返回的数据格式异常")
        if "error" in data:
            info = str((data["error"] or {}).get("info") or "请求未被接受")
            raise InvalidRequest(f"{label}未返回内容：{info[:80]}")
        return data
    except InvalidRequest:
        raise
    except httpx.TimeoutException as exc:
        raise InvalidRequest(f"连接{label}超时，请稍后再试或先留书单") from exc
    except (httpx.HTTPError, UnicodeDecodeError, ValueError, TypeError) as exc:
        raise InvalidRequest(f"{label}暂时未能取书，可以稍后再试或先留书单") from exc


def _api_get_json(params: dict[str, Any], *, max_bytes: int = MAX_PAGE_BYTES) -> dict[str, Any]:
    return _request_api_json(API_URL, SOURCE_LABEL, params, max_bytes=max_bytes)


def _en_api_get_json(params: dict[str, Any], *, max_bytes: int = MAX_PAGE_BYTES) -> dict[str, Any]:
    return _request_api_json(EN_API_URL, EN_SOURCE_LABEL, params, max_bytes=max_bytes)


def search_zh_wikisource(query: str, *, search_mode: str = "all", page: int = 1, limit: int = 6) -> dict[str, Any]:
    return search_wikisource(
        ZH_CONFIG, query, search_mode=search_mode, page=page, limit=limit,
        api_get=lambda p, **kw: _api_get_json(p, **kw),
    )


def fetch_zh_wikisource(work_id: str) -> dict[str, Any]:
    return fetch_wikisource(ZH_CONFIG, work_id, api_get=lambda p, **kw: _api_get_json(p, **kw))


def search_en_wikisource(query: str, *, search_mode: str = "all", page: int = 1, limit: int = 6) -> dict[str, Any]:
    return search_wikisource(
        EN_CONFIG, query, search_mode=search_mode, page=page, limit=limit,
        api_get=lambda p, **kw: _en_api_get_json(p, **kw),
    )


def fetch_en_wikisource(work_id: str) -> dict[str, Any]:
    return fetch_wikisource(EN_CONFIG, work_id, api_get=lambda p, **kw: _en_api_get_json(p, **kw))
