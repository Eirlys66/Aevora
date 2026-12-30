import json
from contextlib import closing
import httpx
import pytest
from app.db import connect
from test_daily_stream import setup, transport, frame, stream_response, until


@pytest.fixture(scope="module", autouse=True)
def ready_tokenizer():
    # The stream helper measures a 5s model deadline. Keep the initial dictionary build outside it.
    import jieba
    jieba.initialize()


def send(client, cid, content, key, expected="completed", **kwargs):
    route = "action" if "action" in kwargs else "start"
    result = client.post(f"/api/daily/conversations/{cid}/turns/{route}",
                         json=dict(content=content, idempotency_key=key, **kwargs))
    if isinstance(expected, int):
        assert result.status_code == expected, result.text
        return
    assert result.status_code == 202, result.text
    state = until(client, cid, result.json()["turn_id"], lambda s: s["state"] in {"completed","failed","interrupted"})
    assert state["state"] == expected, state
    return state


def page(client, cid):
    result = client.get(f"/api/daily/conversations/{cid}/messages?paged=true")
    assert result.status_code == 200, result.text
    return result.json()["messages"]


def ref(m):
    return {k: m[k] for k in ["id","role","fingerprint"]}


def action(m, name="regenerate"):
    return {"turn_id": m["turn_id"], "turn_version": m["turn_version"], "action": name}


def response(text):
    return stream_response([frame({"content":text}, "stop"), b"data: [DONE]\n\n"])


def test_replacement(client, setup, transport, settings):
    calls = []
    def handler(req):
        calls.append(json.loads(req.content))
        return response("回答" + str(len(calls)))
    transport(handler)
    send(client, setup, "第一问", "original-1")
    user, answer = page(client, setup)
    op = action(answer)
    send(client, setup, "第一问", "regenerate-1", **op)
    send(client, setup, "第一问", "regenerate-1", **op)
    assert len(calls) == 2 and calls[1].get("tools") == calls[0].get("tools") and calls[1].get("tool_choice") == "none"
    assert "回答1" not in json.dumps(calls[1], ensure_ascii=False)
    send(client, setup, "第一问", "regenerate-2", 409, **op)
    u, a = page(client, setup)
    assert a["id"] == answer["id"] and a["content"] == "回答2"
    send(client, setup, "第二问", "edit-key01", **action(u,"edit_resend"))
    assert "第一问" not in json.dumps(calls[-1], ensure_ascii=False)
    assert "第二问" in json.dumps(calls[-1], ensure_ascii=False)
    assert [m["content"] for m in page(client, setup)] == ["第二问","回答3"]
    with closing(connect(settings.db_path)) as c:
        assert c.execute("SELECT count(*) FROM daily_turns").fetchone()[0] == 1
        assert not c.execute("SELECT 1 FROM daily_chat_stream_events WHERE payload_json LIKE '%回答1%'").fetchone()


@pytest.mark.parametrize("buffered", [False, True])
def test_reasoning_retry_and_failed_edit(client, setup, transport, buffered):
    def empty(req):
        msg = {"reasoning_content":"公开过程", "content":" "}
        if buffered:
            return httpx.Response(200,json={"choices":[{"message":msg,"finish_reason":"stop"}]})
        return stream_response([frame(msg,"stop"), b"data: [DONE]\n\n"])
    transport(empty)
    send(client, setup, "提问", "original-2", "failed")
    u, = page(client, setup)
    assert u["unfinished"] == "reasoning_only"
    assert u["presentation_attempts"][0]["items"][0]["kind"] == "thinking"
    transport(lambda req: response("保留回答"))
    send(client, setup, "提问", "retry-0001", **action(u,"retry"))
    u, a = page(client, setup)
    transport(empty)
    send(client, setup, "新提问", "edit-fail", "failed", **action(u,"edit_resend"))
    u, a = page(client, setup)
    assert a["replacement_failed"] and u["content"] == "提问" and a["content"] == "保留回答"
    assert len(a["presentation_attempts"]) == 1


