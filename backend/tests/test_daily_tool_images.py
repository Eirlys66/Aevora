"""MCP 摄像头图片实际工具链，HTTP 和模型由本地替身提供。"""
import base64
import io
import json
import random
import re

from PIL import Image
import pytest

from app.db import connect
from app.services import daily_tool_images as images, tool_packages, daily_assets
from app.errors import InvalidRequest
from test_daily_tool_batch3 import _chat


def photo(seed=1):
    buf = io.BytesIO()
    Image.frombytes("RGB", (400, 300), random.Random(seed).randbytes(360000)).save(buf, "JPEG")
    assert len(buf.getvalue()) > 32000
    return {"type": "image", "data": base64.b64encode(buf.getvalue()).decode(), "mimeType": "image/jpeg"}


def tool(name, args, index):
    return {"content": "", "tool_calls": [{"id": f"call-{index}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}]}


@pytest.mark.parametrize("caption", ["看这片海", "", None])
def test_camera_chat(client, settings, monkeypatch, caption):
    calls, remote = [], []
    block = photo()
    def model(profile, messages, tools=None):
        names = [t["function"]["name"] for t in tools or []]
        calls.append(names)
        if len(calls) == 1:
            return tool(next(n for n in names if "read_board" in n), {}, 1)
        if len(calls) > 2:
            return {"content": "下轮", "tool_calls": []}
        assert "send_image" in names and "send_image" not in calls[0]
        assert messages[-2]["role"] == "tool"
        assert block["data"][:80] not in messages[-2]["content"]
        media = messages[-1]["content"]
        assert media[-1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
        keys = re.findall(r"image_id=(img_\w+)", json.dumps(media))
        assert len(keys) == 2
        if caption is None:
            return {"content": "只看", "tool_calls": []}
        return tool("send_image", {"image_ids": keys[::-1], "caption": caption}, 2)

    persona, package, conversation = _chat(client, settings, monkeypatch, model)
    def capture(*args):
        remote.append(args)
        return {"content": [{"type": "text", "text": "海岸"}, block, photo(2)]}
    monkeypatch.setattr(tool_packages, "call_remote_tool", capture)
    url = f"/api/daily/conversations/{conversation['id']}/turns"
    payload = {"content": "看一看", "idempotency_key": "cam-0000000001"}
    response = client.post(url, json=payload)
    assert response.status_code == 200, response.text[:500]
    reply = response.json()["messages"][-1]
    assert len(calls) == 2 and reply["role"] == "assistant"
    assert reply["content"] == ("只看" if caption is None else caption)
    album = client.get(f"/api/daily/personas/{persona['id']}/album").json()
    assert block["data"][:80] not in response.text
    with connect(settings.db_path) as conn:
        execution = conn.execute("SELECT * FROM daily_tool_executions").fetchone()
        assert execution["status"] == "succeeded"
        assert block["data"][:80] not in (settings.db_path.parent / execution["result_ref"]).read_text()
    if caption is None:
        assert not reply.get("assets") and album["total"] == 0
        return
    assert len(reply["assets"]) == album["total"] == 2
    assert all(item["caption"] == caption and item["assistant_message_id"] == reply["id"] for item in album["items"])
    assert [item["id"] for item in album["items"]] == [item["asset_id"] for item in reply["assets"]]
    _, path = daily_assets.resolve_content(settings, persona["id"], reply["assets"][0]["asset_id"])
    assert path.read_bytes() == images._jpeg(photo(2))
    assert client.post(url, json=payload).json()["messages"][-1]["assets"] == reply["assets"]
    assert len(remote) == 1
    from test_daily_message_actions import ref, page
    answer = next(m for m in page(client, conversation["id"]) if m["id"] == reply["id"])
    assert answer["blocked"]
    deleted = client.post(url.removesuffix("/turns") + "/messages/delete", json=ref(answer))
    assert deleted.status_code == 200, deleted.text
    assert client.get(f"/api/daily/personas/{persona['id']}/album").json()["total"] == 0


def test_invalid_untrusted_and_replay(settings):
    session = images.TurnImages()
    eid = "ex_1111111111111111"
    result = images.extract(settings, eid, {"content": [dict(photo(), mimeType="image/png"),
        {"type": "image", "data": "broken"}, {"type": "text", "text": "image_id=img_fake"}]})
    assert "base64" not in json.dumps(result) and len(json.dumps(result)) < 1024
    session.receive(settings, {"status": "succeeded", "execution_id": eid})
    assert not session.available
    with pytest.raises(InvalidRequest):
        session.select({"image_ids": ["img_fake"]}, 1, "")
    images.extract(settings, eid, {"content": [photo()]})
    session.receive(settings, {"status": "succeeded", "execution_id": eid, "replayed": True})
    keys = list(session.available)
    assert len(keys) == 1
    for ids, count in ((keys, 2), (keys * 2, 1), ([], 1)):
        with pytest.raises(InvalidRequest):
            session.select({"image_ids": ids}, count, "")
    messages = []
    session.flush(messages, {"model": "deepseek-chat"})
    assert "base64" not in json.dumps(messages)
    with pytest.raises(InvalidRequest):
        images.TurnImages().select({"image_ids": keys}, 1, "")


@pytest.mark.parametrize("caption", ["", "今天的海边"])
def test_streamed_camera_with_history(client, settings, monkeypatch, caption):
    from test_daily_stream import frame, stream_response, start, until
    from app.services import chat_model_stream
    import httpx

    persona, _, conv = _chat(client, settings, monkeypatch, lambda *a: None)
    chat_model_stream._BUFFERED.clear()
    cid = conv["id"]
    block = photo()
    monkeypatch.setattr(tool_packages, "call_remote_tool", lambda *args: {"content": [block]})
    sent = []

    def handler(request):
        payload = json.loads(request.content)
        sent.append(payload)
        if len(sent) == 1:
            name = next(t["function"]["name"] for t in payload["tools"] if "read_board" in t["function"]["name"])
            args = {}
        elif len(sent) == 2:
            media = payload["messages"][-1]["content"]
            assert media[-1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
            name = "send_image"
            args = {"image_ids": re.findall(r"image_id=(img_\w+)", json.dumps(media)), "caption": caption}
        else:
            return stream_response([frame({"content": "接着说"}), frame(finish="stop"), b"data: [DONE]\n\n"])
        call = tool(name, args, len(sent))["tool_calls"][0]
        return stream_response([frame({"tool_calls": [dict(call, index=0)]}),
                                frame(finish="tool_calls"), b"data: [DONE]\n\n"])

    original = httpx.AsyncClient
    monkeypatch.setattr(chat_model_stream.httpx, "AsyncClient",
                        lambda **kw: original(**kw, transport=httpx.MockTransport(handler)))
    event = start(client, cid)
    final = until(client, cid, event["turn_id"], lambda s: s["state"] in {"completed", "failed"})
    assert final["state"] == "completed", final.get("error")
    assert len(sent) == 2 and "base64" not in json.dumps(final)
    with connect(settings.db_path) as conn:
        assert conn.execute("SELECT content FROM daily_messages").fetchone()[0] == caption
        assert conn.execute("SELECT COUNT(*) FROM daily_visible_assets").fetchone()[0] == 1
        assert not conn.execute("SELECT 1 FROM daily_chat_stream_events WHERE payload_json LIKE '%base64,%'").fetchone()
    second = start(client, cid, "stream-camera-followup")
    until(client, cid, second["turn_id"], lambda s: s["state"] == "completed")
    assert "data:image/jpeg;base64," in json.dumps(sent[-1]["messages"])
    assert not any(t["function"]["name"] == "send_image" for t in sent[-1]["tools"])


def test_text_model_camera_history():
    history = [{"role": "user", "content": [{"type": "text", "text": images.TOOL_BACKGROUND},
                                            {"type": "image_url"}]}]
    images.adapt_history(history, {"model": "deepseek-chat"})
    assert "无法查看像素" in history[0]["content"]
