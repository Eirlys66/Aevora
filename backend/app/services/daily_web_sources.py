"""网页工具内部的顺序路由、响应适配与倒数排名融合。"""
from __future__ import annotations

import json
import logging
import re
from time import monotonic
from urllib.parse import urlsplit

from ..errors import InvalidRequest, UpstreamFailure

log = logging.getLogger(__name__)
SEARCH_PATH = "/v1/tools/search"
FETCH_PATH = "/v1/tools/fetch"
_OPERATORS = re.compile(r'["“”]|(?:^|\s)[-!+~]|(?:site|lang|before|after|filetype|intitle|inurl):|\bOR\b', re.I)
_SITE = re.compile(r'(?<!\S)site:((?:[a-z0-9-]+\.)+[a-z0-9-]+)(?=\s|$)', re.I)


def _plan(provider, body):
    name = provider["name"]
    if name == "deepseek":
        return (FETCH_PATH if "url" in body else SEARCH_PATH), body
    if "url" in body:
        if name == "searxng":
            raise InvalidRequest("SearXNG 仅支持搜索，当前无法读取正文")
        return "/extract", {"urls": [body["url"]], "extract_depth": "basic", "format": "markdown"}
    query = body["query"]
    domain = _SITE.search(query) if name == "tavily" else None
    if domain:
        query = _SITE.sub("", query, count=1).strip()
    if not query or _OPERATORS.search(query):
        raise InvalidRequest("所选来源无法保证这些检索条件，未放宽条件搜索")
    if name == "searxng":
        if body["need_content"]:
            raise InvalidRequest("SearXNG 不能提供搜索正文")
        return "/search", {"q": query, "format": "json"}
    request = {"query": query, "search_depth": "basic", "max_results": min(20, body["count"]),
               "include_raw_content": body["need_content"]}
    if domain:
        request["include_domains"] = [domain.group(1).lower()]
    return "/search", request


def _text(item, key):
    value = item.get(key)
    return value.strip() if isinstance(value, str) else ""


def _adapt(name, payload, request, body):
    if name == "deepseek":
        return payload
    rows = payload.get("results")
    if not isinstance(rows, list):
        raise UpstreamFailure("网页来源响应格式无效")
    if "url" in body:
        if not rows or not isinstance(rows[0], dict):
            raise UpstreamFailure("Tavily 未能提取网页正文")
        return {"title": _text(rows[0], "title"), "content": _text(rows[0], "raw_content")}
    domain = request.get("include_domains", [None])[0]
    results = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        url = _text(row, "url")
        try:
            parsed = urlsplit(url)
            host = parsed.hostname
        except ValueError:
            continue
        if not host or parsed.scheme not in ("http", "https") or parsed.username is not None:
            continue
        if domain and not (host == domain or host.endswith("." + domain)):
            continue
        title = _text(row, "title")
        if not title:
            continue
        results.append({"url": url, "title": title, "summary": _text(row, "content"),
                        "content": _text(row, "raw_content"), "site_name": host})
    return {"results": results}


def _fuse(groups, key, body):
    scores, items = {}, {}
    for group in groups:
        for rank, row in enumerate(group, 1):
            url = key(row["url"])
            scores[url] = scores.get(url, 0) + 1 / (60 + rank)
            if url not in items:
                items[url] = row
            else:
                first = items[url]
                first["sources"].extend(row["sources"])
                for field in ("title", "summary", "content"):
                    if not first.get(field) and row.get(field):
                        first[field] = row[field]
                        if field == "content":
                            first["content_truncated"] = row["content_truncated"]
    # When a page body was requested, a snippet must not displace a readable page.
    def rank(k):
        item = items[k]
        usable = bool(item["title"] and item["summary"])
        readable = not body["need_content"] or bool(item.get("content", "").strip())
        return readable, usable, scores[k]

    return [items[k] for k in sorted(items, key=rank, reverse=True)[:body["count"]]]


def _enough(result, request, body):
    if "url" in body:
        return bool(result["content"].strip())
    minimum = 1 if "include_domains" in request else min(body["count"], 2)
    valid = sum(bool(r["title"] and r["summary"] and (not body["need_content"] or r.get("content", "").strip()))
                for r in result["results"])
    return valid >= minimum


def _bound_results(result, notices):
    # Budget the rendered records as a whole, keeping links intact.
    used = 0
    for index, row in enumerate(result["results"]):
        used += len(json.dumps(row, ensure_ascii=False))
        if used > 32_000:
            del result["results"][index:]
            result["returned"] = index
            notices.append("网页结果达到总长度限制，已省略后续条目")
            break


def run(config, body, *, post, render, key, timeout):
    deadline = monotonic() + timeout
    providers = config["providers"]
    groups, attempts, notices = [], [], []
    reason = "primary"
    result = None
    for i, provider in enumerate(providers):
        name = provider["name"]
        more = i + 1 < len(providers)
        try:
            path, request = _plan(provider, body)
        except InvalidRequest:
            if not more:
                raise
            reason = "unsupported"
            notices.append("首选来源不支持所需条件，直接使用 DeepSeek")
            continue
        start = monotonic()
        remaining = deadline - start
        if remaining <= 0:
            if result is None:
                raise UpstreamFailure("网页请求总时间已用完")
            notices.append("已用完请求时间，未补查")
            break
        budget = remaining / 2 if more else remaining
        attempt = {"source": name, "reason": reason, "status": "error", "returned": 0}
        attempts.append(attempt)
        try:
            raw = post({**provider, "timeout": budget}, path, request)
            current = render(_adapt(name, raw, request, body), body)
            if "results" in current:
                for row in current["results"]:
                    row["sources"] = [name]
                groups.append(current["results"])
            else:
                current["source"] = name
            enough = _enough(current, request, body)
            attempt.update(status="ok" if enough else "insufficient",
                           returned=current.get("returned", int(enough)))
            result = current
            if enough or not more:
                break
            reason = "insufficient"
            notices.append("首选来源有效结果不足，尝试补查")
        except UpstreamFailure as exc:
            reason = "upstream_error"
            code = exc.detail.get("provider_status")
            if code:
                attempt["status"] = str(code)
            message = f"{name}：{exc.message}"
            if code in (401, 403) and name != "deepseek":
                raise UpstreamFailure(f"{name} 拒绝访问，请检查凭据或接口权限", detail=exc.detail) from None
            if code in (402, 432, 433) and name == "tavily":
                message = "Tavily 额度或账户用量受限"
            if not more and not any(groups):
                raise UpstreamFailure("。".join([*notices, message]), detail=exc.detail) from None
            notices.append(message)
        finally:
            attempt["elapsed_ms"] = round((monotonic() - start) * 1000)
            log.info("网页请求 source=%s status=%s elapsed_ms=%s returned=%s reason=%s request=%s",
                     name, attempt["status"], attempt["elapsed_ms"], attempt["returned"], attempt["reason"], len(attempts))
    if result is None:
        raise UpstreamFailure("未取得网页结果")
    if len(groups) > 1 and any(groups):
        rows = _fuse(groups, key, body)
        result = {"query": body["query"], "results": rows, "returned": len(rows)}
    if "results" in result:
        _bound_results(result, notices)
    if body.get("need_content") and any(not r.get("content", "").strip() for r in result["results"]):
        notices.append("部分网页未取得正文，摘要不能代替原文")
    if notices:
        result["note"] = "。".join(filter(None, [*notices, result.get("note")]))
    result["attempts"] = attempts
    return result
