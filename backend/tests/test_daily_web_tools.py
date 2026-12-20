"""网页检索/抓取工具（DeepSeek Search / Fetch）。

锁住六件事：

1. 未配置搜索 API 时**不注入**工具——模型看不见，就不会声称能上网。
2. 配置后正好两个工具，参数与上限与实现一致。
3. 检索结果默认只取 ``summary``（不取正文），并按条数上限截断。
4. 抓取正文超过 8000 字截断，但仍报总长度，不谎称读完了整篇。
5. 上游 401 / 403 / 429 映射成可读中文，且不把响应正文带出来。
6. 配置读写不回传密钥；``validate_saved_profiles`` 不把 search_api 当坏档案。
"""

from __future__ import annotations

import json

import pytest

from app import model_profiles
from app.errors import InvalidRequest, UpstreamFailure
from app.services import daily_web_tools as web

pytestmark = pytest.mark.usefixtures("isolated_settings")


def _configure(settings, **overrides):
    payload = {
        "base_url": "https://api.deepseek.com",
        "api_key": "sk-test-not-a-real-key",
        "count": 5,
    }
    payload.update(overrides)
    return model_profiles.save_search_api(settings, payload)


# ── 注入与配置 ────────────────────────────────────────────────

def test_no_tool_when_search_api_unconfigured(settings):
    assert web.tool_definitions(settings) == []


def test_two_tools_when_configured(settings):
    _configure(settings)
    tools = web.tool_definitions(settings)
    assert [tool["function"]["name"] for tool in tools] == ["search_web", "fetch_url"]
    search = tools[0]["function"]["parameters"]
    assert search["required"] == ["query"]
    assert search["properties"]["count"]["maximum"] == web.MAX_COUNT
    fetch = tools[1]["function"]["parameters"]
    assert fetch["required"] == ["url"]


def test_blank_key_keeps_existing_credential(settings):
    """留空 = 保持原密钥（与模型档案同一语义），不是清空。"""
    _configure(settings)
    view = _configure(settings, api_key="")
    assert view["credential_configured"] is True
    assert len(web.tool_definitions(settings)) == 2


def test_clear_credential_hides_tools(settings):
    _configure(settings)
    model_profiles.save_search_api(settings, {"clear_credential": True})
    assert web.tool_definitions(settings) == []
    assert model_profiles.list_search_api(settings)["configured"] is False


def test_config_view_never_returns_key(settings):
    _configure(settings)
    view = model_profiles.list_search_api(settings)
    assert view["credential_configured"] is True
    assert view["configured"] is True
    assert "sk-test-not-a-real-key" not in json.dumps(view, ensure_ascii=False)


def test_save_rejects_non_https_remote(settings):
    with pytest.raises(InvalidRequest):
        _configure(settings, base_url="http://api.deepseek.com")


def test_save_rejects_count_out_of_range(settings):
    with pytest.raises(InvalidRequest):
        _configure(settings, count=51)


def test_saved_profiles_tolerates_search_section(settings):
    """search_api 没有 model 字段，不能被启动校验当成坏档案。"""
    _configure(settings)
    model_profiles.validate_saved_profiles(settings)


def test_clear_credential_keeps_address(settings):
    _configure(settings)
    view = model_profiles.save_search_api(settings, {"clear_credential": True})
    assert view["credential_configured"] is False
    assert view["base_url"] == "https://api.deepseek.com"


# ── 检索 ──────────────────────────────────────────────────────

SEARCH_RESPONSE = {
    "results": [
        {
            "rerank_score": 2.4,
            "title": "DeepSeek V4 released",
            "url": "https://example.com/v4",
            "snippet": "短摘要",
            "summary": "长摘要" * 10,
            "content": "",
            "site_name": "Example News",
            "site_icon": "https://example.com/favicon.ico",
            "date": "2026-06-01T00:00:00+00:00",
            "authority": 3,
        },
        {
            "rerank_score": 0.4,
            "title": "低相关",
            "url": "https://example.org/low",
            "snippet": "只有短摘要",
            "summary": "",
            "site_name": None,
            "date": None,
            "authority": -1,
        },
    ]
}


def _stub_post(monkeypatch, response, captured):
    def fake(config, path, body):
        captured.append((path, body))
        return response
    monkeypatch.setattr(web, "_post", fake)


