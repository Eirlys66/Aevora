"""网页来源配置。私有存储由 model_profiles 负责，出站时仅交付选中的连接。"""
from urllib.parse import urlparse

from .errors import InvalidRequest

DEFAULT_SEARCH_BASE_URL = "https://api.deepseek.com"
DEFAULT_SEARCH_COUNT = 5
MODES = ("deepseek", "hybrid", "alternative")
SOURCES = ("tavily", "searxng")


def _address(value):
    url = str(value or "").strip().rstrip("/")
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError:
        raise InvalidRequest("搜索接口地址无效") from None
    if (len(url) > 500 or not parsed.hostname or port == 0 or parsed.scheme not in ("http", "https")
            or any(c.isspace() or c in "\\?#@" for c in url)):
        raise InvalidRequest("搜索接口需填写有效的服务根地址，不能包含凭据、查询或片段")
    if parsed.scheme != "https" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise InvalidRequest("非本机搜索服务必须使用 HTTPS")
    return url


def _count(entry):
    n = entry.get("count")
    return n if type(n) is int and 1 <= n <= 50 else DEFAULT_SEARCH_COUNT


def _key(old, patch, field, clear):
    if patch.get(clear) is True:
        return ""
    value = str(patch.get(field) or "").strip() or str(old.get(field) or "").strip()
    if len(value) > 2000 or any(not 33 <= ord(c) <= 126 for c in value):
        raise InvalidRequest("搜索密钥格式无效")
    return value


def merge(old, patch):
    mode = patch.get("mode", old.get("mode", "deepseek"))
    source = patch.get("source", old.get("source", "tavily"))
    if mode not in MODES or source not in SOURCES:
        raise InvalidRequest("未知搜索模式或来源")
    base = _address(patch.get("base_url", old.get("base_url")) or DEFAULT_SEARCH_BASE_URL)
    searx = str(patch.get("searxng_url", old.get("searxng_url")) or "").strip()
    key = _key(old, patch, "api_key", "clear_credential")
    if key and not str(patch.get("api_key") or "").strip() and base != str(old.get("base_url") or "").rstrip("/"):
        raise InvalidRequest("更换 DeepSeek 地址时请重新填写或清除密钥")
    count = patch.get("count", old.get("count"))
    if count is None:
        count = DEFAULT_SEARCH_COUNT
    if type(count) is not int or not 1 <= count <= 50:
        raise InvalidRequest("默认结果条数必须是 1 到 50 之间的整数")
    return {"mode": mode, "source": source, "base_url": base, "api_key": key, "count": count,
            "searxng_url": _address(searx) if searx else "",
            "tavily_key": _key(old, patch, "tavily_key", "clear_tavily")}


def connections(entry):
    mode = entry.get("mode", "deepseek")
    source = entry.get("source", "tavily")
    if mode not in MODES or source not in SOURCES:
        return None
    providers = []
    try:
        if mode != "deepseek":
            if source == "tavily" and entry.get("tavily_key"):
                providers.append(dict(name=source, base_url="https://api.tavily.com", api_key=entry["tavily_key"]))
            elif source == "searxng" and entry.get("searxng_url"):
                providers.append(dict(name=source, base_url=_address(entry["searxng_url"])))
            else:
                return None  # 不因首选源配置缺失而默默转成全付费
        if mode != "alternative" and entry.get("api_key") and entry.get("base_url"):
            providers.append(dict(name="deepseek", base_url=_address(entry["base_url"]), api_key=entry["api_key"]))
    except InvalidRequest:
        return None
    if not providers:
        return None
    return {"providers": providers, "count": _count(entry),
            "can_fetch": any(p["name"] != "searxng" for p in providers)}


def view(entry):
    config = connections(entry)
    return {
        "configured": bool(config), "can_fetch": bool(config and config["can_fetch"]),
        "mode": entry.get("mode", "deepseek"), "source": entry.get("source", "tavily"),
        "searxng_url": entry.get("searxng_url", ""),
        "tavily_configured": bool(entry.get("tavily_key")),
        "base_url": str(entry.get("base_url") or DEFAULT_SEARCH_BASE_URL),
        "credential_configured": bool(str(entry.get("api_key") or "").strip()),
        "count": _count(entry), "default_count": DEFAULT_SEARCH_COUNT, "default_base_url": DEFAULT_SEARCH_BASE_URL,
    }
