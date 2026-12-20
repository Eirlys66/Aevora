"""FastAPI 应用入口。

只做三件事：装配路由、把业务异常翻译成 HTTP 语义、托管已构建的前端。
业务规则不写在这里。
"""

from __future__ import annotations

import logging
import asyncio
import hmac
import re
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.types import ASGIApp, Receive, Scope, Send

from . import __version__
from .api import api_router
from .config import get_settings
from .db import init_db
from .errors import AevoraError
from .services.daily import recover_pending
from .services.daily_core_memories import recover_pending as recover_core_memory_pending

log = logging.getLogger("aevora.api")

# 开发期 Vite 默认端口。生产同源由本服务托管 dist，不需要 CORS。
DEV_ORIGINS = [
    "http://127.0.0.1:5173",
    "http://localhost:5173",
]

# multipart 的分隔符、字段头等额外开销。Content-Length 包含这部分，
# 所以判断"请求体是否过大"时要给出余量，否则刚好 25 MiB 的文件会被误拒。
MULTIPART_OVERHEAD = 1024 * 1024


class _PayloadTooLarge(Exception):
    """内部信号：实际收到的字节数超限。不对外暴露，由中间件转成 413。"""

    def __init__(self, received: int) -> None:
        super().__init__(received)
        self.received = received


class UploadSizeGuard:
    """限制写请求的**实际**字节数，不依赖 Content-Length。

    只看 Content-Length 是不够的：请求不带这个头（`Transfer-Encoding: chunked`）
    时检查会被整段跳过，Starlette 照样把 multipart 缓冲到 /tmp，
    等服务层在写盘循环里发现超限时，磁盘已经被灌满了。
    也就是说"没有 Content-Length"本身就是一条绕过路径。

    现在两层：

    1. 声明了 Content-Length 且超限 → 一个字节都不读，立即 413；
    2. 没声明（或声明得比实际小）→ 包装 ``receive``，边收边累加，
       一旦越线立刻抛错中断读取，回 413，缓冲区不会超过上限。

    作用范围是所有 ``/api`` 下的写方法，而不只是上传：分块 JSON 同样会被
    Starlette 缓冲进内存，那条路也要一起封。
    """

    WRITE_METHODS = frozenset({"POST", "PUT", "PATCH"})

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.limit = max_bytes + MULTIPART_OVERHEAD

    async def _reject(self, scope: Scope, receive: Receive, send: Send, received: int) -> None:
        response = JSONResponse(
            status_code=413,
            content={
                "error": {
                    "code": "payload_too_large",
                    "message": (
                        f"请求体超过上限：{received} 字节 > {self.limit} 字节"
                        "（含 multipart 开销；该上限按实际接收字节计算，与 Content-Length 无关）"
                    ),
                    "detail": {"max_bytes": self.limit, "declared_or_received": received},
                }
            },
        )
        await response(scope, receive, send)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not (
            scope["type"] == "http"
            and scope["method"] in self.WRITE_METHODS
            and scope.get("path", "").startswith("/api/")
        ):
            await self.app(scope, receive, send)
            return

        headers = {k.lower(): v for k, v in scope.get("headers", [])}
        declared = headers.get(b"content-length", b"")
        if declared.isdigit() and int(declared) > self.limit:
            await self._reject(scope, receive, send, int(declared))
            return

        received = 0
        exceeded_at: int | None = None
        response_started = False

        async def counting_receive() -> dict:
            nonlocal received, exceeded_at
            if exceeded_at is not None:
                # 已经判定超限：后续再要数据一律当断连，不再接受一个字节。
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.limit:
                    exceeded_at = received
                    raise _PayloadTooLarge(received)
            return message

        async def suppressing_send(message: dict) -> None:
            """超限后丢弃应用自己的响应，由本中间件独占这一次响应。

            FastAPI 会把表单解析中的任何异常包成
            ``400 There was an error parsing the body``——上面那个异常也不例外。
            所以不能指望它原样冒泡：一旦判定超限，应用后续输出全部吞掉，
            最后统一回 413。否则真实原因会被伪装成 400，调用方无从判断。
            """
            nonlocal response_started
            if exceeded_at is not None:
                return
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, counting_receive, suppressing_send)
        except _PayloadTooLarge:
            # 非 FastAPI 路径（或未走表单解析的端点）会让异常直接冒泡到这里。
            pass

        if exceeded_at is not None:
            if response_started:
                # 响应头已经发出去了，状态码改不了。只能断掉，让客户端看到截断——
                # 比收下全部再假装成功诚实。
                raise _PayloadTooLarge(exceeded_at)
            await self._reject(scope, receive, send, exceeded_at)