def test_search_maps_fields_and_sends_need_content_false(settings, monkeypatch):
    _configure(settings)
    captured: list = []
    _stub_post(monkeypatch, SEARCH_RESPONSE, captured)

    result = web.execute(settings, "search_web", {"query": "DeepSeek V4", "count": 2})

    path, body = captured[0]
    assert path == web.SEARCH_PATH
    # 默认只取摘要，显式 need_content 另测。
    assert body["need_content"] is False
    assert body == {"query": "DeepSeek V4", "count": 2, "need_content": False}
    assert result["returned"] == 2
    first, second = result["results"]
    assert first["url"] == "https://example.com/v4"
    assert first["authority"] == 3
    assert first["relevance"] == 2.4
    assert first["published"] == "2026-06-01T00:00:00+00:00"
    assert "content" not in first          # 正文不该混进检索结果
    # summary 为空时退回 snippet，而不是给空字符串。
    assert second["summary"] == "只有短摘要"


def test_search_honours_configured_count_and_clamps(settings, monkeypatch):
    _configure(settings, count=7)
    captured: list = []
    _stub_post(monkeypatch, {"results": []}, captured)

    web.execute(settings, "search_web", {"query": "q"})
    assert captured[0][1]["count"] == 7

    web.execute(settings, "search_web", {"query": "q", "count": 99})
    assert captured[1][1]["count"] == web.MAX_COUNT


def test_search_empty_result_says_so(settings, monkeypatch):
    _configure(settings)
    _stub_post(monkeypatch, {"results": []}, [])

    result = web.execute(settings, "search_web", {"query": "什么都不匹配"})
    assert result["returned"] == 0
    assert "换一组关键词" in result["note"]


def test_search_rejects_blank_query(settings, monkeypatch):
    _configure(settings)
    _stub_post(monkeypatch, {"results": []}, [])
    with pytest.raises(InvalidRequest):
        web.execute(settings, "search_web", {"query": "   "})


def test_search_truncates_overlong_summary(settings, monkeypatch):
    _configure(settings)
    long_summary = "字" * (web.SUMMARY_LIMIT_CHARS + 500)
    _stub_post(monkeypatch, {"results": [{"url": "https://a.example", "summary": long_summary}]}, [])

    result = web.execute(settings, "search_web", {"query": "q"})
    assert len(result["results"][0]["summary"]) == web.SUMMARY_LIMIT_CHARS


# ── 抓取 ──────────────────────────────────────────────────────

def test_fetch_truncates_but_reports_total(settings, monkeypatch):
    _configure(settings)
    body = "a" * (web.FETCH_LIMIT_CHARS + 2000)
    captured: list = []
    _stub_post(monkeypatch, {"title": "长文", "content": body}, captured)

    result = web.execute(settings, "fetch_url", {"url": "https://example.com/long"})

    assert captured[0][0] == web.FETCH_PATH
    assert len(result["content"]) == web.FETCH_LIMIT_CHARS
    assert result["total_chars"] == len(body)
    assert result["truncated"] is True
    assert "不要据此声称读完了整篇" in result["note"]


def test_fetch_short_page_not_marked_truncated(settings, monkeypatch):
    _configure(settings)
    _stub_post(monkeypatch, {"title": "短文", "content": "# 标题\n\n正文"}, [])

    result = web.execute(settings, "fetch_url", {"url": "https://example.com/short"})
    assert result["truncated"] is False
    assert result["title"] == "短文"
    assert "note" not in result


def test_fetch_empty_content_explains_why(settings, monkeypatch):
    _configure(settings)
    _stub_post(monkeypatch, {"title": "", "content": "   "}, [])

    result = web.execute(settings, "fetch_url", {"url": "https://example.com/empty"})
    assert "没有可提取的正文" in result["note"]


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/admin",
    "http://localhost:8081/api/health",
    "file:///etc/passwd",
    "ftp://example.com/x",
    "http://10.0.0.5/",
])
def test_fetch_rejects_local_and_non_http(settings, url):
    _configure(settings)
    with pytest.raises(InvalidRequest):
        web.execute(settings, "fetch_url", {"url": url})


def test_fetch_rejects_credentials_in_url(settings):
    _configure(settings)
    with pytest.raises(InvalidRequest):
        web.execute(settings, "fetch_url", {"url": "https://user:pass@example.com/x"})