def test_quote_and_delete(client, setup, transport):
    calls = []
    def handler(req):
        calls.append(json.loads(req.content))
        return response("引用对象" if len(calls)==1 else "其余回复")
    transport(handler)
    send(client, setup, "原问题", "original-3")
    u, a = page(client, setup)
    send(client, setup, "继续", "quote-0001", quote=ref(a))
    assert "引用人格原话" in json.dumps(calls[-1],ensure_ascii=False)
    assert page(client,setup)[2]["quote"]["id"] == a["id"]
    send(client, setup, "继续", "quote-0001", 409, quote=ref(u))
    send(client, setup, "原问题", "stale-key", 409, **action(a))
    url = f"/api/daily/conversations/{setup}/messages/delete"
    for _ in range(2):
        assert client.post(url,json=ref(a)).status_code == 200
    items = page(client,setup)
    assert len(items)==3 and items[0]["id"]==u["id"] and items[1]["quote"]["unavailable"]
    send(client,setup,"再问一次","original-4")
    assert "引用对象" not in json.dumps(calls[-1],ensure_ascii=False)
    assert client.post(url,json=ref(items[1])).status_code == 200
    assert items[2]["id"] in {m["id"] for m in page(client,setup)}


def test_tools_execute_once_and_change_guard(client, setup, transport, monkeypatch):
    from app.services import daily_tool_dispatch
    calls, executions = [], []
    def handler(req):
        calls.append(json.loads(req.content))
        if len(calls)==1:
            call = {"index":0,"id":"one","type":"function","function":{"name":"list_memories","arguments":"{}"}}
            return stream_response([frame({"tool_calls":[call]},"tool_calls"),b"data: [DONE]\n\n"])
        return response("结果已获取")
    def execute(*args, **kwargs):
        executions.append(1)
        return '{"ok":true}'
    monkeypatch.setattr(daily_tool_dispatch, "_run_memory_tool", execute)
    transport(handler)
    send(client,setup,"看一下","once-key1")
    u,a = page(client,setup)
    assert "工具操作" in u["blocked"]
    send(client,setup,"修改内容","guard-001",409,**action(u,"edit_resend"))
    send(client,setup,"看一下","guard-002",**action(a))
    assert executions == [1] and len(calls)==3 and calls[-1].get("tools") == calls[0].get("tools") and calls[-1].get("tool_choice") == "none"


def test_edit_queued_profile_and_attachment(client, setup, transport, settings):
    from test_daily_assets import _upload
    from test_daily_user_profile import change
    from app.services import daily_user_profile_store as store
    change(client, "enabled", True)
    with closing(connect(settings.db_path)) as c:
        pid = c.execute("SELECT persona_id FROM daily_conversations WHERE id=?", (setup,)).fetchone()[0]
    asset = _upload(client, pid, setup).json()["asset"]
    calls = []
    def handler(req):
        calls.append(json.loads(req.content))
        return response("完成")
    transport(handler)
    send(client,setup,"旧问题","assets-key",asset_ids=[asset["id"]])
    u,_ = page(client,setup)
    assert u["assets"] and not u["blocked"]
    send(client,setup,"新问题","assets-edit",**action(u,"edit_resend"))
    u,a = page(client,setup)
    assert not u.get("assets") and "data:image" not in json.dumps(calls[-1])
    with closing(connect(settings.db_path)) as c:
        job, = c.execute("SELECT * FROM daily_user_profile_jobs WHERE source_id=?", (u["id"],)).fetchall()
        assert store.loads(job["payload"])["evidence"][u["id"]]["content"] == "新问题"
        c.execute("UPDATE daily_user_profile_jobs SET status='done' WHERE source_id=?", (u["id"],))
    send(client,setup,"不可改","assets-edit2",409,**action(u,"edit_resend"))
    send(client,setup,"新问题","assets-regen",**action(a))


def test_truncated_thinking_is_not_normal_stop(client,setup,transport):
    transport(lambda req: stream_response([frame({"reasoning_content":"部分过程"},"length"), b"data: [DONE]\n\n"]))
    send(client,setup,"提问","length-001","failed")
    assert page(client,setup)[0]["unfinished"]!="reasoning_only"


def test_cross_scope_and_busy_rejected(client,setup,transport,settings):
    transport(lambda req:response("原回答"))
    send(client,setup,"原问题","scope-key1")
    u,a = page(client,setup)
    with closing(connect(settings.db_path)) as c:
        pid = c.execute("SELECT persona_id FROM daily_conversations WHERE id=?", (setup,)).fetchone()[0]
    other = client.post("/api/daily/conversations",json={"persona_id":pid}).json()["id"]
    send(client,other,"另问","scope-002",409,quote=ref(a))
    assert client.post(f"/api/daily/conversations/{other}/messages/delete",json=ref(u)).status_code==409
    transport(lambda req:stream_response([frame({"content":"临时回答"}),None]))
    url=f"/api/daily/conversations/{setup}"
    payload=dict(content="原问题",idempotency_key="scope-003",**action(a))
    for _ in range(2):
        assert client.post(url+"/turns/action",json=payload).status_code==202
    send(client,setup,"另问","scope-004",409)
    assert client.post(url+"/messages/delete",json=ref(u)).status_code==409
    client.post(url+"/stop")
    until(client,setup,u["turn_id"],lambda s:s["state"] in {"failed","interrupted"})
    assert [m["content"] for m in page(client,setup)] == ["原问题","原回答"]