def create_app() -> FastAPI:
    settings = get_settings()
    settings.ensure_dirs()
    from .model_profiles import validate_saved_profiles
    validate_saved_profiles(settings)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        init_db(settings.db_path)
        from .services import daily_chat_stream, daily_autonomy_config, studio_creations
        daily_chat_stream.startup(settings)  # acquire single-process ownership BEFORE ANY recovery
        try:
            studio_creations.recover_on_restart(settings)
            daily_autonomy_config.inherit_existing(settings)
            daily_chat_stream.recover_streams(settings)
            recovered = recover_pending(settings)
            if recovered:
                log.warning("日常区恢复了 %s 个中断请求", recovered)
            recovered_core = recover_core_memory_pending(settings)
            if recovered_core:
                log.warning("日常区恢复了 %s 个 T4 核心记忆版本", len(recovered_core))
            from .services import daily_executor as _executor
            if _executor.enabled(settings):
                _executor.ensure_builtin_registration(settings)
            from .services.notifications import reconcile as reconcile_notifications
            try:
                await asyncio.to_thread(reconcile_notifications, settings)
            except Exception:
                log.warning("星核通知补查未完成，后台稍后继续；原有功能保持可用", exc_info=True)
            log.info("Aevora API 就绪：db=%s", settings.db_path)
            yield
        finally:
            await asyncio.to_thread(daily_chat_stream.shutdown, settings)

    app = FastAPI(
        title="Aevora API",
        description="Aevora 日常区聊天与工作区任务服务",
        version=__version__,
        lifespan=lifespan,
        docs_url="/api/docs",
        redoc_url=None,
        openapi_url="/api/openapi.json",
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=DEV_ORIGINS,
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(UploadSizeGuard, max_bytes=settings.max_upload_bytes)

    @app.exception_handler(AevoraError)
    async def _aevora_error_handler(_request: Request, exc: AevoraError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=exc.to_payload())

    @app.middleware("http")
    async def protect_api(request: Request, call_next):
        if not (request.url.path == "/api" or request.url.path.startswith("/api/")):
            return await call_next(request)
        if not settings.api_token:
            return JSONResponse(status_code=503, content={"error": {
                "code": "access_token_not_configured", "message": "服务器必须先配置访问令牌", "detail": {}
            }})
        # Public login discovery contains no application data. CORS preflight
        # remains public so a browser can send its authenticated request.
        if request.url.path == "/api/access" and request.method == "GET":
            return await call_next(request)
        # Only these two bounded native handoff endpoints use a per-attempt
        # capability. They do not grant general API access or expose credentials.
        native = re.fullmatch(r"/api/daily/chatgpt/native/[a-f0-9]{32}/(status|complete)", request.url.path)
        if native and ((native[1] == "status" and request.method == "GET") or (native[1] == "complete" and request.method == "POST")):
            return await call_next(request)
        if request.method == "OPTIONS":
            return await call_next(request)
        supplied = request.headers.get("authorization", "")
        if not hmac.compare_digest(supplied.encode(), f"Bearer {settings.api_token}".encode()):
            return JSONResponse(status_code=401, content={"error": {
                "code": "authentication_required", "message": "需要访问令牌", "detail": {}
            }})
        return await call_next(request)

    app.include_router(api_router)

    @app.get("/studio-sandbox/{ticket}/{rel_path:path}", include_in_schema=False)
    def serve_studio_sandbox(ticket: str, rel_path: str, request: Request):
        from .services import studio_publish
        file_path, media_type = studio_publish.resolve_view_ticket(settings, ticket, rel_path)
        base_origin = str(request.base_url).rstrip("/")
        ticket_prefix = f"{base_origin}/studio-sandbox/{ticket}/"
        csp = studio_publish.build_sandbox_csp(ticket_prefix)
        return FileResponse(
            file_path,
            media_type=media_type,
            headers={
                "Content-Security-Policy": csp,
                "Cross-Origin-Opener-Policy": "same-origin",
                "Cross-Origin-Resource-Policy": "cross-origin",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "Cache-Control": "no-store",
            },
        )

    dist: Path = settings.frontend_dist
    assets = dist / "assets"
    if assets.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets)), name="assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    async def spa_fallback(full_path: str):
        if full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="接口不存在")

        if dist.is_dir():
            candidate = dist / full_path
            try:
                resolved = candidate.resolve()
                if dist.resolve() in resolved.parents and resolved.is_file():
                    return FileResponse(resolved)
            except OSError:
                pass
            index = dist / "index.html"
            if index.is_file():
                return FileResponse(index)

        return JSONResponse(
            status_code=503,
            content={
                "error": {
                    "code": "frontend_not_built",
                    "message": "前端尚未构建。执行 `cd /opt/Aevora/frontend && npm install && npm run build`，"
                    "或开发时用 `npm run dev` 走 Vite 代理。",
                    "detail": {"expected_dist": str(dist)},
                }
            },
        )

    return app


app = create_app()
