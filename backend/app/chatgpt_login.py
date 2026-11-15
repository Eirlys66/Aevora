"""Short-lived, owner-initiated Windows sign-in handoff. No chat model activation.

The native program receives OAuth locally. Only its encrypted credential envelope
crosses this API. The general API token never goes into the launcher or program.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import struct
import time
from pathlib import Path
from urllib.parse import urlsplit, urlencode

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import chatgpt_auth as auth
from .errors import Forbidden, InvalidRequest, NotFound, ServiceUnavailable

TTL = 600
MAGIC = b"AEVORA_LOGIN_V1!"
KEY_CONTEXT = b"Aevora ChatGPT login v1"
BINARY = Path(__file__).resolve().parents[2] / "tools/chatgpt-login/dist/aevora-login-windows-amd64.exe"
ACTIVE = {"waiting", "authorizing", "receiving"}
MESSAGES = {"waiting": "等待打开登录程序", "authorizing": "请在官网完成授权", "receiving": "正在接回账号",
            "connected": "ChatGPT 已连接", "cancelled": "已取消本次登录", "expired": "本次登录已过期，请重新登录"}


def encoded(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def decoded(data: str) -> bytes:
    return base64.b64decode(data + "=" * (-len(data) % 4), altchars=b"-_", validate=True)


def origin(value: str) -> str:
    try:
        u = urlsplit(value)
        if u.username or u.password or u.query or u.fragment or u.path not in ("", "/") or not u.hostname or not u.port and u.netloc.endswith(":"):
            raise ValueError()
        host = u.hostname
        local = host == "localhost"
        try:
            address = ipaddress.ip_address(host)
            local = address.is_loopback or address in ipaddress.ip_network("100.64.0.0/10")
        except ValueError:
            pass
        if u.scheme != "https" and not (u.scheme == "http" and local):
            raise ValueError()
        _ = u.port
        if len(value) > 512 or any(c.isspace() for c in value):
            raise ValueError()
        return f"{u.scheme}://{u.netloc}"
    except ValueError:
        raise InvalidRequest("请通过 HTTPS、Tailscale 或本机地址打开 Aevora 后登录。") from None


def _load(root: Path) -> dict:
    try:
        return json.loads((root / "login-attempts.json").read_text())
    except FileNotFoundError:
        return {}


def _save(root: Path, attempts: dict):
    auth.write_private(root / "login-attempts.json", attempts)


def _get(attempts: dict, attempt_id: str) -> dict:
    if not re.fullmatch(r"[a-f0-9]{32}", attempt_id) or attempt_id not in attempts:
        raise NotFound("未找到这次登录，请重新开始。")
    item = attempts[attempt_id]
    if item["state"] in ACTIVE and item["expires_at"] <= time.time():
        item.update(state="expired")
        _close(item)
    return item


def _close(item: dict):
    if item.get("capability"):
        item["capability_hash"] = hashlib.sha256(item["capability"].encode()).hexdigest()
    item.pop("private_key", None)
    item.pop("capability", None)


def _view(item: dict) -> dict:
    result = {"id": item["id"], "state": item["state"], "expires_at": item["expires_at"],
              "message": item.get("message") or MESSAGES.get(item["state"], "登录未完成，请重试。")}
    if item["state"] == "connected":
        result["account_id"] = item["account_id"]
    return result


def begin(root: Path, app_origin: str, account_id: str | None = None) -> dict:
    app_origin = origin(app_origin)
    if not BINARY.is_file():
        raise ServiceUnavailable("Windows 登录程序尚未准备好，请联系维护者完成构建。")
    auth.host_id(root)
    with auth.locked(root):
        existing = auth.read_store(root).get(account_id) if account_id else None
        if account_id and existing is None:
            raise NotFound("未找到要重新登录的账号。")
        attempts = _load(root)
        for key in list(attempts):
            item = _get(attempts, key)
            if item["state"] in ACTIVE:
                item.update(state="cancelled")
                _close(item)
        # Bounded history, never indefinite one-time credential storage.
        attempts = dict(sorted(attempts.items(), key=lambda pair: pair[1]["expires_at"])[-7:])
        key = ec.generate_private_key(ec.SECP256R1())
        attempt_id = secrets.token_hex(16)
        item = {"id": attempt_id, "state": "waiting", "expires_at": time.time() + TTL,
                "origin": app_origin, "capability": secrets.token_urlsafe(32),
                "private_key": key.private_numbers().private_value.to_bytes(32, "big").hex(),
                "public_key": encoded(key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)),
                "client_id": existing.get("client_id") if existing else None,
                "subject": existing.get("subject") if existing else None,
                "new_account": bool(auth.read_store(root)) and existing is None}
        attempts[attempt_id] = item
        _save(root, attempts)
        ticket = _ticket(item)
        return {**_view(item), "launch_uri": "aevora-chatgpt://connect?" + urlencode({"ticket": encoded(json.dumps(ticket).encode())})}


def _ticket(item: dict) -> dict:
    return {k: item.get(k) for k in ("id", "origin", "capability", "public_key", "expires_at", "client_id", "subject", "new_account")}


def windows_download(root: Path, attempt_id: str) -> bytes:
    with auth.locked(root):
        attempts = _load(root)
        item = _get(attempts, attempt_id)
        _save(root, attempts)
        if item["state"] not in ACTIVE:
            raise InvalidRequest("本次登录已结束，请重新点击登录。")
        ticket = json.dumps(_ticket(item)).encode()
    try:
        binary = BINARY.read_bytes()
    except FileNotFoundError:
        raise ServiceUnavailable("Windows 登录程序暂不可用。") from None
    return binary + ticket + struct.pack(">I", len(ticket)) + MAGIC


def status(root: Path, attempt_id: str, *, cancel: bool = False) -> dict:
    with auth.locked(root):
        attempts = _load(root)
        item = _get(attempts, attempt_id)
        if cancel and item["state"] in ACTIVE:
            item.update(state="cancelled")
            _close(item)
        _save(root, attempts)
        return _view(item)


def _authorized(item: dict, capability: str):
    # Hash remains after completion, for idempotent response to a lost receipt.
    expected = item.get("capability_hash") or hashlib.sha256(item.get("capability", "").encode()).hexdigest()
    if not capability or not hmac.compare_digest(hashlib.sha256(capability.encode()).hexdigest(), expected):
        raise Forbidden("本次连接凭证无效，请重新登录。")


def native_status(root: Path, attempt_id: str, capability: str) -> dict:
    with auth.locked(root):
        attempts = _load(root)
        item = _get(attempts, attempt_id)
        _authorized(item, capability)
        if item["state"] == "waiting":
            item["state"] = "authorizing"
        _save(root, attempts)
        # Native caller gets no accounts, API token, model config or other attempts.
        return {"state": item["state"], "message": item.get("message") or MESSAGES.get(item["state"], "登录未完成。")}


def complete(root: Path, attempt_id: str, capability: str, envelope: dict) -> dict:
    with auth.locked(root):
        attempts = _load(root)
        item = _get(attempts, attempt_id)
        _authorized(item, capability)
        if item["state"] == "connected":
            return {"connected": True}  # Lost-response retry never reuses a refresh token.
        if item["state"] not in {"waiting", "authorizing"}:
            raise InvalidRequest("本次登录已结束或正在接收，请回到 Aevora 查看结果。")
        if isinstance(envelope, dict) and set(envelope) == {"error"}:
            messages = {"access_denied": "你取消了官网授权，可以重新登录。", "browser_unavailable": "无法打开浏览器，请设置默认浏览器后重试。",
                        "expired": "等待官网授权超时，请重新登录。",
                        "account_not_eligible": "此账号或工作区暂不具备订阅接入资格。",
                        "usage_limit": "ChatGPT 订阅额度或请求频率受限，请在 ChatGPT 用量设置中查看。",
                        "authorization_expired": "授权已过期或被使用，请重新登录。",
                        "app_registration_failed": "应用注册未被接受，请联系维护者检查。",
                        "authorization_rejected": "OpenAI 未接受这次授权，请检查账号、工作区权限或服务地区。",
                        "provider_unavailable": "OpenAI 授权服务暂不可用，请稍后重试。",
                        "network_error": "连接官网或服务器未完成，请检查网络、代理后重试。",
                        "plan_not_authorized": "尚未允许 Aevora 使用订阅，请重新登录并授权。",
                        "invalid_response": "授权或交接未完成，请重新登录；原有账号保持不变。"}
            if envelope.get("error") not in messages:
                raise InvalidRequest("无效的登录状态。")
            item.update(state="failed", message=messages[envelope["error"]])
            _close(item)
            _save(root, attempts)
            return {"connected": False}
        try:
            if not isinstance(envelope, dict) or set(envelope) != {"public_key", "nonce", "ciphertext"}:
                raise ValueError()
            private = ec.derive_private_key(int(item["private_key"], 16), ec.SECP256R1())
            peer = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), decoded(envelope["public_key"]))
            key = hashlib.sha256(private.exchange(ec.ECDH(), peer) + KEY_CONTEXT + attempt_id.encode()).digest()
            raw = AESGCM(key).decrypt(decoded(envelope["nonce"]), decoded(envelope["ciphertext"]), attempt_id.encode())
            record = json.loads(raw)
            if not isinstance(record, dict):
                raise ValueError()
            if item.get("client_id") and (record.get("client_id") != item["client_id"] or record.get("subject") != item["subject"]):
                raise ValueError()
        except Exception:
            # Never reflect encrypted/plain credential contents or parser diagnostics.
            raise InvalidRequest("授权结果无法验证，请重新登录。") from None
        item["state"] = "receiving"
        expected_client, expected_subject = item.get("client_id"), item.get("subject")
        _save(root, attempts)
    try:
        # Validate/refresh in memory before touching the actual account file. Existing
        # API configs and active accounts survive failed, cancelled or wrong-user login.
        client_id = record.get("client_id")
        if not isinstance(client_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", client_id) or client_id == "dynamic_agent_client":
            raise auth.ChatGPTError("应用注册信息无效。")
        claims = auth.verify_identity(str(record.get("id_token", "")), client_id)
        if claims["sub"] != record.get("subject") or (expected_client and (client_id != expected_client or claims["sub"] != expected_subject)):
            raise auth.ChatGPTError("登录账号与所选账号不一致。")
        if auth.PLAN_SCOPE not in record.get("scopes", []):
            raise auth.ChatGPTError("尚未允许 Aevora 使用订阅，请重新登录并授权。")
        refresh_token = record.get("refresh_token")
        if not isinstance(refresh_token, str) or not refresh_token:
            raise auth.ChatGPTError("授权结果缺少可续期凭据。")
        response = auth.http_json("POST", auth.TOKEN, data={"grant_type": "refresh_token", "client_id": client_id,
                                 "refresh_token": refresh_token, "resource": auth.RESOURCE})
        merged = {**response, "id_token": response.get("id_token") or record["id_token"],
                  "refresh_token": response.get("refresh_token") or refresh_token,
                  "scope": response.get("scope", " ".join(record["scopes"]))}
        fresh_claims = auth.verify_identity(merged["id_token"], client_id)
        if fresh_claims["sub"] != claims["sub"]:
            raise auth.ChatGPTError("续期返回了不同账号。")
        updated = auth.token_record(merged, client_id, fresh_claims)
        if auth.PLAN_SCOPE not in updated["scopes"]:
            raise auth.ChatGPTError("未获得订阅使用权限。")
        # Nested account lock is avoided: reserve completion, then commit under one
        # root lock directly using already-validated credential fields.
        with auth.locked(root):
            attempts = _load(root)
            item = _get(attempts, attempt_id)
            if item["state"] != "receiving":
                raise InvalidRequest("登录已取消或过期，账号未被替换。")
            account_id = hashlib.sha256((client_id + "\0" + fresh_claims["sub"]).encode()).hexdigest()[:32]
            records = auth.read_store(root)
            records[account_id] = updated
            auth.write_private(root / "accounts.json", records)
            item.update(state="connected", account_id=account_id, capability_hash=hashlib.sha256(capability.encode()).hexdigest())
            _close(item)
            _save(root, attempts)
        return {"connected": True}
    except auth.ChatGPTError as error:
        with auth.locked(root):
            attempts = _load(root)
            item = _get(attempts, attempt_id)
            if item["state"] == "receiving":
                item.update(state="failed", message=str(error))
                _close(item)
                _save(root, attempts)
        raise
