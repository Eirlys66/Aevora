"""隔离 HTTP 替身，核验最终出站地址、授权头、查询条件和回退。"""
import io
import json
from urllib.error import HTTPError
from urllib.parse import parse_qs

import pytest

from app import model_profiles as profiles
from app.errors import InvalidRequest, UpstreamFailure
from app.services import daily_web_tools as web, daily_web_sources as sources

pytestmark = pytest.mark.usefixtures("isolated_settings")

ONE = {"url": "https://example.org/a?utm_source=ad", "title": "A", "content": "摘要", "score": .02}
TWO = dict(ONE, url="https://example.org/b", title="B")
DS = {"url": "https://www.example.org/a/", "title": "A", "summary": "另一摘要", "rerank_score": 2.2}
URL = "/api/daily/search-api"


@pytest.fixture
def wire(monkeypatch):
    calls, replies = [], []

    def send(self, request, timeout=None):
        data = request.data.decode()
        body = json.loads(data) if data.startswith("{") else parse_qs(data)
        calls.append((request.full_url, request.get_header("Authorization"), body, timeout))
        reply = replies.pop(0)
        if isinstance(reply, int):
            raise HTTPError(request.full_url, reply, "hidden", {}, None)
        if isinstance(reply, Exception):
            raise reply
        return io.BytesIO(json.dumps(reply).encode())

    monkeypatch.setattr(web.urllib.request.OpenerDirector, "open", send)
    return calls, replies


def configure(settings, **patch):
    return profiles.save_search_api(settings, {"mode": "hybrid", "api_key": "ds-test",
                                              "tavily_key": "tv-test", **patch})


def search(settings, query="小猫", **args):
    return web.execute(settings, "search_web", {"query": query, "ori_question": "原始问题", **args})


def test_private_keys_address_binding_and_legacy_patch(client, settings):
    view = configure(settings, base_url="https://old.example")
    assert "ds-test" not in json.dumps(view) and "tv-test" not in client.get(URL).text
    saved = client.put(URL, json={"count": 4}).json()
    assert saved["mode"] == "hybrid" and saved["base_url"] == "https://old.example"
    assert client.put(URL, json={"base_url": "https://other.example"}).status_code >= 400
    assert client.put(URL, json={"mode": "bad"}).status_code == 422
    assert client.put(URL, json={"searxng_url": "https://secret@private.example"}).status_code >= 400
    assert client.put(URL, json={"clear_tavily": True}).json()["configured"] is False
    assert web.tool_definitions(settings) == []
    assert client.put(URL, json={"mode": "deepseek"}).json()["configured"] is True


def test_hybrid_enough_stops_without_disclosing_question(settings, wire):
    calls, replies = wire
    configure(settings)
    replies.append({"results": [ONE, TWO]})
    result = search(settings, count=50)
    assert len(calls) == 1 and calls[0][:2] == ("https://api.tavily.com/search", "Bearer tv-test")
    assert calls[0][2] == {"query": "小猫", "search_depth": "basic", "include_raw_content": False, "max_results": 20}
    row = result["results"][0]
    assert row["summary"] == "摘要" and row["relevance"] is row["authority"] is None
    assert "low_confidence" not in row and row["sources"] == ["tavily"]


def test_partial_dedupe_rank_fusion(settings, wire):
    calls, replies = wire
    configure(settings)
    replies.extend([{"results": [ONE, ONE]}, {"results": [dict(DS, url=TWO["url"]), DS]}])
    result = search(settings)
    assert calls[1][1] == "Bearer ds-test" and calls[1][2]["ori_question"] == "原始问题"
    assert result["returned"] == 2 and result["results"][0]["sources"] == ["tavily", "deepseek"]
    assert result["results"][0]["url"] == "https://example.org/a"


@pytest.mark.parametrize("failure", [TimeoutError(), 429, 432, {"results": []}, {"invalid": True}])
def test_fallback_once(settings, wire, failure):
    calls, replies = wire
    configure(settings)
    replies.extend([failure, {"results": [DS]}])
    result = search(settings)
    assert len(calls) == 2 and result["results"][0]["sources"] == ["deepseek"]
    assert len(result["attempts"]) == 2 and calls[0][3] <= 12.5 and calls[1][3] <= 25


def test_bad_credentials_stop_and_failure_preserves_partial(settings, wire):
    calls, replies = wire
    configure(settings)
    replies.extend([401, {"results": [ONE]}, 500])
    with pytest.raises(UpstreamFailure, match="凭据"):
        search(settings)
    assert len(calls) == 1
    result = search(settings)
    assert result["returned"] == 1 and "deepseek" in result["note"]


@pytest.mark.parametrize("query", ['"hello world"', "词 -排除", "lang:zh 猫", "after:2026 猫",
                                  "before:2025 猫", "-site:test.org 猫", '猫 -"短语"'])
def test_constraints_never_silently_dropped(settings, wire, query):
    calls, replies = wire
    configure(settings, mode="alternative")
    with pytest.raises(InvalidRequest):
        search(settings, query)
    assert not calls
    configure(settings)
    replies.append({"results": [DS]})
    search(settings, query)
    assert len(calls) == 1 and calls[0][2]["query"] == query and calls[0][1] == "Bearer ds-test"