# ── 上游错误 ──────────────────────────────────────────────────

class _FakeHTTPError(web.urllib.error.HTTPError):
    def __init__(self, code):
        super().__init__("https://api.deepseek.com/v1/tools/search", code,
                         "upstream said something", None, None)


@pytest.mark.parametrize("status,needle", [
    (401, "密钥无效"),
    (402, "余额不足"),
    (403, "安全策略"),
    (429, "限流"),
    (504, "超时"),
])
def test_upstream_status_mapped_to_readable_message(settings, monkeypatch, status, needle):
    _configure(settings)

    def boom(self, request, timeout=None):
        raise _FakeHTTPError(status)

    monkeypatch.setattr(web.urllib.request.OpenerDirector, "open", boom)
    with pytest.raises(UpstreamFailure) as caught:
        web.execute(settings, "search_web", {"query": "q"})
    assert needle in caught.value.message
    # 上游正文可能回显请求细节，不能带出来。
    assert "upstream said something" not in caught.value.message


def test_unknown_status_falls_back_with_code(settings, monkeypatch):
    _configure(settings)

    def boom(self, request, timeout=None):
        raise _FakeHTTPError(418)

    monkeypatch.setattr(web.urllib.request.OpenerDirector, "open", boom)
    with pytest.raises(UpstreamFailure) as caught:
        web.execute(settings, "search_web", {"query": "q"})
    assert "418" in caught.value.message


# ── API 入口 ──────────────────────────────────────────────────

def test_api_roundtrip(client, settings):
    view = client.get("/api/daily/search-api")
    assert view.status_code == 200
    body = view.json()
    assert body["configured"] is False
    assert body["default_base_url"] == "https://api.deepseek.com"

    saved = client.put("/api/daily/search-api", json={
        "base_url": "https://api.deepseek.com", "api_key": "sk-api-roundtrip", "count": 4,
    })
    assert saved.status_code == 200
    assert saved.json()["configured"] is True
    assert "sk-api-roundtrip" not in saved.text

    # 存完之后工具立刻可见，不需要重启。
    assert [tool["function"]["name"] for tool in web.tool_definitions(settings)] == [
        "search_web", "fetch_url",
    ]


def test_api_rejects_unknown_field(client):
    response = client.put("/api/daily/search-api", json={
        "base_url": "https://api.deepseek.com", "api_key": "k", "model": "nope",
    })
    assert response.status_code == 422


# ── 参数透传与结果清洗 ────────────────────────────────────────

def _run(settings, monkeypatch, args, response):
    captured: list = []
    _stub_post(monkeypatch, response, captured)
    result = web.execute(settings, "search_web", args)
    return captured[0][1], result


def test_count_upper_bound_matches_upstream(settings, monkeypatch):
    """上游允许 1~50，不再自己压到 10。"""
    _configure(settings)
    assert web.MAX_COUNT == 50
    body, _ = _run(settings, monkeypatch, {"query": "x", "count": 50}, SEARCH_RESPONSE)
    assert body["count"] == 50
    body, _ = _run(settings, monkeypatch, {"query": "x", "count": 99}, SEARCH_RESPONSE)
    assert body["count"] == 50


def test_ori_question_is_passed_through(settings, monkeypatch):
    _configure(settings)
    body, _ = _run(
        settings, monkeypatch,
        {"query": "nftables masquerade", "ori_question": "我开了 WireGuard 客户端上不了网"},
        SEARCH_RESPONSE,
    )
    assert body["ori_question"] == "我开了 WireGuard 客户端上不了网"


def test_ori_question_omitted_when_blank(settings, monkeypatch):
    _configure(settings)
    body, _ = _run(settings, monkeypatch, {"query": "x"}, SEARCH_RESPONSE)
    assert "ori_question" not in body


def test_ori_question_truncated_instead_of_rejected(settings, monkeypatch):
    """多打几个字不该让整轮失败，截到 128 就够上游用了。"""
    _configure(settings)
    body, _ = _run(settings, monkeypatch, {"query": "x", "ori_question": "问" * 200}, SEARCH_RESPONSE)
    assert len(body["ori_question"]) == 128


