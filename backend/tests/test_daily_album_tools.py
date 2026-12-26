import asyncio
import base64
from contextlib import closing
import json
import pytest

from app.db import connect
from app.errors import InvalidRequest
from app.services import daily_album_tools as album, daily_image_providers as providers
from app.services import daily_image_settings as prefs
from test_daily_tool_images import photo, tool
from test_daily_tool_batch3 import _chat
from test_daily_message_actions import page, ref


def enable(client, pid, **changes):
    path = f"/api/daily/personas/{pid}/image-settings"
    cfg = dict(album=True,generate=True,provider="images",model="draw-test",
               base_url="https://images.example.org/v1",api_key="test-secret",daily_limit=1)
    result = client.put(path,json={**cfg,**changes})
    assert result.status_code == 200, result.text
    assert "test-secret" not in result.text and "test-secret" not in client.get(path).text
    return path


@pytest.mark.parametrize("caption",["海面上的光",""])
def test_generate_then_browse(client, settings, monkeypatch, caption):
    calls, requests = [], []
    def post(url, body, key):
        requests.append(json.loads(body))
        assert key=="test-secret" and url.endswith("/v1/images/generations")
        return json.dumps({"data":[{"b64_json":photo()["data"]}]}).encode()
    monkeypatch.setattr(providers,"_https",post)
    def model(profile,messages,tools=None):
        calls.append(messages.copy())
        if len(calls)==1:
            return tool("generate_and_send_image",{"prompt":"ocean","caption":caption},1)
        if len(calls)==2:
            return tool("list_album",{"sender":"assistant","query":caption[:1]},2)
        if len(calls)==3:
            result=json.loads(messages[-1]["content"])
            return tool("read_album_item",{"item_id":result["items"][0]["item_id"]},3)
        if len(calls)==4:
            assert not any(t["function"]["name"]=="send_image" for t in tools)
            return {"content":"已回看","tool_calls":[]}
        if len(calls)==5:
            return tool("generate_and_send_image",{"prompt":"again"},5)
        return {"content":"今天不画了","tool_calls":[]}
    p,_,c=_chat(client,settings,monkeypatch,model)
    pid=p["id"]
    path=enable(client,pid)
    def send(cid,idx):
        payload={"content":"给我看看","idempotency_key":f"album-00000{idx}"}
        result=client.post(f"/api/daily/conversations/{cid}/turns",json=payload)
        assert result.status_code==200,result.text[:500]
        return result.json()["messages"][-1]
    reply=send(c["id"],1)
    assert reply["content"]==caption and len(reply["assets"])==1
    assert send(c["id"],1)["id"]==reply["id"]
    assert requests==[dict(model="draw-test",prompt="ocean",n=1,size="1024x1024")]
    other=client.post("/api/daily/conversations",json={"persona_id":pid}).json()["id"]
    assert send(other,2)["content"]=="已回看"
    assert json.loads(calls[3][-2]["content"])["text"]==caption
    assert calls[3][-1]["content"][-1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert send(other,3)["content"]=="今天不画了"
    assert len(requests)==1 and "次数已用完" in calls[-1][-1]["content"]
    if caption:
        assert caption not in json.dumps(calls[4],ensure_ascii=False)
    item=album.album(settings,pid,{})[0]["items"][0]
    args={"item_id":item["item_id"]}
    stranger=client.post("/api/daily/personas",json={"label":"另一位","ai_persona":"好"}).json()["id"]
    enable(client,stranger)
    with pytest.raises(InvalidRequest):
        album.album(settings,stranger,args,True)
    with closing(connect(settings.db_path)) as conn:
        assert len(album.definitions(conn,pid,True))==2
        assert len(album.definitions(conn,pid,False))==3
    ans=page(client,c["id"])[-1]
    assert client.post(f"/api/daily/conversations/{c['id']}/messages/delete",json=ref(ans)).status_code==200
    with pytest.raises(InvalidRequest):
        album.album(settings,pid,args,True)
    assert client.put(path,json={"base_url":"https://new.example.org/v1"}).status_code==422


def test_cli_protocol_and_limits(tmp_path,monkeypatch):
    home=tmp_path/"independent"
    home.mkdir()
    (home/"auth.json").write_text("{}")
    binary=tmp_path/"fake-cli"
    binary.write_text("""#!/usr/bin/python3
import sys,json,os
assert 'OPENAI_API_KEY' not in os.environ
for line in sys.stdin:
    request=json.loads(line)
    if request['method']=='initialized':continue
    if request['method']=='thread/start':
        assert request['params']['ephemeral'] and request['params']['sandbox']=='read-only'
    print(json.dumps(dict(id=request['id'],result={'thread':{'id':'t'}})),flush=True)
    if request['method']=='turn/start':
        assert 'ocean' in str(request)
        print(json.dumps(dict(method='item/completed',params=dict(threadId='t',item=dict(type='imageGeneration',status='completed',result='aW1n')))),flush=True)
        print(json.dumps(dict(method='turn/completed',params=dict(threadId='t',turn=dict(status='completed')))),flush=True)
""")
    binary.chmod(0o700)
    monkeypatch.setenv("AEVORA_IMAGE_CODEX_BIN",str(binary))
    monkeypatch.setenv("AEVORA_IMAGE_CODEX_HOME",str(home))
    monkeypatch.setenv("OPENAI_API_KEY","unused")
    assert asyncio.run(providers.codex_request("ocean","square"))==b"img"
    with pytest.raises(ValueError):
        providers._artifact({"status":"completed","savedPath":str(binary)},home,home)
    with pytest.raises(ValueError):
        providers._https("https://127.0.0.1/private")


@pytest.mark.parametrize("wake,enabled",[(True,True),(True,False),(False,True)])
def test_wake_and_unknown_result(client,settings,monkeypatch,wake,enabled):
    requests, model_calls = [], []
    async def provider(*args):
        requests.append(1)
        if not wake:
            raise TimeoutError()
        return base64.b64decode(photo()["data"])
    monkeypatch.setattr(providers,"generate",provider)
    def model(profile,messages,tools=None):
        model_calls.append([t["function"]["name"] for t in tools or []])
        if len(model_calls)<=2 and (enabled or len(model_calls)==1):
            return tool("generate_and_send_image",{"prompt":"sunrise"},len(model_calls))
        return {"content":"[NO_ACTION]" if wake else "没有成功","tool_calls":[]}
    p,_,c=_chat(client,settings,monkeypatch,model)
    pid=p["id"]
    enable(client,pid,wake=enabled,daily_limit=5)
    client.put("/api/daily/autonomy/settings",params={"persona_id":pid},json={"quiet_hours_enabled":False})
    path=f"/api/daily/conversations/{c['id']}"
    result=client.post(path+("/wake" if wake else "/turns"),json={
        "idempotency_key":"album-check-123",**({"source":"natural"} if wake else {"content":"draw"})})
    assert result.status_code==200,result.text[:200]
    assert ("generate_and_send_image" in model_calls[0])==enabled
    assert len(requests)==int(enabled)
    assert len(album.album(settings,pid,{})[0]["items"])==int(wake and enabled)
    if wake:
        assert bool(result.json()["turn"]["assistant_message_id"])==enabled


def test_both_senders_one_file(client, settings, monkeypatch):
    from app.services import daily_distillation as distill, daily_assets
    def model(*a,**kw):
        return tool("generate_and_send_image",{"prompt":"same"},1)
    p,_,c=_chat(client,settings,monkeypatch,model)
    pid=p["id"]
    enable(client,pid)
    raw=base64.b64decode(photo()["data"])
    async def provider(*args):
        return raw
    monkeypatch.setattr(providers,"generate",provider)
    path=f"/api/daily/conversations/{c['id']}"
    data=album.daily_tool_images.encode_image_bytes(raw)
    asset=client.post(path+"/assets",data={"persona_id":pid,"kind":"image"},
                      files={"file":("pic.jpg",data,"image/jpeg")}).json()["asset"]
    result=client.post(path+"/turns",json={"content":"draw","asset_ids":[asset["id"]],"idempotency_key":"same-picture"})
    assert result.status_code==200,result.text[:200]
    msgs=result.json()["messages"]
    with closing(connect(settings.db_path)) as conn:
        assets=distill._batch_image_assets(conn,msgs)
        assert len(assets)==2 and len({a["id"] for a in assets})==1
        scope={"messages":msgs,"assets":[dict(asset_id=a["id"],sha256=a["sha256"],binding_id=a["binding_id"]) for a in assets]}
        restored=distill._load_frozen_assets(conn,{"scope_json":json.dumps(scope)})
    monkeypatch.setattr(daily_assets,"read_description",lambda *a:"测试")
    notes=distill.prepare_media_notes(settings,restored,None)
    assert {(n["sender"],n["message_id"]) for n in notes}=={(m["role"],m["id"]) for m in msgs}


def test_streamed_codex_image(client,settings,monkeypatch,tmp_path):
    import httpx
    from app.services import chat_model_stream
    from test_daily_stream import frame, stream_response, start, until
    chat_model_stream._BUFFERED.clear()
    p,_,c=_chat(client,settings,monkeypatch,lambda *a:None)
    home=tmp_path/"isolated"
    home.mkdir()
    (home/"auth.json").write_text("{}")
    monkeypatch.setenv("AEVORA_IMAGE_CODEX_HOME",str(home))
    monkeypatch.setenv("AEVORA_IMAGE_CODEX_BIN","/bin/false")
    enable(client,p["id"],provider="codex",api_key="",model="",base_url="")
    requested=[]
    async def codex(prompt,shape):
        requested.append((prompt,shape))
        return base64.b64decode(photo()["data"])
    monkeypatch.setattr(providers,"codex_request",codex)
    def handler(request):
        call=tool("generate_and_send_image",dict(prompt="lighthouse",shape="portrait"),1)["tool_calls"][0]
        return stream_response([frame({"tool_calls":[dict(call,index=0)]}),frame(finish="tool_calls"),b"data: [DONE]\n\n"])
    original=httpx.AsyncClient
    monkeypatch.setattr(chat_model_stream.httpx,"AsyncClient",
                        lambda **kw:original(**kw,transport=httpx.MockTransport(handler)))
    event=start(client,c["id"])
    final=until(client,c["id"],event["turn_id"],lambda s:s["state"] in {"completed","failed"})
    assert final["state"]=="completed" and requested==[("lighthouse","portrait")]
    assert len(page(client,c["id"])[-1]["assets"])==1
    assert "base64," not in json.dumps(final)
    with closing(connect(settings.db_path)) as conn:
        job=json.loads(conn.execute("SELECT value FROM meta WHERE key=?",("image_job:"+event["turn_id"],)).fetchone()[0])
        assert job["state"]=="published"


def test_url_result_no_credentials_and_cli_saved_path(tmp_path,monkeypatch):
    calls=[]
    def http(url,body=None,key=None):
        calls.append((url,key))
        if body:
            return b'{"data":[{"url":"https://cdn.example.org/pic"}]}'
        return b"pic"
    monkeypatch.setattr(providers,"_https",http)
    cfg=dict(model="test",base_url="https://images.example.org/v1",api_key="key")
    assert providers.images_request(cfg,"test","square")==b"pic"
    assert calls[-1]==("https://cdn.example.org/pic",None)
    path=tmp_path/"generated_images"/"a.png"
    path.parent.mkdir()
    path.write_bytes(b"pic")
    assert providers._artifact({"status":"completed","savedPath":str(path)},tmp_path/"work",tmp_path)==b"pic"


def test_image_settings_exposes_used_today_and_cli_issue(client, settings, monkeypatch):
    from app.db import connect
    from app.services import daily_image_settings as prefs

    monkeypatch.delenv("AEVORA_IMAGE_CODEX_BIN", raising=False)
    monkeypatch.delenv("AEVORA_IMAGE_CODEX_HOME", raising=False)
    persona = client.post("/api/daily/personas", json={"label": "额度回显测试"}).json()
    r0 = client.get(f"/api/daily/personas/{persona['id']}/image-settings")
    assert r0.status_code == 200
    d0 = r0.json()
    assert d0["used_today"] == 0
    assert d0["cli_ready"] is False
    assert "AEVORA_IMAGE_CODEX_BIN" in d0["cli_issue"]

    # Reserve one turn quota and verify used_today increments to 1
    assert client.put(
        f"/api/daily/personas/{persona['id']}/image-settings",
        json={"generate": True, "provider": "images", "base_url": "https://img.example/v1", "model": "img-1", "api_key": "k-1"},
    ).status_code == 200
    conn = connect(settings.db_path)
    try:
        prefs.reserve(conn, persona["id"], "turn-q1", False, "fp-1", "att-1")
    finally:
        conn.close()
    r1 = client.get(f"/api/daily/personas/{persona['id']}/image-settings")
    assert r1.status_code == 200
    assert r1.json()["used_today"] == 1


@pytest.mark.parametrize("source", ["codex", "images"])
def test_preview_without_autonomy(client, settings, monkeypatch, source, tmp_path):
    pid = client.post("/api/daily/personas", json={"label":"试画"}).json()["id"]
    monkeypatch.setattr(prefs, "cli_paths", lambda: (tmp_path, tmp_path))
    path = enable(client, pid, generate=False, album=False, provider=source, daily_limit=2)
    calls = []

    async def generate(cfg, prompt, shape):
        calls.append((cfg["provider"], prompt, shape, cfg["api_key"]))
        return base64.b64decode(photo()["data"])

    monkeypatch.setattr(providers, "generate", generate)
    ticket = {"preview_token":client.get(path).json()["preview_token"]}
    with closing(connect(settings.db_path)) as conn:
        count = conn.execute("SELECT COUNT(*) FROM daily_assets").fetchone()[0]
        assert client.post(path+"/preview", json={**ticket,"prompt":"private"}).status_code == 422
        result = client.post(path+"/preview", json=ticket)
        assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
        assert base64.b64decode(result.json()["image"]).startswith(b"\xff\xd8")
        assert conn.execute("SELECT COUNT(*) FROM daily_assets").fetchone()[0] == count
        assert not conn.execute("SELECT key FROM meta WHERE key LIKE 'image_job:%'").fetchone()
        assert client.post(path+"/preview", json=ticket).status_code == 422
    assert len(calls) == 1 and calls[0][:3] == (source,"白纸中央的蓝色水彩圆形，白色背景，无文字。","square")
    if source == "images":
        assert calls[0][3] == "test-secret"
    view = client.get(path).json()
    assert not view["generate"] and view["used_today"] == 1
    client.put(path, json={"model":"new-model"})
    assert client.post(path+"/preview",json={"preview_token":view["preview_token"]}).status_code == 422
    assert len(calls) == 1


@pytest.mark.parametrize("error", [TimeoutError(), ValueError("test-secret")])
def test_preview_failure_consumes_shared_quota(client, settings, monkeypatch, error):
    pid = client.post("/api/daily/personas", json={"label":"失败试画"}).json()["id"]
    path = enable(client, pid)

    async def fail(*args):
        raise error

    monkeypatch.setattr(providers, "generate", fail)
    result = client.post(path+"/preview",json={"preview_token":client.get(path).json()["preview_token"]})
    assert "error" in result.json() and "test-secret" not in result.text
    assert ("超时" in result.json()["error"]) == isinstance(error, TimeoutError)
    with closing(connect(settings.db_path)) as conn, pytest.raises(InvalidRequest, match="次数"):
        prefs.reserve(conn, pid, "turn-1", False, "hash", "attempt")


def test_parallel_preview_reservations(client, settings):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    pid = client.post("/api/daily/personas", json={"label":"并发试画"}).json()["id"]
    path = enable(client, pid, daily_limit=3)
    token = client.get(path).json()["preview_token"]
    gate = Barrier(2)

    def attempt():
        gate.wait(timeout=5)
        try:
            prefs.reserve_preview(settings, pid, token)
        except InvalidRequest:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        workers = [pool.submit(attempt) for _ in range(2)]
        assert sorted(worker.result() for worker in workers) == [False, True]
    assert client.get(path).json()["used_today"] == 1


def test_cli_file_id_is_not_a_delivered_image(tmp_path):
    with pytest.raises(providers.ImageSourceError, match="文件编号"):
        providers._artifact({"status":"completed", "fileId":"opaque"}, tmp_path, tmp_path)
