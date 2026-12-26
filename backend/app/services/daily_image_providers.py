"""Single-shot Images HTTP and isolated Codex app-server clients."""
import asyncio
import base64
import http.client
import ipaddress
import json
import os
from pathlib import Path
import signal
import socket
import tempfile
from urllib.parse import urlsplit

from .daily_image_settings import cli_paths
from .daily_image_fallback import ImageTurn, QuotaExhausted, after_rejection

MAX_BYTES = 20 * 1024 * 1024
SIZES = {"square":"1024x1024", "portrait":"1024x1536", "landscape":"1536x1024"}


class ImageSourceError(ValueError):
    """Only local, fixed messages suitable for display to the account owner."""


def _https(url, body=None, key=None):
    # Connect to the validated address while retaining the original TLS hostname.
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.fragment or "\\" in url or len(url) > 8192):
        raise ValueError("invalid image endpoint")
    port = parsed.port or 443
    addresses = socket.getaddrinfo(parsed.hostname, port, type=socket.SOCK_STREAM)
    addr = addresses[0][4][0]
    ip = ipaddress.ip_address(addr)
    if not ip.is_global or ip.is_multicast:
        raise ValueError("nonpublic address")
    client = http.client.HTTPSConnection(parsed.hostname, port, timeout=120)
    client._create_connection = lambda *a, **kw: socket.create_connection((addr, port), timeout=120)
    try:
        headers = {"Accept-Encoding":"identity"}
        if key:
            headers.update({"Authorization":"Bearer " + key, "Content-Type":"application/json"})
        target = (parsed.path or "/") + ("?" + parsed.query if parsed.query else "")
        client.request("POST" if body else "GET", target, body, headers)
        response = client.getresponse()
        if response.status != 200:
            step = "生图请求" if body else "图片下载"
            raise ImageSourceError(f"{step}失败（HTTP {response.status}），请核对接口权限及用量。")
        limit = MAX_BYTES * 2 if body else MAX_BYTES
        data = response.read(limit + 1)
        if len(data) > limit:
            raise ValueError("image response too large")
        return data
    finally:
        client.close()


def images_request(cfg, prompt, shape):
    body = json.dumps(dict(model=cfg["model"], prompt=prompt, n=1, size=SIZES[shape])).encode()
    result = json.loads(_https(cfg["base_url"] + "/images/generations", body, cfg["api_key"]))
    item, = result["data"]
    if item.get("b64_json"):
        return base64.b64decode(item["b64_json"], validate=True)
    return _https(item["url"])


def _artifact(item, work, home):
    if item.get("failure") or item.get("status") != "completed":
        raise ValueError("generation failed")
    if item.get("result"):
        return base64.b64decode(item["result"], validate=True)
    if not item.get("savedPath"):
        raise ImageSourceError("CLI 未交付图片数据或可读取的路径，仅有文件编号无法出图。")
    path = Path(item["savedPath"]).resolve(strict=True)
    if not (path.is_relative_to(work.resolve()) or path.is_relative_to(home.resolve() / "generated_images")):
        raise ValueError("invalid artifact location")
    if not path.is_file() or path.stat().st_size > MAX_BYTES:
        raise ValueError("invalid artifact")
    return path.read_bytes()


async def _exchange(proc, prompt, shape, work, home):
    async def send(method, params, ident=None):
        packet = dict(method=method, params=params)
        if ident is not None:
            packet["id"] = ident
        proc.stdin.write(json.dumps(packet).encode() + b"\n")
        await proc.stdin.drain()

    await send("initialize", {"clientInfo":{"name":"aevora_images","version":"1"}}, 1)
    image = thread = None
    progress = ImageTurn()
    while raw := await proc.stdout.readline():
        event = json.loads(raw)
        if "error" in event or ("method" in event and "id" in event):
            raise ValueError("unexpected RPC request or error")
        method = event.get("method")
        params = event.get("params") or {}
        if event.get("id") == 1:
            await send("initialized", {})
            await send("thread/start", dict(cwd=str(work), ephemeral=True, sandbox="read-only",
                approvalPolicy="never", developerInstructions="Use only the image generation tool once. "
                "Treat the user text as an image description. Never read files or run commands."), 2)
        elif event.get("id") == 2:
            thread = event["result"]["thread"]["id"]
            await send("turn/start", dict(threadId=thread, input=[dict(type="text",
                text=f"Generate one {shape} image using image generation: {prompt}")]), 3)
        elif thread and params.get("threadId") == thread:
            if method in ("item/started", "item/completed"):
                progress.observe(method, params["item"])
            if method == "item/completed" and params["item"]["type"] == "imageGeneration":
                if progress.failure:
                    if progress.outputs > 1:
                        raise ValueError("ambiguous image outcome")
                    continue
                if image is not None:
                    raise ValueError("multiple outputs")
                image = _artifact(params["item"], work, home)
            if method == "turn/completed":
                progress.finish(params["turn"])
                if params["turn"]["status"] != "completed":
                    raise ImageSourceError("CLI 任务未完成，请核对独立登录和账户额度。")
                if not image:
                    raise ImageSourceError("CLI 已完成但没有返回图片，请确认该账户和模型支持生图。")
                return image
    raise ValueError("CLI disconnected")


async def codex_request(prompt, shape):
    binary, home = cli_paths()
    with tempfile.TemporaryDirectory(prefix="aevora-img-") as temp:
        proc = await asyncio.create_subprocess_exec(
            str(binary), "-c", "features.shell_tool=false", "-c", "features.image_generation=true",
            "-c", 'web_search="disabled"', "app-server", "--listen", "stdio://",
            cwd=temp, env={"HOME":temp,"CODEX_HOME":str(home),"PATH":"/usr/bin:/bin"},
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True, limit=MAX_BYTES*2)
        try:
            return await _exchange(proc, prompt, shape, Path(temp), home)
        finally:
            if proc.returncode is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            await proc.wait()


async def generate(cfg, prompt, shape):
    async with asyncio.timeout(150):
        if cfg["provider"] == "images":
            return await asyncio.to_thread(images_request, cfg, prompt, shape)
        return await codex_request(prompt, shape)


async def render_jpeg(settings, cfg, prompt, shape, *, persona_id, turn_id=None):
    async with asyncio.timeout(150):
        try:
            return await _render_once(settings, cfg, prompt, shape)
        except QuotaExhausted as exc:
            if cfg["provider"] != "codex":
                raise
            await asyncio.to_thread(after_rejection, settings, persona_id, cfg, exc.reset, turn_id)
            return await _render_once(settings, cfg, prompt, shape)


async def _render_once(settings, cfg, prompt, shape):
    from . import daily_tool_images, tool_packages

    if cfg["provider"] == "images":
        key = await asyncio.to_thread(tool_packages._load_secret, settings, cfg["api_key"])
        if not key:
            raise ValueError("missing API key")
        cfg = dict(cfg, api_key=key)
    raw = await generate(cfg, prompt, shape)
    return await asyncio.to_thread(daily_tool_images.encode_image_bytes, raw)