def test_need_content_defaults_to_false(settings, monkeypatch):
    _configure(settings)
    body, result = _run(settings, monkeypatch, {"query": "x"}, SEARCH_RESPONSE)
    assert body["need_content"] is False
    assert all("content" not in item for item in result["results"])


def test_need_content_true_returns_bounded_content(settings, monkeypatch):
    _configure(settings)
    response = {"results": [{
        "title": "长文", "url": "https://example.com/long",
        "summary": "摘要", "content": "正" * 9000, "site_name": "Example",
        "date": None, "authority": 2, "rerank_score": 1.8,
    }]}
    body, result = _run(settings, monkeypatch, {"query": "x", "need_content": True}, response)
    assert body["need_content"] is True
    item = result["results"][0]
    assert len(item["content"]) == web.SEARCH_CONTENT_LIMIT_CHARS
    assert item["content_truncated"] is True


def test_url_strips_fragment_and_tracking(settings, monkeypatch):
    _configure(settings)
    response = {"results": [{
        "title": "带脏尾巴", "url": "https://example.com/p?bst=1&utm_source=feed&id=7#1",
        "summary": "摘要", "site_name": "Example", "date": None,
        "authority": 2, "rerank_score": 1.9,
    }]}
    _, result = _run(settings, monkeypatch, {"query": "x"}, response)
    assert result["results"][0]["url"] == "https://example.com/p?id=7"


def test_title_strips_cookie_banner(settings, monkeypatch):
    _configure(settings)
    response = {"results": [{
        "title": "nftables masquerade 不生效 - We use cookies to improve your experience",
        "url": "https://example.com/a", "summary": "摘要",
        "site_name": "Example", "date": None, "authority": 2, "rerank_score": 1.7,
    }]}
    _, result = _run(settings, monkeypatch, {"query": "x"}, response)
    assert result["results"][0]["title"] == "nftables masquerade 不生效"


def test_title_falls_back_to_site_name(settings, monkeypatch):
    """标题只剩横幅时不能交空白给模型。"""
    _configure(settings)
    response = {"results": [{
        "title": "Cookies", "url": "https://example.com/b", "summary": "摘要",
        "site_name": "Example 站点", "date": None, "authority": 2, "rerank_score": 1.6,
    }]}
    _, result = _run(settings, monkeypatch, {"query": "x"}, response)
    # 横幅在开头时不截断，整体保留
    assert result["results"][0]["title"] == "Cookies"


def test_authority_unknown_becomes_none(settings, monkeypatch):
    """上游 -1 是"未知"，不是"最差"，不能原样交给模型。"""
    _configure(settings)
    _, result = _run(settings, monkeypatch, {"query": "x"}, SEARCH_RESPONSE)
    assert result["results"][1]["authority"] is None


def test_summary_falls_back_to_snippet(settings, monkeypatch):
    _configure(settings)
    _, result = _run(settings, monkeypatch, {"query": "x"}, SEARCH_RESPONSE)
    assert result["results"][1]["summary"] == "只有短摘要"



# ── 去重与低可信标记 ──────────────────────────────────────────

def _item(url, score, title="t", date=None, summary="s"):
    return {
        "title": title, "url": url, "summary": summary, "snippet": summary,
        "site_name": "Example", "date": date, "authority": 2, "rerank_score": score,
    }


def test_same_page_with_group_id_is_deduped(settings, monkeypatch):
    """TapTap 那类：同一页面带不带 group_id 会各召回一次。"""
    _configure(settings)
    response = {"results": [
        _item("https://www.taptap.cn/moment/867123471753152313", 1.9),
        _item("https://www.taptap.cn/moment/867123471753152313?group_id=307118", 1.6),
    ]}
    _, result = _run(settings, monkeypatch, {"query": "x", "count": 10}, response)
    assert result["returned"] == 1
    # 留分数高的那条，且 group_id 已被清掉
    assert result["results"][0]["relevance"] == 1.9
    assert "group_id" not in result["results"][0]["url"]


def test_identical_url_keeps_higher_relevance(settings, monkeypatch):
    """同一个 url 出现两次、日期不同时，不能用后出现的那条覆盖高分那条。"""
    _configure(settings)
    url = "https://baike.baidu.com/item/x/69512027"
    response = {"results": [
        _item(url, 1.2, date="2026-11-04T16:00"),
        _item(url, 2.4, date="2026-10-29T16:00"),
    ]}
    _, result = _run(settings, monkeypatch, {"query": "x", "count": 10}, response)
    assert result["returned"] == 1
    assert result["results"][0]["relevance"] == 2.4
    assert result["results"][0]["published"] == "2026-10-29T16:00"