@pytest.mark.parametrize("status", ["completed", "incomplete"])
def test_subscription_only_public_summary(client, setup, monkeypatch, status):
    from app.services import chatgpt_model, daily_turn_run
    original = daily_turn_run.get_chat_profile
    monkeypatch.setattr(daily_turn_run, "get_chat_profile",
                        lambda settings, role="assistant_primary": dict(original(settings, role), provider="chatgpt_subscription"))

    async def request(profile, messages, tools, writer, **options):
        writer.thinking("公开摘要")
        return chatgpt_model._result({"status":status,"output":[{"type":"reasoning","summary":[]}]}, profile, tools)

    monkeypatch.setattr(chatgpt_model,"request",request)
    send(client,setup,"提问","summary-request","failed")
    u, = page(client,setup)
    assert (u["unfinished"] == "reasoning_only") == (status == "completed")
    assert u["presentation_attempts"][0]["items"][0]["kind"] == "thinking"


def test_noop_profile_does_not_lock_edit(client, setup, transport, settings, monkeypatch):
    from app.services import daily_user_profile_jobs as jobs
    from test_daily_user_profile import change
    change(client, "enabled", True)
    transport(lambda req: response("完成"))
    send(client,setup,"原提问","noop-send")
    monkeypatch.setattr(jobs,"get_chat_profile",lambda *args: {"model":"test"})
    job = jobs.claim(settings)
    assert jobs.apply_result(settings,job,{"parsed":{"updates":[],"state":None}})
    u,_ = page(client,setup)
    assert not u["blocked"]
    send(client,setup,"新提问","noop-edit",**action(u,"edit_resend"))
    assert page(client,setup)[0]["content"]=="新提问"


def test_deleted_source_hidden_from_saved_recall(client,setup,transport,monkeypatch):
    from app.services import daily_recall_engine
    transport(lambda req: response("普通回答"))
    send(client,setup,"隐藏原话","hidden-01")
    first, _ = page(client,setup)
    async def prepare(*args,**kwargs):
        return {"engine":"v3","context":"隐藏原话","reserved":[],"scores":{},"injected":[],
                "_t0":{"items":[{"role":"user","message_id":first["id"],"content":"隐藏原话"}]}}
    monkeypatch.setattr(daily_recall_engine,"prepare",prepare)
    send(client,setup,"另一问","hidden-02")
    reply=page(client,setup)[-1]
    base=f"/api/daily/conversations/{setup}/messages"
    url=f"{base}/{reply['id']}/recall"
    assert "隐藏原话" in client.get(url).text
    assert client.post(base+"/delete",json=ref(first)).status_code==200
    assert "隐藏原话" not in client.get(url).text


def test_invitation_cannot_be_edited_as_plain_text(client, settings, setup, transport):
    from app.services import daily_message_actions, reading_invitations, reading_import
    with closing(connect(settings.db_path)) as c:
        pid = c.execute("SELECT persona_id FROM daily_conversations WHERE id=?", (setup,)).fetchone()[0]
    book = reading_import.import_book(settings, filename="sample.txt", raw="第一章 车站\n文字。".encode())["book"]["id"]
    reading_invitations.send_invitation(
        settings, book_id=book, persona_id=pid, sender_kind="user", sender_id=settings.owner_id,
        invitation_text="原邀请", conversation_id=setup, idempotency_key="read-audit-001")
    m = page(client, setup)[-1]
    assert m["reading_invitation"]["invitation_text"] == "原邀请" and not m.get("turn_version")
    with closing(connect(settings.db_path)) as c:
        token = daily_message_actions.version(c, daily_message_actions.latest(c, setup))
    transport(lambda *_: pytest.fail("invitation dispatched to model"))
    send(client, setup, "edited", "read-audit-002", 409, **action(dict(m, turn_version=token), "edit_resend"))
    assert page(client, setup)[-1]["content"] == m["content"]
    assert client.post(f"/api/daily/conversations/{setup}/messages/delete", json=ref(m)).status_code == 200
    assert all(item["id"] != m["id"] for item in page(client, setup))
    detail = reading_invitations.get_invitation_detail(settings, m["reading_invitation"]["id"], persona_id=pid)
    assert detail["invitation"]["status"] == "pending"
    assert detail["invitation"]["invitation_text"] == "原邀请"