def test_tavily_domain_and_content(settings, wire):
    calls, replies = wire
    configure(settings)
    replies.append({"results": [dict(ONE, raw_content="字" * 5000), dict(TWO, url="https://notexample.org")]})
    result = search(settings, "site:example.org 猫", need_content=True)
    assert result["returned"] == 1 and result["results"][0]["content_truncated"]
    assert calls[0][2]["include_domains"] == ["example.org"] and calls[0][2]["query"] == "猫"
    assert calls[0][2]["include_raw_content"] is True


def test_alternative_only_no_paid_search_or_fetch(settings, wire):
    calls, replies = wire
    configure(settings, mode="alternative")
    replies.extend([{"results": [ONE]}, 432, {"results": [{"raw_content": "a" * 8001}]}, 429])
    result = search(settings, need_content=True)
    assert result["results"][0]["content"] == "" and "未取得正文" in result["note"]
    with pytest.raises(UpstreamFailure, match="额度"):
        search(settings)
    page = web.execute(settings, "fetch_url", {"url": ONE["url"]})
    assert page["truncated"] and page["total_chars"] == 8001
    assert calls[2][2]["urls"] == [ONE["url"]] and calls[2][0].endswith("/extract")
    with pytest.raises(UpstreamFailure):
        web.execute(settings, "fetch_url", {"url": ONE["url"]})
    assert all(c[1] == "Bearer tv-test" for c in calls)


def test_searx_only_and_hybrid_fetch(settings, wire):
    calls, replies = wire
    configure(settings, mode="alternative", source="searxng", searxng_url="http://127.0.0.1:8080/")
    assert [t["function"]["name"] for t in web.tool_definitions(settings)] == ["search_web"]
    replies.append({"results": [ONE]})
    assert search(settings)["returned"] == 1
    assert calls[0][:3] == ("http://127.0.0.1:8080/search", None, {"q": ["小猫"], "format": ["json"]})
    with pytest.raises(InvalidRequest):
        search(settings, need_content=True)
    with pytest.raises(InvalidRequest):
        web.execute(settings, "fetch_url", {"url": ONE["url"]})
    profiles.save_search_api(settings, {"mode": "hybrid"})
    replies.append({"content": "正文"})
    assert web.execute(settings, "fetch_url", {"url": ONE["url"]})["content"] == "正文"
    assert len(calls) == 2 and calls[1][1] == "Bearer ds-test"


def test_deadline_exhausted_stops_supplement(settings, wire, monkeypatch):
    calls, replies = wire
    configure(settings)
    clock = iter([0, 0, 26, 26])
    monkeypatch.setattr(sources, "monotonic", lambda: next(clock))
    replies.append({"results": [ONE]})
    result = search(settings)
    assert len(calls) == 1 and "未补查" in result["note"]


def test_total_budget(settings, wire):
    _, replies = wire
    configure(settings)
    replies.append({"results": [dict(ONE, url=f"https://example.org/{i}", raw_content="x"*5000) for i in range(20)]})
    result = search(settings, count=20, need_content=True)
    assert 0 < result["returned"] < 20 and "总长度限制" in result["note"]


def test_requested_page_body_beats_empty_snippet_when_only_one_slot(settings, wire):
    calls, replies = wire
    configure(settings)
    replies.extend([{"results": [ONE]}, {"results": [dict(DS, url=TWO["url"], content="完整正文")]}])
    result = search(settings, count=1, need_content=True)
    assert len(calls) == 2 and result["results"][0]["content"] == "完整正文"
    assert result["attempts"][1]["reason"] == "insufficient"


def test_empty_extract_falls_back_once_and_checks_url_first(settings, wire):
    calls, replies = wire
    configure(settings)
    with pytest.raises(InvalidRequest):
        web.execute(settings, "fetch_url", {"url": "http://127.0.0.1/"})
    replies.extend([{"results": [], "failed_results": [{}]}, {"content": "正文"}])
    result = web.execute(settings, "fetch_url", {"url": TWO["url"]})
    assert result["source"] == "deepseek" and result["content"] == "正文"
    assert [call[1] for call in calls] == ["Bearer tv-test", "Bearer ds-test"]
    assert calls[1][2] == {"url": TWO["url"]}


def test_legacy_file_default_and_no_implicit_secondary(settings, wire):
    calls, replies = wire
    profiles._write_private(profiles._path(settings), {"search_api": {
        "base_url": "https://legacy.example", "api_key": "legacy", "count": 3}})
    replies.append({"results": [DS]})
    search(settings)
    assert calls[0][0] == "https://legacy.example" + web.SEARCH_PATH
    assert calls[0][2]["count"] == 3
    profiles.save_search_api(settings, {"mode": "hybrid"})
    assert web.tool_definitions(settings) == []
    profiles.save_search_api(settings, {"tavily_key": "tv-test", "clear_credential": True})
    replies.append({"results": [ONE]})
    assert search(settings)["returned"] == 1
    assert len(calls) == 2 and calls[-1][1] == "Bearer tv-test"
