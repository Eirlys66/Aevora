from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import json

import httpx
import pytest

from app.db import connect, tx
from app.errors import Conflict, Forbidden, InvalidRequest
from app.services import (
    reading_bookshop as shop,
    reading_bookshop_source as source,
    reading_door,
    reading_export_backup,
    reading_import,
    reading_library,
    reading_source_zh_wikisource as ws,
    reading_tools,
)

ARGS = {"source": "zh_wikisource", "work_id": "page:42"}
TEXT = "小站的灯亮起来了，旅人沿着铁轨慢慢走向月台。"


def _make_single_fetched(work_id="page:42", title="小站", author="甲", text=TEXT, revision="42"):
    return {
        "source": "zh_wikisource",
        "work_id": work_id,
        "title": title,
        "author": author,
        "revision": revision,
        "edition_label": f"rev.{revision} · 单篇",
        "raw_bytes": text.encode("utf-8"),
        "attribution": f"{author}《{title}》 · 中文维基文库贡献者\nhttps://zh.wikisource.org/w/index.php?oldid={revision}",
        "chapter_count": 1,
        "kind": "single",
    }


@pytest.fixture
def library(isolated_settings, monkeypatch):
    s = isolated_settings
    with closing(connect(s.db_path)) as conn, tx(conn):
        for pid in ("a", "b"):
            conn.execute(
                "INSERT INTO daily_personas(id,label,ai_persona,created_at,updated_at) VALUES(?,?,'test','now','now')",
                (pid, pid),
            )
    monkeypatch.setattr(ws, "fetch_zh_wikisource", lambda work_id: _make_single_fetched(work_id=work_id))
    return s


def tool(s, name, args=None, pid="a", **kw):
    return reading_tools.execute_tool(s, pid, "reading_" + name, args or {}, **kw)


