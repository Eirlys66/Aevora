"""Authenticated management of ChatGPT connections; never returns credentials."""
from __future__ import annotations

import io
import asyncio
import json
import zipfile
from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from .. import chatgpt_auth, chatgpt_connections, chatgpt_login
from ..config import Settings
from ..errors import UpstreamFailure, InvalidRequest
from .deps import settings_dep

router = APIRouter(prefix="/daily/chatgpt", tags=["daily"])


def failure(error: chatgpt_auth.ChatGPTError):
    return UpstreamFailure(str(error), detail={"connection_code": error.code, "provider_status": error.status, "request_id": error.request_id})


@router.get("/accounts")
def accounts(settings: Settings = Depends(settings_dep)):
    try:
        return {"accounts": chatgpt_auth.list_accounts(chatgpt_connections.root(settings))}
    except chatgpt_auth.ChatGPTError as error:
        raise failure(error) from None


@router.get("/accounts/{account_id}/models")
def models(account_id: str, settings: Settings = Depends(settings_dep)):
    try:
        return {"models": chatgpt_auth.list_models(chatgpt_connections.root(settings), account_id)}
    except chatgpt_auth.ChatGPTError as error:
        raise failure(error) from None


@router.delete("/accounts/{account_id}")
def disconnect(account_id: str, settings: Settings = Depends(settings_dep)):
    try:
        return chatgpt_auth.disconnect(chatgpt_connections.root(settings), account_id)
    except chatgpt_auth.ChatGPTError as error:
        raise failure(error) from None


class CheckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=100)
    model: str = Field(min_length=1, max_length=200)


@router.post("/check")
async def check(payload: CheckRequest, settings: Settings = Depends(settings_dep)):
    from ..services.chatgpt_model import request
    try:
        result = await request({"model": payload.model, "account_id": payload.account_id,
                                "_chatgpt_root": str(chatgpt_connections.root(settings))},
                               [{"role": "user", "content": "Say exactly: Aevora connection OK"}])
        return {"completed": True, "message": "订阅请求已完成，连接可用。", "model": payload.model}
    except chatgpt_auth.ChatGPTError as error:
        raise failure(error) from None


@router.get("/connector")
def connector():
    repo = Path(__file__).resolve().parents[3]
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in ("connect_chatgpt.py", "requirements.txt", "README.md"):
            archive.write(repo / "tools" / "chatgpt-connector" / name, name)
        archive.write(repo / "backend" / "app" / "chatgpt_auth.py", "chatgpt_auth.py")
    return Response(output.getvalue(), media_type="application/zip", headers={"Content-Disposition": 'attachment; filename="aevora-chatgpt-connector.zip"', "Cache-Control": "no-store"})


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    origin: str = Field(max_length=512)
    account_id: str | None = Field(default=None, max_length=100)


@router.post("/login")
def start_login(payload: LoginRequest, settings: Settings = Depends(settings_dep)):
    return chatgpt_login.begin(chatgpt_connections.root(settings), payload.origin, payload.account_id)


@router.get("/login/{attempt_id}")
def login_status(attempt_id: str, settings: Settings = Depends(settings_dep)):
    return chatgpt_login.status(chatgpt_connections.root(settings), attempt_id)


@router.delete("/login/{attempt_id}")
def cancel_login(attempt_id: str, settings: Settings = Depends(settings_dep)):
    return chatgpt_login.status(chatgpt_connections.root(settings), attempt_id, cancel=True)


@router.get("/login/{attempt_id}/windows")
def download_windows(attempt_id: str, settings: Settings = Depends(settings_dep)):
    return Response(chatgpt_login.windows_download(chatgpt_connections.root(settings), attempt_id), media_type="application/octet-stream",
                    headers={"Content-Disposition": 'attachment; filename="Aevora-ChatGPT-Login.exe"', "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


def native_capability(request: Request) -> str:
    supplied = request.headers.get("authorization", "")
    return supplied[len("Aevora-Login "):] if supplied.startswith("Aevora-Login ") and len(supplied) < 200 else ""


@router.get("/native/{attempt_id}/status")
def native_login_status(attempt_id: str, request: Request, settings: Settings = Depends(settings_dep)):
    return chatgpt_login.native_status(chatgpt_connections.root(settings), attempt_id, native_capability(request))


@router.post("/native/{attempt_id}/complete")
async def complete_native_login(attempt_id: str, request: Request, settings: Settings = Depends(settings_dep)):
    root = chatgpt_connections.root(settings)
    capability = native_capability(request)
    await asyncio.to_thread(chatgpt_login.native_status, root, attempt_id, capability)
    raw = bytearray()
    async for part in request.stream():
        raw.extend(part)
        if len(raw) > chatgpt_auth.MAX_BYTES * 2:
            raise InvalidRequest("授权结果超出上限。")
    try:
        envelope = json.loads(raw)
    except ValueError:
        raise InvalidRequest("授权结果格式无效。") from None
    try:
        return await asyncio.to_thread(chatgpt_login.complete, root, attempt_id, capability, envelope)
    except chatgpt_auth.ChatGPTError as error:
        raise failure(error) from None
