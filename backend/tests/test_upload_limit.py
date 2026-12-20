"""上传上限测试：重点不是"能拒绝大文件"，而是**没有 Content-Length 时也能拒绝**。

原实现只看请求头，分块传输（`Transfer-Encoding: chunked`）不带 Content-Length，
检查会被整段跳过，Starlette 照样把请求体缓冲到 /tmp（磁盘）或内存，
之后才由服务层拒绝。这几条用例就是钉住那条绕过路径。

分块传输无法用 ``files=`` 表达（httpx 会自动算 Content-Length），
所以这里直接在 ASGI 层驱动应用：手工构造 ``scope`` 与 ``receive``，
精确控制"有没有 content-length"和"实际发多少字节"。
"""

from __future__ import annotations

import asyncio
import json

from app.main import create_app
from app.config import get_settings

CHUNK = b"x" * (1024 * 1024)

BOUNDARY = "----aevora-test-boundary"
MULTIPART = f"multipart/form-data; boundary={BOUNDARY}".encode()

# 必须是**合法的 multipart 前缀**。若直接发垃圾字节，python-multipart 会在头几个
# 字节就报 400，请求压根走不到"累计字节数"那一步，测到的就不是守卫的行为了。
PREAMBLE = (
    f"--{BOUNDARY}\r\n"
    'Content-Disposition: form-data; name="file"; filename="big.bin"\r\n'
    "Content-Type: application/octet-stream\r\n"
    "\r\n"
).encode()


def _big_body(chunks: int) -> list[bytes]:
    """合法 multipart + 大量合法文件内容（故意不写结尾 boundary，表示还在发）。"""
    return [PREAMBLE] + [CHUNK] * chunks


def _call_asgi(app, *, headers: list[tuple[bytes, bytes]], chunks: list[bytes]) -> list[dict]:
    """直接调 ASGI 应用，返回它发出的所有消息。"""
    if not any(key.lower() == b"authorization" for key, _ in headers):
        headers = [*headers, (b"authorization", f"Bearer {get_settings().api_token}".encode())]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/daily/conversations/conv_x/assets",
        "raw_path": b"/api/daily/conversations/conv_x/assets",
        "query_string": b"",
        "root_path": "",
        "headers": headers,
        "client": ("127.0.0.1", 54321),
        "server": ("127.0.0.1", 8081),
    }
    pending = list(chunks)

    async def receive() -> dict:
        if pending:
            body = pending.pop(0)
            return {"type": "http.request", "body": body, "more_body": bool(pending)}
        return {"type": "http.disconnect"}

    sent: list[dict] = []

    async def send(message: dict) -> None:
        sent.append(message)

    asyncio.run(app(scope, receive, send))
    return sent


def _status(sent: list[dict]) -> int:
    for message in sent:
        if message["type"] == "http.response.start":
            return int(message["status"])
    raise AssertionError(f"没有收到响应：{sent}")


def _body(sent: list[dict]) -> dict:
    raw = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return json.loads(raw) if raw else {}


def test_chunked_upload_without_content_length_is_rejected(settings):
    """不带 Content-Length 的分块请求：超限必须在**读取途中**被掐断。"""
    chunks = _big_body(30)  # 30 MiB，远超默认 25 MiB + 1 MiB 余量

    sent = _call_asgi(
        create_app(),
        headers=[(b"content-type", MULTIPART)],  # 刻意不给 content-length
        chunks=chunks,
    )

    assert _status(sent) == 413, sent
    error = _body(sent)["error"]
    assert error["code"] == "payload_too_large"
    # 报出来的字节数应该是"收够了就停"，而不是客户端打算发的总量
    assert error["detail"]["declared_or_received"] < sum(len(c) for c in chunks)


def test_lying_content_length_is_still_caught(settings):
    """声明一个小 Content-Length 但实际发更多：按收到的字节数算。"""
    chunks = _big_body(30)

    sent = _call_asgi(
        create_app(),
        headers=[
            (b"content-type", MULTIPART),
            (b"content-length", b"16"),  # 谎报
        ],
        chunks=chunks,
    )

    assert _status(sent) == 413, sent
    assert _body(sent)["error"]["code"] == "payload_too_large"


def test_oversized_declared_length_is_rejected_without_reading_body(settings):
    """声明超限：一个字节都不该读（体没被消费，直接 413）。"""
    limit = settings.max_upload_bytes + 1024 * 1024
    headers = [
        (b"content-type", MULTIPART),
        (b"content-length", str(limit + 1024).encode()),
    ]

    sent = _call_asgi(create_app(), headers=headers, chunks=_big_body(1))

    assert _status(sent) == 413, sent
    assert _body(sent)["error"]["detail"]["declared_or_received"] == limit + 1024


def test_small_request_still_passes_the_guard(client, project):
    """守卫不能误伤正常请求：小请求照旧走到业务层。"""
    response = client.post("/api/projects", json={"name": "guard-ok", "goal": "不该被拦"})
    assert response.status_code == 201, response.text

    # 正常小文件上传也必须通过（上限只在超限时生效，改走当前活跃的日常附件上传接口）
    persona = client.post("/api/daily/personas", json={"label": "守卫测试"}).json()
    conv = client.post("/api/daily/conversations", json={"persona_id": persona["id"], "title": "上传测试"}).json()
    upload = client.post(
        f"/api/daily/conversations/{conv['id']}/assets",
        data={"persona_id": persona["id"], "kind": "file"},
        files={"file": ("ok.txt", b"hello", "text/plain")},
    )
    assert upload.status_code == 201, upload.text