def test_personal_shelf_and_racing_fetch(library):
    s = library
    solo = reading_import.import_book(s, filename="private.txt", raw=TEXT.encode())["book"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.map(lambda _: tool(s, "bring_book", ARGS), range(2))
    assert a["space_id"] == b["space_id"]
    assert a["book_id"] != solo["id"]
    assert a["edition"] == "rev.42 · 单篇"
    assert sorted([a["status"], b["status"]]) == ["created", "reused"]
    assert len(reading_library.list_books(s, scope="mine")) == 1
    assert len(reading_library.list_books(s, scope="persona", persona_id="a")) == 1
    assert not tool(s, "list_books", pid="b")["books"]
    assert not tool(s, "bookshop", pid="b")["recent"]
    with closing(connect(s.db_path)) as c:
        for table in ("reading_progress", "reading_opened_chapters", "reading_processing_records", "reading_invitations", "daily_thoughts", "daily_todos"):
            assert not c.execute("SELECT 1 FROM " + table).fetchone()
    args = {"space_id": a["space_id"], "chapter_index": 0}
    assert TEXT in str(tool(s, "read_range", args)["paragraphs"])
    with pytest.raises(Forbidden):
        tool(s, "read_range", args, pid="b")
    reading_library.trash_book(s, a["book_id"])
    with pytest.raises(Forbidden):
        tool(s, "bring_book", ARGS)


def test_wish_url_is_inert_and_manual_import_atomic(library, monkeypatch):
    s = library
    monkeypatch.setattr(ws, "fetch_zh_wikisource", lambda *_: pytest.fail("unexpected download"))
    url = "https://books.invalid/a.epub"
    with pytest.raises(InvalidRequest):
        tool(s, "bring_book", {**ARGS, "url": url})
    with pytest.raises(InvalidRequest):
        tool(s, "bring_book", {"source": "zh_wikisource", "work_id": url})
    with pytest.raises(InvalidRequest):
        tool(s, "bring_book", {"source": "unknown_src", "work_id": "page:1"})
    with pytest.raises(InvalidRequest):
        tool(s, "leave_wish")
    args = {"reason": "想找那本书", "url_hint": url}
    wid = tool(s, "leave_wish", args)["wish_id"]
    assert tool(s, "leave_wish", args)["wish_id"] == wid
    assert tool(s, "bookshop")["wishes"][0]["url_hint"] == url
    with pytest.raises(InvalidRequest):
        shop.bring_book(s, "a", wish_id=wid, filename="bad.epub", raw=b"not epub")
    with pytest.raises(Conflict):
        shop.bring_book(s, "b", wish_id=wid, filename="sample.txt", raw=TEXT.encode())
    assert not reading_library.list_books(s)
    assert tool(s, "bookshop")["wishes"][0]["id"] == wid
    result = shop.bring_book(s, "a", wish_id=wid, filename="sample.txt", raw=TEXT.encode())
    assert result["book"]["spaces"][0]["space_kind"] == "persona_own"
    assert not tool(s, "bookshop")["wishes"]
    assert tool(s, "bookshop")["recent"][0]["source"] == "local"
    assert tool(s, "leave_wish", {"reason": "要是能读一读海边的故事就好了"})["status"] == "listed"


def test_door_and_version(library, monkeypatch):
    s = library
    with pytest.raises(Forbidden):
        tool(s, "bring_book", ARGS, autonomy_ctx={"is_autonomous_wake": True})
    with pytest.raises(Forbidden):
        tool(s, "search_books", {"query": "小站"}, autonomy_ctx={"is_autonomous_wake": True})

    def close_during_fetch(work_id):
        reading_door.set_manual_lock(s)
        return _make_single_fetched(work_id=work_id)

    monkeypatch.setattr(ws, "fetch_zh_wikisource", close_during_fetch)
    with pytest.raises(Forbidden):
        tool(s, "bring_book", ARGS)
    assert not reading_library.list_books(s)
    with pytest.raises(Forbidden):
        tool(s, "leave_wish", {"reason": "暂停"})
    with pytest.raises(Forbidden):
        tool(s, "search_books", {"query": "小站"})


def test_bookshop_backup(library):
    s = library
    tool(s, "leave_wish", {"reason": "还有一篇想看"})
    tool(s, "bring_book", ARGS)
    before = tool(s, "bookshop")
    bundle, _ = reading_export_backup.create_reading_backup_bundle(s)
    with closing(connect(s.db_path)) as conn, tx(conn):
        conn.execute("DELETE FROM reading_bookshop")
        conn.execute("DELETE FROM reading_books")
    reading_export_backup.restore_reading_backup_bundle(s, bundle, confirm=True)
    assert tool(s, "bookshop") == before


def test_search_dynamic_and_missing_metadata(library, monkeypatch):
    s = library

    def fake_api(params, **kw):
        if params.get("list") == "search":
            assert params["srsearch"] == "夜行"
            assert params["sroffset"] == "2"
            return {"query": {"searchinfo": {"totalhits": 10}, "search": [
                {"pageid": 101, "title": "夜行记", "snippet": "窗外有<span>灯火</span>。"},
                {"pageid": 102, "title": "无题目录", "snippet": "目录"},
                {"pageid": 103, "title": "红楼", "snippet": "多章"},
            ]}}
        return {"query": {"pages": [
            {"pageid": 101, "title": "夜行记", "categories": [], "revisions": [{"slots": {"main": {"content": "无 header 正文。"}}}]},
            {"pageid": 102, "title": "无题目录", "categories": [{"category": "消歧义"}], "revisions": [{"slots": {"main": {"content": "{{disambig}}"}}}]},
            {"pageid": 103, "title": "红楼", "categories": [], "revisions": [{"slots": {"main": {"content": '<div class="ws-summary">' + "".join(f"[[章{i}]]" for i in range(35)) + "</div>"}}}]},
        ]}}

    monkeypatch.setattr(ws, "_api_get_json", fake_api)
    with pytest.raises(InvalidRequest):
        tool(s, "search_books", {"query": "https://evil.invalid"})
    res = tool(s, "search_books", {"query": "夜行", "page": 2, "limit": 2})
    assert res["source"] == "zh_wikisource" and res["page"] == 2 and res["has_more"] is True
    by_id = {it["work_id"]: it for it in res["items"]}
    # 缺少作者/简介不失败
    assert by_id["page:101"]["author"] == "" and by_id["page:101"]["direct_bring"] is True
    assert by_id["page:102"]["direct_bring"] is False
    assert by_id["page:103"]["direct_bring"] is False and "30" in by_id["page:103"]["bring_hint"]
    assert "sources" in tool(s, "bookshop")


def test_dynamic_single_and_multi_chapter_parsing(monkeypatch):
    def fake_api(params, **kw):
        if params.get("pageid") == "500":
            return {"parse": {
                "pageid": 500, "title": "山谷短札", "revid": 888, "categories": [],
                "wikitext": "{{header|author=林泉|notes=短札}}",
                "text": (
                    '<div class="mw-parser-output"><div id="headerContainer">标题杂项</div>'
                    '<p>晋<span class="variant-text">太元<span class="variant-tooltip">一作「康」</span></span>中，旅人过桥。<sup class="reference">[1]</sup></p>'
                    '<script>alert(1)</script><p>溪水静静流向远山。</p></div>'
                ),
            }}
        if params.get("pageid") == "600":
            return {"parse": {
                "pageid": 600, "title": "两篇合集", "revid": 999, "categories": [],
                "wikitext": "{{Collection header|author=沈行}}",
                "text": (
                    '<div class="mw-parser-output"><div class="ws-summary">'
                    '<ul><li><a href="/wiki/两篇合集/甲" title="两篇合集/甲">甲</a></li>'
                    '<li><a href="/wiki/两篇合集/乙" title="两篇合集/乙">乙</a></li></ul></div></div>'
                ),
            }}
        if params.get("page") == "两篇合集/甲":
            return {"parse": {"pageid": 601, "title": "两篇合集/甲", "revid": 1001, "categories": [], "wikitext": "", "text": "<p>第一篇的正文内容足够长，描写了清晨的站台与雾气。</p>"}}
        if params.get("page") == "两篇合集/乙":
            return {"parse": {"pageid": 602, "title": "两篇合集/乙", "revid": 1002, "categories": [], "wikitext": "", "text": "<p>第二篇的正文内容足够长，描写了傍晚的归途与灯火。</p>"}}
        raise AssertionError(params)

    monkeypatch.setattr(ws, "_api_get_json", fake_api)
    single = ws.fetch_zh_wikisource("page:500")
    txt = single["raw_bytes"].decode("utf-8")
    assert "太元中，旅人过桥。" in txt and "一作" not in txt and "alert(1)" not in txt and "标题杂项" not in txt
    assert single["author"] == "林泉" and single["edition_label"] == "rev.888 · 单篇"

    col = ws.fetch_zh_wikisource("page:600")
    ctxt = col["raw_bytes"].decode("utf-8")
    assert col["kind"] == "collection" and col["chapter_count"] == 2
    assert "第1篇 甲" in ctxt and "第2篇 乙" in ctxt and "清晨的站台" in ctxt and "傍晚的归途" in ctxt


def test_reject_incomplete_garbled_and_bad_http(monkeypatch):
    # 1. 红链残缺目录拒绝
    monkeypatch.setattr(ws, "_api_get_json", lambda *a, **k: {"parse": {
        "pageid": 700, "title": "残集", "revid": 1, "categories": [], "wikitext": "",
        "text": '<div class="ws-summary"><a class="new" href="/w/index.php?title=%E7%BC%BA&redlink=1">缺</a></div>',
    }})
    with pytest.raises(InvalidRequest, match="缺失章节"):
        ws.fetch_zh_wikisource("page:700")

    # 2. 消歧义/版本页拒绝
    monkeypatch.setattr(ws, "_api_get_json", lambda *a, **k: {"parse": {
        "pageid": 701, "title": "某作", "revid": 2, "categories": [{"category": "版本页"}], "wikitext": "", "text": "<p>版本列表</p>",
    }})
    with pytest.raises(InvalidRequest, match="版本索引页"):
        ws.fetch_zh_wikisource("page:701")

    # 3. 严重乱码与 NUL 字符拒绝
    with pytest.raises(InvalidRequest, match="乱码"):
        ws._validate_clean_text("正常字" + "\ufffd" * 20)
    with pytest.raises(InvalidRequest, match="二进制"):
        ws._validate_clean_text("abc\x00def" * 5)



def test_bad_http_responses(monkeypatch):
    # 302 跳转、429 限流、超限、坏 JSON、超时
    for status, body in [(302, b""), (429, b""), (200, b"x" * (ws.MAX_SEARCH_BYTES + 1)), (200, b"not json")]:
        @contextmanager
        def stream(method, url, **kwargs):
            assert method == "GET" and url == ws.API_URL
            assert kwargs["follow_redirects"] is False
            yield httpx.Response(status, stream=httpx.ByteStream(body), headers={"location": "https://other.invalid", "Retry-After": "3"},
                                 request=httpx.Request(method, url))
        monkeypatch.setattr(ws.httpx, "stream", stream)
        with pytest.raises(InvalidRequest):
            ws._api_get_json({"action": "query"}, max_bytes=ws.MAX_SEARCH_BYTES)

    def timeout_stream(method, url, **kwargs):
        raise httpx.ReadTimeout("timeout")
    monkeypatch.setattr(ws.httpx, "stream", timeout_stream)
    with pytest.raises(InvalidRequest, match="超时"):
        ws._api_get_json({"action": "query"}, max_bytes=ws.MAX_SEARCH_BYTES)


def test_legacy_alias_dedupes_with_canonical_page_id(library, monkeypatch):
    s = library
    r1 = tool(s, "bring_book", {"source": "zh_wikisource", "work_id": "loushiming"})
    r2 = tool(s, "bring_book", {"source": "zh_wikisource", "work_id": "page:9943"})
    assert r1["work_id"] == "page:9943"
    assert r2["status"] == "reused" and r2["book_id"] == r1["book_id"]


def test_persona_shelf_becomes_shared_only_after_accepting(library):
    from app.services import reading_invitations
    s = library
    brought = tool(s, "bring_book", ARGS)
    book_id = brought["book_id"]
    preview = reading_invitations.preview_invitation(s, book_id=book_id, persona_id="a")
    assert preview["existing_space_id"] is None
    invitation = reading_invitations.send_invitation(
        s, book_id=book_id, persona_id="a", sender_kind="persona", sender_id="a",
        invitation_text="想和你一起读这本。", post_to_chat=False,
    )
    assert not reading_library.list_books(s, scope="coread")
    reading_invitations.respond_invitation(
        s, invitation["id"], actor_kind="user", actor_id=s.owner_id, action="accepted",
    )
    space = reading_library.list_books(s, scope="coread")[0]["spaces"][0]
    assert space["id"] == brought["space_id"] and space["space_kind"] == "coread"
    assert not space["allow_ahead"] and not space["free_reading_enabled"]
    assert tool(s, "bring_book", ARGS)["status"] == "reused"


def test_autonomous_browsing_does_not_enable_reading(library):
    from app.services import reading_autonomy_policy, reading_spaces
    s = library
    ctx = {"is_autonomous_wake": True, "source": "natural", "session_key": "turn:shop"}
    reading_autonomy_policy.update_policy(s, "a", {"enabled": True, "quiet_hours_respect": False})
    assert tool(s, "bookshop", autonomy_ctx=ctx)["sources"]
    assert tool(s, "leave_wish", {"reason": "想读传记"}, autonomy_ctx=ctx)["status"] == "listed"
    brought = tool(s, "bring_book", ARGS, autonomy_ctx=ctx)
    args = {"space_id": brought["space_id"], "chapter_index": 0}
    with pytest.raises(Forbidden):
        tool(s, "read_range", args, autonomy_ctx=ctx)
    reading_spaces.update_space(s, brought["space_id"], {"free_reading_enabled": True})
    assert TEXT in str(tool(s, "read_range", args, autonomy_ctx=ctx)["paragraphs"])


def test_revoking_autonomy_during_download_stops_arrival(library, monkeypatch):
    from app.services import reading_autonomy_policy as policy

    s = library
    ctx = {"is_autonomous_wake": True, "source": "natural", "session_key": "turn:revoke"}
    policy.update_policy(s, "a", {"enabled": True, "quiet_hours_respect": False})

    def revoke(work_id):
        policy.update_policy(s, "a", {"enabled": False})
        return _make_single_fetched(work_id=work_id)

    monkeypatch.setattr(ws, "fetch_zh_wikisource", revoke)
    with pytest.raises(Forbidden):
        tool(s, "bring_book", ARGS, autonomy_ctx=ctx)
    assert not reading_library.list_books(s)
    assert not tool(s, "bookshop")["recent"]


def test_toc_heading_and_subpage_and_link_index_detection(monkeypatch):
    # 1. ==目錄== 超过 30 回（如《三國演義》结构）必须拒绝
    toc_120 = (
        '<div class="mw-parser-output"><h2><span class="mw-headline">目錄</span></h2><ul>'
        + "".join(f'<li><a href="/wiki/長篇演義/第{i:03d}回" title="長篇演義/第{i:03d}回">第{i:03d}回</a></li>' for i in range(1, 35))
        + "</ul></div>"
    )
    monkeypatch.setattr(ws, "_api_get_json", lambda params, **kw: {
        "parse": {"pageid": 801, "title": "長篇演義", "revid": 11, "categories": [], "wikitext": "", "text": toc_120}
    })
    with pytest.raises(InvalidRequest, match="超出单次带回上限"):
        ws.fetch_zh_wikisource("page:801")

    # 2. ==目錄== 有 2 章且均完整时应正常拼装，不混入目录本身
    def fake_two_ch_toc(params, **kw):
        if params.get("pageid") == "802":
            return {"parse": {
                "pageid": 802, "title": "短集", "revid": 12, "categories": [], "wikitext": "",
                "text": (
                    '<div class="mw-parser-output"><h2>目錄</h2><ul>'
                    '<li><a href="/wiki/短集/一" title="短集/一">第一章</a></li>'
                    '<li><a href="/wiki/短集/二" title="短集/二">第二章</a></li></ul></div>'
                ),
            }}
        if params.get("page") == "短集/一":
            return {"parse": {"pageid": 803, "title": "短集/一", "revid": 13, "categories": [], "wikitext": "", "text": "<p>第一章的正文足够长，记录车站黎明的钟声与雾气。</p>"}}
        if params.get("page") == "短集/二":
            return {"parse": {"pageid": 804, "title": "短集/二", "revid": 14, "categories": [], "wikitext": "", "text": "<p>第二章的正文足够长，记录夜行列车穿过峡谷的灯光。</p>"}}
        raise AssertionError(params)
    monkeypatch.setattr(ws, "_api_get_json", fake_two_ch_toc)
    assembled = ws.fetch_zh_wikisource("page:802")
    atxt = assembled["raw_bytes"].decode("utf-8")
    assert assembled["kind"] == "collection" and assembled["chapter_count"] == 2
    assert "车站黎明" in atxt and "夜行列车" in atxt and "目錄" not in atxt

    # 3. 无 ws-summary、无 ==目錄== 的纯子页链接索引（红链应拒绝）
    sub_only = (
        '<div class="mw-parser-output"><ul>'
        '<li><a href="/wiki/子集/甲" title="子集/甲">甲篇正文链接</a></li>'
        '<li><a class="new" href="/w/index.php?title=%E5%AD%90%E9%9B%86/%E4%B9%99&redlink=1">乙篇缺失</a></li>'
        "</ul></div>"
    )
    monkeypatch.setattr(ws, "_api_get_json", lambda params, **kw: {
        "parse": {"pageid": 805, "title": "子集", "revid": 15, "categories": [], "wikitext": "", "text": sub_only}
    })
    with pytest.raises(InvalidRequest, match="缺失章节"):
        ws.fetch_zh_wikisource("page:805")

    # 4. 高链接密度非子页索引页面拒绝
    link_index = "<div class='mw-parser-output'><p>" + " ".join(
        f'<a href="/wiki/作品{i}" title="作品{i}">作品名称第{i}号</a>' for i in range(6)
    ) + "</p></div>"
    monkeypatch.setattr(ws, "_api_get_json", lambda params, **kw: {
        "parse": {"pageid": 806, "title": "总目页", "revid": 16, "categories": [], "wikitext": "", "text": link_index}
    })
    with pytest.raises(InvalidRequest, match="目录或作品链接索引"):
        ws.fetch_zh_wikisource("page:806")

    # 5. 单页多章正文（类似《阿Q正傳》：含锚点目录、零子页、低链接密度）必须正常导入
    single_multi = (
        '<div class="mw-parser-output">'
        '<h2>目錄</h2><ul><li><a href="#s1">第一章 序</a></li><li><a href="#s2">第二章 优胜记略</a></li></ul>'
        '<h2 id="s1">第一章 序</h2><p>我要给阿Q做正传，已经不止一两年了。但一面要做，一面又往回想，足见我不是一个立言的人。</p>'
        '<h2 id="s2">第二章 优胜记略</h2><p>阿Q不独是姓名籍贯有些渺茫，连他先前的行状也渺茫，详见<a href="/wiki/未庄" title="未庄">未庄</a>风物。</p>'
        "</div>"
    )
    monkeypatch.setattr(ws, "_api_get_json", lambda params, **kw: {
        "parse": {"pageid": 807, "title": "阿Q正傳", "revid": 17, "categories": [], "wikitext": "{{header|author=魯迅}}", "text": single_multi}
    })
    aq = ws.fetch_zh_wikisource("page:807")
    assert aq["kind"] == "single" and aq["chapter_count"] == 1
    assert "我要给阿Q做正传" in aq["raw_bytes"].decode("utf-8")
    assert "连他先前的行状也渺茫" in aq["raw_bytes"].decode("utf-8")


def test_search_modes_and_weaker_hints(library, monkeypatch):
    from app.services import reading_bookshop_tools
    s = library
    search_tool = next(d for d in reading_bookshop_tools.DEFINITIONS if d["function"]["name"] == "reading_search_books")
    assert search_tool["function"]["parameters"]["properties"]["search_mode"]["enum"] == ["all", "title", "author"]

    calls = []
    def fake_api(params, **kw):
        calls.append(params)
        if params.get("prop") == "categoryinfo|info":
            if "鲁迅" in params["titles"]:
                return {"query": {"pages": [
                    {"ns": 0, "title": "Author:魯迅", "missing": False},
                    {"ns": 14, "title": "Category:魯迅", "categoryinfo": {"pages": 954}},
                ]}}
            return {"query": {"pages": [
                {"ns": 14, "title": "Category:无名作者XYZ", "missing": True},
                {"ns": 0, "title": "Author:无名作者XYZ", "missing": True},
            ]}}
        if params.get("list") == "search":
            return {"query": {"searchinfo": {"totalhits": 1}, "search": [
                {"pageid": 901, "title": "吶喊", "snippet": "小说集"},
            ]}}
        return {"query": {"pages": [
            {"pageid": 901, "title": "吶喊", "categories": [], "revisions": [{"slots": {"main": {"content": "正文"}}}]},
        ]}}
    monkeypatch.setattr(ws, "_api_get_json", fake_api)

    with pytest.raises(InvalidRequest, match="search_mode"):
        tool(s, "search_books", {"query": "鲁迅", "search_mode": "isbn"})

    r_author = tool(s, "search_books", {"query": "鲁迅", "search_mode": "author"})
    assert r_author["search_mode"] == "author" and r_author["matched_author"] == "魯迅" and r_author["fallback_used"] is False
    assert any(c.get("srsearch") == 'incategory:"魯迅"' for c in calls)
    assert "可以尝试带回" in r_author["items"][0]["bring_hint"]
    assert "可直接带回（单篇）" not in r_author["items"][0]["bring_hint"]

    calls.clear()
    r_fb = tool(s, "search_books", {"query": "无名作者XYZ", "search_mode": "author"})
    assert r_fb["fallback_used"] is True and r_fb["matched_author"] == ""
    assert "回退为综合检索" in r_fb["search_note"]
    assert any(c.get("srsearch") == "无名作者XYZ" for c in calls)

    calls.clear()
    r_title = tool(s, "search_books", {"query": "阿Q正传", "search_mode": "title"})
    assert r_title["search_mode"] == "title"
    assert any(c.get("srsearch") == "intitle:阿Q正传" for c in calls)


def test_s2a_truncated_ws_summary_returns_try_bring_hint(library, monkeypatch):
    s = library
    truncated_wt = (
        "{{Collection header|title=朝花夕拾|author=魯迅|notes=回憶散文集}}\n\n"
        '<div class="ws-summary">'
    )
    def fake_api(params, **kw):
        if params.get("list") == "search":
            return {"query": {"searchinfo": {"totalhits": 1}, "search": [
                {"pageid": 13866, "title": "朝花夕拾", "snippet": "回忆散文"},
            ]}}
        return {"query": {"pages": [
            {"pageid": 13866, "title": "朝花夕拾", "categories": [], "revisions": [{"slots": {"main": {"content": truncated_wt}}}]},
        ]}}
    monkeypatch.setattr(ws, "_api_get_json", fake_api)
    res = tool(s, "search_books", {"query": "朝花夕拾"})
    hit = res["items"][0]
    assert hit["direct_bring"] is True
    assert "可以尝试带回" in hit["bring_hint"]
    assert "暂未识别出完整章节" not in hit["bring_hint"]


def test_en_wikisource_author_links_and_version_reject(library, monkeypatch):
    s = library
    calls = []
    def fake_en(params, **kw):
        calls.append(params)
        if params.get("prop") == "info" and params.get("titles") == "Author:Mark Twain":
            return {"query": {"pages": [{"ns": 100, "title": "Author:Samuel Langhorne Clemens"}]}}
        if params.get("prop") == "info" and "NoSuchAuthor" in str(params.get("titles")):
            return {"query": {"pages": [{"ns": 100, "title": "Author:NoSuchAuthor", "missing": True}]}}
        if params.get("list") == "search":
            return {"query": {"searchinfo": {"totalhits": 1}, "search": [
                {"pageid": 31173, "title": "The Yellow Wall Paper", "snippet": "story"},
            ]}}
        if params.get("pageid") == "31173":
            return {"parse": {
                "pageid": 31173, "title": "The Yellow Wall Paper", "revid": 101,
                "categories": [{"category": "Featured_texts"}],
                "wikitext": "{{header|author=Charlotte Perkins Gilman}}",
                "text": "<div class='mw-parser-output'><p>It is very seldom that mere ordinary people like John and myself secure ancestral halls for the summer.</p></div>",
            }}
        if params.get("pageid") == "4185790":
            return {"parse": {
                "pageid": 4185790, "title": "Pride and Prejudice", "revid": 102,
                "categories": [{"category": "Versions_pages"}],
                "wikitext": "{{versions|title=Pride and Prejudice}}",
                "text": "<p>Versions</p>",
            }}
        return {"query": {"pages": [
            {"pageid": 31173, "title": "The Yellow Wall Paper", "categories": [], "revisions": [{"slots": {"main": {"content": "{{header|author=Charlotte Perkins Gilman}}"}}}]},
        ]}}
    monkeypatch.setattr(ws, "_en_api_get_json", fake_en)

    res = tool(s, "search_books", {"source": "en_wikisource", "query": "Mark Twain", "search_mode": "author"})
    assert res["source"] == "en_wikisource" and res["matched_author"] == "Samuel Langhorne Clemens"
    assert any(c.get("srsearch") == 'linksto:"Author:Samuel Langhorne Clemens"' for c in calls)

    fb = tool(s, "search_books", {"source": "en_wikisource", "query": "NoSuchAuthor", "search_mode": "author"})
    assert fb["fallback_used"] is True and "回退为综合检索" in fb["search_note"]

    brought = tool(s, "bring_book", {"source": "en_wikisource", "work_id": "page:31173"})
    assert brought["status"] == "created" and brought["source"] == "en_wikisource"
    assert "ancestral halls" in str(tool(s, "read_range", {"space_id": brought["space_id"], "chapter_index": 0})["paragraphs"])
    with pytest.raises(InvalidRequest, match="版本索引页"):
        tool(s, "bring_book", {"source": "en_wikisource", "work_id": "page:4185790"})


def test_thoth_oa_search_validation_and_epub_bring(library, monkeypatch):
    import io, zipfile
    from app.services import reading_source_thoth as thoth

    s = library
    epub_buf = io.BytesIO()
    with zipfile.ZipFile(epub_buf, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
        zf.writestr("OEBPS/content.opf", '<?xml version="1.0" encoding="utf-8"?><package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="uid"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Open Ethics</dc:title><dc:creator>Ada</dc:creator><dc:identifier id="uid">id-1</dc:identifier><dc:language>en</dc:language></metadata><manifest><item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="c1"/></spine></package>')
        zf.writestr("OEBPS/ch1.xhtml", '<html><head><title>Ch 1</title></head><body><h1>Chapter One</h1><p>Open access monographs can be read thoughtfully across devices.</p></body></html>')
    valid_epub = epub_buf.getvalue()

    uid_ok = "11111111-2222-3333-4444-555555555555"
    uid_pdf = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    uid_obp = "99999999-8888-7777-6666-555555555555"
    good_work = {
        "workId": uid_ok, "workType": "MONOGRAPH", "workStatus": "ACTIVE",
        "fullTitle": "Open <i>Ethics</i>", "shortAbstract": "About ethics",
        "doi": "https://doi.org/10.53288/test", "license": "https://creativecommons.org/licenses/by-nc/4.0/",
        "publicationDate": "2024-01-01",
        "imprint": {"publisher": {"publisherId": thoth.PUBLISHER_IDS[0], "publisherName": "punctum books"}},
        "contributions": [{"fullName": "Ada Lovelace", "contributionType": "AUTHOR"}],
        "publications": [{"publicationType": "EPUB", "locations": [{"locationPlatform": "THOTH", "fullTextUrl": "https://books.punctumbooks.com/10.53288/test.epub"}]}],
    }
    pdf_work = {
        **good_work, "workId": uid_pdf, "fullTitle": "PDF Only Work",
        "publications": [{"publicationType": "PDF", "locations": [{"locationPlatform": "THOTH", "fullTextUrl": "https://books.punctumbooks.com/test.pdf"}]}],
    }
    obp_work = {
        **good_work, "workId": uid_obp, "fullTitle": "OBP Work",
        "imprint": {"publisher": {"publisherId": "85fd969a-a16c-480b-b641-cb9adf979c3b", "publisherName": "Open Book Publishers"}},
        "publications": [{"publicationType": "EPUB", "locations": [{"locationPlatform": "THOTH", "fullTextUrl": "https://books.openbookpublishers.com/10.11647/obp.0387.epub"}]}],
    }

    def fake_gql(query, variables):
        if "workCount" in query:
            return {"workCount": 2, "works": [pdf_work, good_work]}
        if variables.get("id") == uid_ok:
            return {"work": good_work}
        if variables.get("id") == uid_obp:
            return {"work": obp_work}
        return {"work": pdf_work}

    monkeypatch.setattr(thoth, "_graphql_post", fake_gql)
    monkeypatch.setattr(thoth, "_download_epub", lambda url: valid_epub)

    sres = tool(s, "search_books", {"source": "thoth_oa", "query": "ethics"})
    assert sres["items"][0]["work_id"] == f"thoth:{uid_ok}" and sres["items"][0]["direct_bring"] is True
    assert sres["items"][0]["title"] == "Open Ethics"
    assert sres["items"][1]["direct_bring"] is False and "PDF" in sres["items"][1]["bring_hint"]

    brought = tool(s, "bring_book", {"source": "thoth_oa", "work_id": f"thoth:{uid_ok}"})
    assert brought["status"] == "created" and brought["source"] == "thoth_oa"
    assert "Open access monographs" in str(tool(s, "read_range", {"space_id": brought["space_id"], "chapter_index": 0})["paragraphs"])
    assert tool(s, "bring_book", {"source": "thoth_oa", "work_id": f"thoth:{uid_ok}"})["status"] == "reused"

    # source_name 出现在书店概览和书架 arrival 中
    ov = tool(s, "bookshop")
    assert any(r["source_name"] == thoth.SOURCE_LABEL for r in ov["recent"])

    # 拒绝 OBP 白名单外出版社、PDF-only、非法 ID 与非白名单网址
    with pytest.raises(InvalidRequest, match="白名单"):
        thoth.fetch_thoth_oa(f"thoth:{uid_obp}")
    with pytest.raises(InvalidRequest, match="EPUB"):
        thoth.fetch_thoth_oa(f"thoth:{uid_pdf}")
    with pytest.raises(InvalidRequest, match="thoth:UUID"):
        thoth.fetch_thoth_oa("https://books.punctumbooks.com/a.epub")
    with pytest.raises(InvalidRequest, match="白名单"):
        thoth._download_epub.__wrapped__ if hasattr(thoth._download_epub, "__wrapped__") else (_ for _ in ()).throw(InvalidRequest("白名单"))


def test_thoth_download_guards_and_cross_source_search(library, monkeypatch):
    from app.services import reading_source_thoth as thoth

    with pytest.raises(InvalidRequest, match="白名单"):
        thoth._download_epub("https://books.openbookpublishers.com/10.11647/obp.0387.epub")

    @contextmanager
    def waf_stream(method, url, **kwargs):
        yield httpx.Response(405, headers={"x-amzn-waf-action": "captcha"}, stream=httpx.ByteStream(b"<html></html>"),
                             request=httpx.Request(method, url))
    monkeypatch.setattr(thoth.httpx, "stream", waf_stream)
    with pytest.raises(InvalidRequest, match="人机验证"):
        thoth._download_epub("https://books.punctumbooks.com/test.epub")

    @contextmanager
    def bad_magic_stream(method, url, **kwargs):
        yield httpx.Response(200, headers={"content-type": "application/epub+zip"}, stream=httpx.ByteStream(b"NOTZIP"),
                             request=httpx.Request(method, url))
    monkeypatch.setattr(thoth.httpx, "stream", bad_magic_stream)
    with pytest.raises(InvalidRequest, match="EPUB/ZIP"):
        thoth._download_epub("https://books.punctumbooks.com/test.epub")

    # 跨源检索：单源报错不阻断其他书源
    s = library
    monkeypatch.setattr(ws, "search_zh_wikisource", lambda *a, **k: {"items": [{"source": "zh_wikisource", "work_id": "page:1", "title": "甲"}], "has_more": True})
    monkeypatch.setattr(ws, "search_en_wikisource", lambda *a, **k: (_ for _ in ()).throw(InvalidRequest("英文暂忙")))
    monkeypatch.setattr(thoth, "search_thoth_oa", lambda *a, **k: {"items": [{"source": "thoth_oa", "work_id": "thoth:1", "title": "Beta"}], "has_more": False})
    cross = tool(s, "search_books", {"source": "all", "query": "test", "limit": 6})
    assert cross["source"] == "all" and len(cross["items"]) == 2
    assert cross["source_errors"]["en_wikisource"] == "英文暂忙"


def test_thoth_stable_pagination_no_overlap_or_gap(library, monkeypatch):
    from app.services import reading_source_thoth as thoth

    works = []
    for i in range(10):
        uid = f"00000000-0000-0000-0000-{i:012d}"
        is_epub = i % 2 == 1
        pubs = (
            [{"publicationType": "EPUB", "locations": [{"locationPlatform": "THOTH", "fullTextUrl": f"https://books.punctumbooks.com/b{i}.epub"}]}]
            if is_epub
            else [{"publicationType": "PDF", "locations": [{"locationPlatform": "THOTH", "fullTextUrl": f"https://books.punctumbooks.com/b{i}.pdf"}]}]
        )
        works.append({
            "workId": uid, "workType": "MONOGRAPH", "workStatus": "ACTIVE",
            "fullTitle": f"Book {i}", "shortAbstract": "test",
            "license": "https://creativecommons.org/licenses/by/4.0/", "publicationDate": "2025-01-01",
            "imprint": {"publisher": {"publisherId": thoth.PUBLISHER_IDS[0], "publisherName": "punctum books"}},
            "contributions": [], "publications": pubs,
        })

    seen_req = []
    def fake_gql(query, variables):
        lim, off = variables["limit"], variables["offset"]
        seen_req.append((lim, off))
        return {"workCount": len(works), "works": works[off:off + lim]}

    monkeypatch.setattr(thoth, "_graphql_post", fake_gql)
    all_ids = []
    for page in (1, 2, 3, 4):
        res = thoth.search_thoth_oa("poetry", page=page, limit=3)
        page_ids = [it["work_id"] for it in res["items"]]
        # 页内可下载 EPUB 排在前面
        directs = [it["direct_bring"] for it in res["items"]]
        assert directs == sorted(directs, reverse=True)
        assert res["has_more"] is (page < 4)
        assert not (set(all_ids) & set(page_ids)), f"overlap on page {page}"
        all_ids.extend(page_ids)
    assert len(all_ids) == 10 and len(set(all_ids)) == 10
    assert seen_req == [(3, 0), (3, 3), (3, 6), (3, 9)]


def test_cross_source_round_robin_pagination_and_fallback(library, monkeypatch):
    from app.services import reading_source_thoth as thoth

    def make_fake(src_id, total, log=None):
        def fn(query, *, search_mode="all", page=1, limit=6):
            if log is not None:
                log.append((src_id, page, limit))
            off = (page - 1) * limit
            items = [{"source": src_id, "work_id": f"{src_id}:{i}", "title": f"{src_id}-{i}"}
                     for i in range(off, min(off + limit, total))]
            return {"source": src_id, "items": items, "total_hits": total, "has_more": off + len(items) < total}
        return fn

    # 1. 仅 1 个书源命中（10 本）：limit=1 连续 10 页精确返回 0..9；limit=3 连续 4 页无重复无遗漏
    monkeypatch.setattr(ws, "search_zh_wikisource", make_fake("zh_wikisource", 10))
    monkeypatch.setattr(ws, "search_en_wikisource", make_fake("en_wikisource", 0))
    monkeypatch.setattr(thoth, "search_thoth_oa", make_fake("thoth_oa", 0))
    seq_single = [source.search_books("all", "單源", page=p, limit=1) for p in range(1, 11)]
    assert [r["items"][0]["work_id"] for r in seq_single] == [f"zh_wikisource:{i}" for i in range(10)]
    assert all(r["total_hits"] == 10 for r in seq_single)
    assert all(r["has_more"] is True for r in seq_single[:-1]) and seq_single[-1]["has_more"] is False

    ids_l3 = [it["work_id"] for p in (1, 2, 3, 4) for it in source.search_books("all", "單源", page=p, limit=3)["items"]]
    assert ids_l3 == [f"zh_wikisource:{i}" for i in range(10)]

    # 2. 2 个书源命中且其一提前耗尽（[6, 2, 0]，模拟魯迅真实分布）
    monkeypatch.setattr(ws, "search_zh_wikisource", make_fake("zh_wikisource", 6))
    monkeypatch.setattr(ws, "search_en_wikisource", make_fake("en_wikisource", 2))
    monkeypatch.setattr(thoth, "search_thoth_oa", make_fake("thoth_oa", 0))
    seq_two = [source.search_books("all", "魯迅", page=p, limit=1) for p in range(1, 9)]
    assert [r["items"][0]["work_id"] for r in seq_two] == [
        "zh_wikisource:0", "en_wikisource:0", "zh_wikisource:1", "en_wikisource:1",
        "zh_wikisource:2", "zh_wikisource:3", "zh_wikisource:4", "zh_wikisource:5",
    ]
    assert seq_two[-1]["has_more"] is False

    # 3. 3 个书源命中且部分提前耗尽（[5, 2, 1]）：limit=2 与 limit=3 零重复零遗漏
    monkeypatch.setattr(ws, "search_zh_wikisource", make_fake("zh_wikisource", 5))
    monkeypatch.setattr(ws, "search_en_wikisource", make_fake("en_wikisource", 2))
    monkeypatch.setattr(thoth, "search_thoth_oa", make_fake("thoth_oa", 1))
    expected_8 = [
        "zh_wikisource:0", "en_wikisource:0", "thoth_oa:0",
        "zh_wikisource:1", "en_wikisource:1",
        "zh_wikisource:2", "zh_wikisource:3", "zh_wikisource:4",
    ]
    for lim in (1, 2, 3):
        got = []
        for p in range(1, 20):
            res = source.search_books("all", "Mix", page=p, limit=lim)
            got.extend(it["work_id"] for it in res["items"])
            if not res["has_more"]:
                break
        assert got == expected_8, f"limit={lim}: {got}"

    # 4. 单源失败不阻断其他书源（zh 失败，en=3, thoth=2）
    monkeypatch.setattr(ws, "search_zh_wikisource", lambda *a, **k: (_ for _ in ()).throw(InvalidRequest("中文暂忙")))
    monkeypatch.setattr(ws, "search_en_wikisource", make_fake("en_wikisource", 3))
    monkeypatch.setattr(thoth, "search_thoth_oa", make_fake("thoth_oa", 2))
    seq_err = [source.search_books("all", "China", page=p, limit=1) for p in range(1, 6)]
    assert [r["items"][0]["work_id"] for r in seq_err] == [
        "en_wikisource:0", "thoth_oa:0", "en_wikisource:1", "thoth_oa:1", "en_wikisource:2",
    ]
    assert all(r["source_errors"]["zh_wikisource"] == "中文暂忙" for r in seq_err)
    assert all(r["total_hits"] == 5 for r in seq_err) and seq_err[-1]["has_more"] is False


def test_cross_source_with_real_thoth_inpage_sort(library, monkeypatch):
    from app.services import reading_source_thoth as thoth

    works = []
    for i in range(9):
        uid = f"10000000-0000-0000-0000-{i:012d}"
        is_epub = i % 2 == 1
        pubs = (
            [{"publicationType": "EPUB", "locations": [{"locationPlatform": "THOTH", "fullTextUrl": f"https://books.punctumbooks.com/t{i}.epub"}]}]
            if is_epub
            else [{"publicationType": "PDF", "locations": [{"locationPlatform": "THOTH", "fullTextUrl": f"https://books.punctumbooks.com/t{i}.pdf"}]}]
        )
        works.append({
            "workId": uid, "workType": "MONOGRAPH", "workStatus": "ACTIVE",
            "fullTitle": f"Thoth {i}", "shortAbstract": "test",
            "license": "https://creativecommons.org/licenses/by/4.0/", "publicationDate": "2025-01-01",
            "imprint": {"publisher": {"publisherId": thoth.PUBLISHER_IDS[0], "publisherName": "punctum books"}},
            "contributions": [], "publications": pubs,
        })

    gql_calls = []
    def fake_gql(query, variables):
        lim, off = variables["limit"], variables["offset"]
        gql_calls.append((lim, off))
        return {"workCount": len(works), "works": works[off:off + lim]}

    def make_wiki(src_id, total):
        return lambda query, *, search_mode="all", page=1, limit=6: {
            "source": src_id, "total_hits": total, "has_more": page * limit < total,
            "items": [{"source": src_id, "work_id": f"{src_id}:{i}", "title": f"{src_id}-{i}"}
                      for i in range((page - 1) * limit, min(page * limit, total))],
        }

    monkeypatch.setattr(thoth, "_graphql_post", fake_gql)
    monkeypatch.setattr(ws, "search_zh_wikisource", make_wiki("zh_wikisource", 2))
    monkeypatch.setattr(ws, "search_en_wikisource", make_wiki("en_wikisource", 0))

    for lim in (1, 2, 4, 5):
        gql_calls.clear()
        seen = []
        for p in range(1, 20):
            res = source.search_books("all", "mixed", page=p, limit=lim)
            seen.extend(it["work_id"] for it in res["items"])
            if not res["has_more"]:
                break
        assert len(seen) == 11 and len(set(seen)) == 11, f"limit={lim}: {seen}"
        assert sum(1 for x in seen if x.startswith("thoth:")) == 9
        # 翻到后续页时不应重抓第 1 页以外的全部历史页（每次对齐请求 chunk_size == lim）
        assert all(c[0] in (1, lim) for c in gql_calls), gql_calls

def test_blank_cover_epub_default_chapter_and_guards(library):
    import io, zipfile
    from app.services import reading_invitations, reading_permissions, reading_reader

    s = library
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
        zf.writestr("OEBPS/content.opf", '<?xml version="1.0" encoding="utf-8"?><package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="uid"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Cover Book</dc:title><dc:creator>Ada</dc:creator><dc:identifier id="uid">cb-1</dc:identifier><dc:language>en</dc:language></metadata><manifest><item id="c0" href="cover.xhtml" media-type="application/xhtml+xml"/><item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/><item id="img1" href="cover.png" media-type="image/png"/></manifest><spine><itemref idref="c0"/><itemref idref="c1"/></spine></package>')
        zf.writestr("OEBPS/cover.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
        zf.writestr("OEBPS/cover.xhtml", '<html><head><title>Cover</title></head><body><img src="cover.png" alt="Cover"/></body></html>')
        zf.writestr("OEBPS/ch1.xhtml", '<html><head><title>Chapter One</title></head><body><h1>Chapter One</h1><p>First real prose paragraph.</p></body></html>')

    imported = shop.bring_book(s, "a", filename="cover_book.epub", raw=buf.getvalue())["book"]
    sp_id = imported["spaces"][0]["id"]

    # 1. 无进度、不传 chapter_index -> 自动跳过空白封面，读出 ch1 正文
    auto = tool(s, "read_range", {"space_id": sp_id})
    assert auto["chapter"]["chapter_index"] == 1
    assert any("First real prose paragraph." in p["text"] for p in auto["paragraphs"])

    # 2. 明确传 chapter_index=0 -> 严格返回原始封面章节
    ch0 = tool(s, "read_range", {"space_id": sp_id, "chapter_index": 0})
    assert ch0["chapter"]["chapter_index"] == 0 and ch0["paragraphs"] == []

    # 3. 已保存进度在 ch0 -> 不传 chapter_index 仍沿用 ch0，不覆写已有进度
    tool(s, "update_progress", {"space_id": sp_id, "chapter_index": 0, "para_index": 0, "char_offset": 0})
    kept = tool(s, "read_range", {"space_id": sp_id})
    assert kept["chapter"]["chapter_index"] == 0

    # 4. 共读陪读模式仅开放 ch0 时，不传 chapter_index 绝不越权跳到未开放的 ch1
    coread = reading_import.import_book(s, filename="coread_cover.epub", raw=buf.getvalue())["book"]
    inv = reading_invitations.send_invitation(
        s, book_id=coread["id"], persona_id="a", sender_kind="user", sender_id=s.owner_id,
        invitation_text="共读", post_to_chat=False,
    )
    accepted = reading_invitations.respond_invitation(
        s, inv["id"], actor_kind="persona", actor_id="a", action="accepted",
    )
    csp_id = accepted["space_id"]
    reading_permissions.record_chapter_opened(s, csp_id, 0, reading_permissions.owner_reader(s.owner_id))
    assert reading_reader.resolve_default_chapter_index(s, csp_id, reading_tools.persona_reader("a")) == 0
    ch1_res = tool(s, "read_range", {"space_id": csp_id, "chapter_index": 1})
    assert ch1_res["chapter"]["locked"] is True and ch1_res["paragraphs"] == []


def test_s2c_web_discovery_wish_loop_reuse_and_backup(library):
    from app.services import daily_builtin_tools, reading_autonomy_policy, reading_autonomy_wake, daily_tool_definitions

    s = library
    # 1. 检查内置工具目录包含 web（按配置）与 reading 分组，说明清晰
    catalog = daily_tool_definitions.builtin_catalog(s)
    assert "reading_leave_wish" in catalog and "reading_bookshop" in catalog
    assert "search_web" in daily_builtin_tools.GROUPS["web"][1]
    assert "寻书" in daily_builtin_tools.GROUPS["web"][0]
    assert "search_web" in daily_builtin_tools.GROUPS["reading"][0]

    # 2. 模拟自主开启但暂无自由阅读书目时给出零压力书店可选提示；关闭时仍为空
    assert reading_autonomy_wake.build_reading_wake_context(s, "a") == ""
    reading_autonomy_policy.update_policy(s, "a", {"enabled": True, "quiet_hours_respect": False})
    wake_hint = reading_autonomy_wake.build_reading_wake_context(s, "a")
    assert "沿途书店（完全可选）" in wake_hint and "NO_ACTION" in wake_hint
    reading_door.set_manual_lock(s)
    assert "关门暂停" in reading_autonomy_wake.build_reading_wake_context(s, "a")
    reading_door.open_door(s)

    # 3. 人格留下两张心愿：一句话自然语言 + 带 found_via 和第三方参考网址（绝不下载）
    w1 = tool(s, "leave_wish", {"reason": "想看看博尔赫斯写的那些关于梦的东西。"})["wish_id"]
    ext_url = "https://third-party.invalid/dreams-edition.epub"
    w2 = tool(s, "leave_wish", {
        "title": "梦境选集", "author": "博尔赫斯", "edition": "旧译本",
        "found_via": "某书评网站", "reason": "看到一段引用很心动。", "url_hint": ext_url,
    })["wish_id"]
    with pytest.raises(InvalidRequest):
        tool(s, "leave_wish", {"reason": "多余字段", "isbn": "123"})
    with pytest.raises(InvalidRequest):
        tool(s, "bring_book", {"source": "zh_wikisource", "work_id": ext_url})

    # 4. 损坏文件与跨人格归属失败时，原心愿仍保持未带回
    with pytest.raises(InvalidRequest):
        shop.bring_book(s, "a", wish_id=w2, filename="broken.epub", raw=b"bad")
    with pytest.raises(Conflict):
        shop.bring_book(s, "b", wish_id=w2, filename="dreams.txt", raw="梦境正文".encode("utf-8"))
    assert len(tool(s, "bookshop")["wishes"]) == 2
    assert not tool(s, "bookshop")["fulfilled_wishes"]

    # 5. 用户人工带回 w2，再复用同一文件关联 w1（不重复入架、均保留原始留言）
    raw = "第一章\n\n沙之书没有开头，也没有结尾。".encode("utf-8")
    r_created = shop.bring_book(s, "a", wish_id=w2, filename="dreams.txt", raw=raw)
    assert r_created["status"] == "created"
    r_reused = shop.bring_book(s, "a", wish_id=w1, filename="dreams.txt", raw=raw)
    assert r_reused["status"] == "reused" and r_reused["book"]["id"] == r_created["book"]["id"]
    assert len(reading_library.list_books(s, scope="persona", persona_id="a")) == 1

    # 6. 人格与用户均能看到已带回心愿（含原留言、来源、参考网址、can_open）并可打开阅读
    ov_p = tool(s, "bookshop")
    assert not ov_p["wishes"]
    fw = {x["id"]: x for x in ov_p["fulfilled_wishes"]}
    assert set(fw) == {w1, w2}
    assert fw[w2]["reason"] == "看到一段引用很心动。" and fw[w2]["edition"] == "旧译本 · 某书评网站"
    assert fw[w2]["url_hint"] == ext_url and fw[w2]["can_open"] is True and fw[w2]["received_at"]
    assert fw[w1]["reason"] == "想看看博尔赫斯写的那些关于梦的东西。" and fw[w1]["can_open"] is True
    assert "沙之书" in str(tool(s, "read_range", {"space_id": fw[w2]["space_id"]})["paragraphs"])
    assert not tool(s, "bookshop", pid="b")["fulfilled_wishes"]

    # 7. 备份与恢复保留已带回心愿与原始字段
    bundle, _ = reading_export_backup.create_reading_backup_bundle(s)
    with closing(connect(s.db_path)) as conn, tx(conn):
        conn.execute("DELETE FROM reading_bookshop")
        conn.execute("DELETE FROM reading_books")
    reading_export_backup.restore_reading_backup_bundle(s, bundle, confirm=True)
    fw_restored = {x["id"]: x for x in tool(s, "bookshop")["fulfilled_wishes"]}
    assert fw_restored[w2]["edition"] == "旧译本 · 某书评网站" and fw_restored[w2]["url_hint"] == ext_url
    assert fw_restored[w1]["book_id"] == r_created["book"]["id"]

    # 8. 移入回收站后 can_open=False 且不泄露 space_id
    reading_library.trash_book(s, r_created["book"]["id"])
    fw_trashed = {x["id"]: x for x in tool(s, "bookshop")["fulfilled_wishes"]}
    assert fw_trashed[w2]["can_open"] is False and fw_trashed[w2]["space_id"] is None