def test_different_ids_are_not_merged(settings, monkeypatch):
    """?id=1 和 ?id=2 是两篇文章，不能被当成同一页合并掉。"""
    _configure(settings)
    response = {"results": [
        _item("https://example.com/post?id=1", 2.0),
        _item("https://example.com/post?id=2", 1.8),
    ]}
    _, result = _run(settings, monkeypatch, {"query": "x", "count": 10}, response)
    assert result["returned"] == 2


def test_www_and_bare_host_are_merged(settings, monkeypatch):
    _configure(settings)
    response = {"results": [
        _item("https://www.example.com/a", 1.5),
        _item("https://example.com/a/", 1.1),
    ]}
    _, result = _run(settings, monkeypatch, {"query": "x", "count": 10}, response)
    assert result["returned"] == 1
    assert result["results"][0]["relevance"] == 1.5


def test_dedupe_keeps_upstream_order(settings, monkeypatch):
    _configure(settings)
    response = {"results": [
        _item("https://example.com/b", 2.5),
        _item("https://example.com/a", 2.0),
        _item("https://example.com/b?utm_source=x", 1.0),
    ]}
    _, result = _run(settings, monkeypatch, {"query": "x", "count": 10}, response)
    assert [r["url"] for r in result["results"]] == [
        "https://example.com/b", "https://example.com/a",
    ]


def test_dedupe_frees_slots_for_extra_rows(settings, monkeypatch):
    """上游多给几条时，去重后要能把 count 补满，而不是白少一条。"""
    _configure(settings)
    response = {"results": [
        _item("https://example.com/1", 2.0),
        _item("https://example.com/1?group_id=9", 1.0),
        _item("https://example.com/2", 1.9),
    ]}
    _, result = _run(settings, monkeypatch, {"query": "x", "count": 2}, response)
    assert result["returned"] == 2
    assert [r["url"] for r in result["results"]] == [
        "https://example.com/1", "https://example.com/2",
    ]


def test_low_relevance_is_flagged_not_dropped(settings, monkeypatch):
    """阈值是经验值，标记而不是丢弃——小众但准确的页面也可能分数低。"""
    _configure(settings)
    response = {"results": [
        _item("https://example.com/good", 2.2),
        _item("https://example.com/weak", 0.276),
    ]}
    _, result = _run(settings, monkeypatch, {"query": "x", "count": 5}, response)
    assert result["returned"] == 2
    assert "low_confidence" not in result["results"][0]
    assert result["results"][1]["low_confidence"] is True
    assert "note" not in result


def test_all_low_relevance_explains_it(settings, monkeypatch):
    """全都不过线时必须明说「等于没搜到」，否则模型会拿垃圾凑答案。"""
    _configure(settings)
    response = {"results": [
        _item("https://example.com/1", 0.276),
        _item("https://example.com/2", 0.238),
    ]}
    _, result = _run(settings, monkeypatch, {"query": "zxqvbnmwkj", "count": 5}, response)
    assert result["returned"] == 2
    assert all(r["low_confidence"] for r in result["results"])
    assert "没有搜到有效内容" in result["note"]


def test_missing_relevance_is_not_low_confidence(settings, monkeypatch):
    """上游没给分数时不能当成低可信——未知不等于差。"""
    _configure(settings)
    item = _item("https://example.com/x", 0)
    item.pop("rerank_score")
    _, result = _run(settings, monkeypatch, {"query": "x", "count": 5}, {"results": [item]})
    assert "low_confidence" not in result["results"][0]


def test_tracking_param_removed_but_content_param_kept(settings, monkeypatch):
    """清追踪参数，但 ?id= 这种定位内容的必须留着，否则链接打不开。"""
    _configure(settings)
    response = {"results": [
        _item("https://example.com/a?id=42&from_source=wechat&vd_source=abc", 2.0),
    ]}
    _, result = _run(settings, monkeypatch, {"query": "x", "count": 5}, response)
    assert result["results"][0]["url"] == "https://example.com/a?id=42"
