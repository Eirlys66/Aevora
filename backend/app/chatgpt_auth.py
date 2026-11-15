"""Official Sign in with ChatGPT public-client flow and protected session storage.

Also shipped to the one-time local connector. No Aevora database or browser
session is involved. Endpoints are fixed; credentials never follow redirects.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlencode

import httpx
import jwt

ISSUER = "https://auth.openai.com"
AUTHORIZE = ISSUER + "/api/accounts/authorize"
TOKEN = ISSUER + "/api/accounts/oauth/token"
JWKS = ISSUER + "/.well-known/jwks.json"
REVOKE = ISSUER + "/api/accounts/oauth/revoke"
RESOURCE = "https://api.openai.com/v1"
PLAN_SCOPE = "chatgpt.tokens.use.direct"
SCOPES = "openid profile email offline_access resource.invoke " + PLAN_SCOPE
MAX_BYTES = 2 * 1024 * 1024
TERMINAL_REFRESH = {"invalid_grant", "invalid_refresh_token", "token_expired", "refresh_token_expired", "refresh_token_invalidated", "refresh_token_reused"}


class ChatGPTError(RuntimeError):
    """Only curated messages and bounded machine identifiers may reach the UI."""
    def __init__(self, message: str, code: str = "chatgpt_connection_failed", status: int | None = None, request_id: str | None = None):
        super().__init__(message)
        self.code, self.status, self.request_id = code, status, request_id


def upstream_error(status: int, data=None, request_id=None) -> ChatGPTError:
    error = data.get("error") if isinstance(data, dict) else None
    code = error.get("code") if isinstance(error, dict) else error
    code = code if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", code) else "chatgpt_request_failed"
    messages = {
        "subscription_sharing_user_not_eligible": "此账号或工作区暂不具备订阅接入资格。",
        "subscription_sharing_usage_limit_exceeded": "ChatGPT 订阅或本应用额度已达上限，请在 ChatGPT 用量设置中查看。",
        "subscription_sharing_usage_unavailable": "暂时无法确认订阅额度，请稍后重试。",
        "subscription_sharing_user_unavailable": "ChatGPT 账号服务暂时不可用，请稍后重试。",
        "subscription_sharing_unsupported_capability": "此订阅连接不支持当前请求中的部分能力。",
        "subscription_sharing_route_not_supported": "此订阅连接不支持当前接口。",
        "subscription_sharing_invalid_user": "ChatGPT 授权已失效，请重新连接。",
    }
    fallback = {401: "ChatGPT 授权未被接受，请检查连接或重新授权。", 403: "ChatGPT 拒绝了本次请求，请检查账号、工作区权限或服务地区。", 429: "ChatGPT 当前额度或请求频率受限，请稍后重试。", 503: "ChatGPT 订阅服务暂时不可用，请稍后重试。"}
    request_id = request_id if isinstance(request_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,120}", request_id) else None
    return ChatGPTError(messages.get(code, fallback.get(status, "ChatGPT 请求未成功，请检查连接。")), code, status, request_id)


def http_json(method: str, url: str, *, data=None, token=None) -> dict:
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        with httpx.Client(timeout=httpx.Timeout(25, connect=15), follow_redirects=False) as client:
            with client.stream(method, url, data=data, headers=headers) as response:
                raw = bytearray()
                for part in response.iter_bytes():
                    raw.extend(part)
                    if len(raw) > MAX_BYTES:
                        raise ChatGPTError("ChatGPT 返回的数据超出上限。")
                try:
                    result = json.loads(raw) if raw else {}
                except (ValueError, UnicodeError):
                    result = None
                if not 200 <= response.status_code < 300:
                    raise upstream_error(response.status_code, result, response.headers.get("x-request-id"))
                if not isinstance(result, dict):
                    raise ChatGPTError("ChatGPT 返回了无效数据。")
                return result
    except httpx.HTTPError:
        raise ChatGPTError("无法连接 ChatGPT 服务，请稍后重试。", "chatgpt_network_error") from None


def write_private(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=".chatgpt-", dir=path.parent)
    try:
        os.chmod(temporary, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(value, output, ensure_ascii=False)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


@contextmanager
def locked(root: Path):
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(root / ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if os.name == "nt":
            import msvcrt
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"0")
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def read_store(root: Path) -> dict:
    try:
        data = json.loads((root / "accounts.json").read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError()
        return data
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise ChatGPTError("ChatGPT 连接文件无法读取，请检查私有配置目录。") from None


def host_id(root: Path) -> str:
    with locked(root):
        path = root / "host.json"
        try:
            return json.loads(path.read_text())["ext_agent_host_id"]
        except FileNotFoundError:
            import uuid
            value = "urn:uuid:" + str(uuid.uuid4())
            write_private(path, {"ext_agent_host_id": value})
            return value


def begin_sign_in(root: Path, redirect_uri: str, existing: dict | None = None) -> dict:
    verifier = secrets.token_urlsafe(48)
    attempt = {"state": secrets.token_urlsafe(32), "nonce": secrets.token_urlsafe(32), "verifier": verifier,
               "redirect_uri": redirect_uri, "client_id": (existing or {}).get("client_id"), "subject": (existing or {}).get("subject")}
    parameters = {"client_id": attempt["client_id"] or "dynamic_agent_client", "ext_agent_host_id": host_id(root),
                  "response_type": "code", "redirect_uri": redirect_uri, "scope": SCOPES, "resource": RESOURCE,
                  "state": attempt["state"], "nonce": attempt["nonce"], "code_challenge_method": "S256",
                  "code_challenge": base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")}
    if not attempt["client_id"]:
        parameters["agent_name_hint"] = "Aevora"
    attempt["url"] = AUTHORIZE + "?" + urlencode(parameters)
    return attempt


def verify_identity(id_token: str, client_id: str, *, nonce: str | None = None, allow_expired: bool = False) -> dict:
    try:
        header = jwt.get_unverified_header(id_token)
        if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str):
            raise ValueError()
        keys = http_json("GET", JWKS).get("keys", [])
        key = next(k for k in keys if k.get("kid") == header["kid"] and k.get("kty") == "RSA")
        claims = jwt.decode(id_token, jwt.PyJWK.from_dict(key).key, algorithms=["RS256"], audience=client_id,
                            issuer=ISSUER, options={"require": ["exp", "iat", "sub", "iss", "aud"], "verify_exp": not allow_expired}, leeway=30)
        if not isinstance(claims.get("sub"), str) or not claims["sub"]:
            raise ValueError()
        if nonce is not None and not secrets.compare_digest(str(claims.get("nonce", "")), nonce):
            raise ValueError()
        return claims
    except (jwt.PyJWTError, ValueError, StopIteration, TypeError, KeyError):
        raise ChatGPTError("无法验证 ChatGPT 登录身份，请重新授权。", "chatgpt_identity_invalid") from None


def finish_sign_in(attempt: dict, query: dict, root: Path) -> dict:
    if not secrets.compare_digest(str(query.get("state", "")), attempt["state"]):
        raise ChatGPTError("登录返回状态不匹配，请重新连接。")
    if query.get("error"):
        raise ChatGPTError("本次 ChatGPT 授权未完成。", "chatgpt_consent_declined")
    issued = query.get("client_id") or attempt.get("client_id")
    if not isinstance(issued, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", issued) or issued == "dynamic_agent_client":
        raise ChatGPTError("ChatGPT 未返回有效的应用注册信息。")
    if attempt.get("client_id") and issued != attempt["client_id"]:
        raise ChatGPTError("ChatGPT 返回了另一份注册信息，请重新连接。")
    if not isinstance(query.get("code"), str) or not query["code"]:
        raise ChatGPTError("ChatGPT 未返回登录授权码。")
    # Preserve registration even if the one-time code expires before exchange.
    with locked(root):
        write_private(root / "registration.json", {"client_id": issued})
    response = http_json("POST", TOKEN, data={"grant_type": "authorization_code", "client_id": issued,
        "code": query["code"], "code_verifier": attempt["verifier"], "redirect_uri": attempt["redirect_uri"], "resource": RESOURCE})
    claims = verify_identity(str(response.get("id_token", "")), issued, nonce=attempt["nonce"])
    if attempt.get("subject") and attempt["subject"] != claims["sub"]:
        raise ChatGPTError("登录账号与选择的账号不一致，原连接已保留。")
    record = token_record(response, issued, claims)
    account_id = import_account(root, record, verified=True)
    return {"account_id": account_id, **record}


def token_record(data: dict, client_id: str, claims: dict) -> dict:
    if not isinstance(data.get("access_token"), str) or not data["access_token"] or not isinstance(data.get("refresh_token"), str) or not data["refresh_token"]:
        raise ChatGPTError("ChatGPT 未返回完整的可续期凭据。")
    seconds = data.get("expires_in")
    if not isinstance(seconds, (int, float)) or isinstance(seconds, bool) or seconds <= 0:
        raise ChatGPTError("ChatGPT 未返回有效的登录有效期。")
    scope = data.get("scope", "")
    scopes = scope.split() if isinstance(scope, str) else []
    return {"client_id": client_id, "subject": claims["sub"], "email": str(claims.get("email") or ""),
            "id_token": str(data.get("id_token") or ""), "access_token": data["access_token"], "refresh_token": data["refresh_token"],
            "scopes": scopes, "expires_at": time.time() + seconds}


def import_account(root: Path, record: dict, *, verified: bool = False) -> str:
    client_id = record.get("client_id")
    if not isinstance(client_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", client_id) or client_id == "dynamic_agent_client":
        raise ChatGPTError("连接文件中的应用注册信息无效。")
    if not verified:
        claims = verify_identity(str(record.get("id_token") or ""), client_id, allow_expired=True)
        if record.get("subject") != claims["sub"]:
            raise ChatGPTError("连接文件的账号身份不一致。")
        record = {**record, "email": str(claims.get("email") or "")}
    if not isinstance(record.get("subject"), str) or not record["subject"]:
        raise ChatGPTError("连接文件缺少账号信息。")
    if not all(isinstance(record.get(k), str) and record[k] for k in ("access_token", "refresh_token", "id_token")):
        raise ChatGPTError("连接文件缺少完整凭据。")
    if not isinstance(record.get("scopes"), list) or not all(isinstance(s, str) for s in record["scopes"]):
        raise ChatGPTError("连接文件的授权范围无效。")
    if not isinstance(record.get("expires_at"), (int, float)):
        raise ChatGPTError("连接文件缺少有效期。")
    account_id = hashlib.sha256((client_id + "\0" + record["subject"]).encode()).hexdigest()[:32]
    # Import never overwrites this runtime's independently assigned host ID.
    host_id(root)
    with locked(root):
        records = read_store(root)
        records[account_id] = {k: record[k] for k in ("client_id", "subject", "email", "id_token", "access_token", "refresh_token", "scopes", "expires_at")}
        write_private(root / "accounts.json", records)
    return account_id


def list_accounts(root: Path) -> list[dict]:
    with locked(root):
        return [{"id": key, "email": item.get("email", ""), "label": item.get("email") or "ChatGPT 账号",
                 "plan_enabled": PLAN_SCOPE in item.get("scopes", []), "connected": bool(item.get("refresh_token")),
                 "needs_reconnect": not bool(item.get("refresh_token"))}
                for key, item in read_store(root).items()]


def access_token(root: Path, account_id: str, *, force_refresh: bool = False) -> str:
    with locked(root):
        records = read_store(root)
        record = records.get(account_id)
        if not record or not record.get("refresh_token"):
            raise ChatGPTError("请先连接或重新授权 ChatGPT 账号。", "chatgpt_sign_in_required")
        if PLAN_SCOPE not in record.get("scopes", []):
            raise ChatGPTError("此连接尚未授权使用 ChatGPT 订阅，请重新授权。", "chatgpt_plan_not_authorized")
        if not force_refresh and record.get("access_token") and record.get("expires_at", 0) > time.time() + 90:
            return record["access_token"]
        try:
            response = http_json("POST", TOKEN, data={"grant_type": "refresh_token", "client_id": record["client_id"],
                "refresh_token": record["refresh_token"], "resource": RESOURCE})
        except ChatGPTError as error:
            if error.code in TERMINAL_REFRESH:
                records[account_id] = {k: v for k, v in record.items() if k not in {"access_token", "refresh_token", "id_token"}}
                write_private(root / "accounts.json", records)
                raise ChatGPTError("ChatGPT 授权已失效，请重新连接。", "chatgpt_sign_in_required") from None
            raise
        merged = {**response, "id_token": response.get("id_token") or record["id_token"],
                  "refresh_token": response.get("refresh_token") or record["refresh_token"],
                  "scope": response.get("scope", " ".join(record["scopes"]))}
        claims = {"sub": record["subject"], "email": record["email"]}
        if response.get("id_token"):
            claims = verify_identity(response["id_token"], record["client_id"])
            if claims["sub"] != record["subject"]:
                raise ChatGPTError("续期返回了不同账号，连接未被替换。")
        updated = token_record(merged, record["client_id"], claims)
        records[account_id] = updated
        write_private(root / "accounts.json", records)
        if PLAN_SCOPE not in updated["scopes"]:
            raise ChatGPTError("ChatGPT 订阅授权已被取消，请重新授权。", "chatgpt_plan_not_authorized")
        return updated["access_token"]


def disconnect(root: Path, account_id: str) -> dict:
    with locked(root):
        records = read_store(root)
        record = records.get(account_id)
        if record is None:
            raise ChatGPTError("未找到此 ChatGPT 连接。")
        revoked = not bool(record.get("refresh_token"))
        if not revoked:
            try:
                http_json("POST", REVOKE, data={"token": record["refresh_token"], "token_type_hint": "refresh_token", "client_id": record["client_id"]})
                revoked = True
            except ChatGPTError:
                pass
        records[account_id] = {k: v for k, v in record.items() if k not in {"access_token", "refresh_token", "id_token"}}
        write_private(root / "accounts.json", records)
        return {"disconnected": True, "revocation_confirmed": revoked}


def list_models(root: Path, account_id: str) -> list[dict]:
    data = http_json("GET", RESOURCE + "/models", token=access_token(root, account_id))
    if not isinstance(data.get("models"), list):
        raise ChatGPTError("ChatGPT 返回的模型列表格式无效。")
    result, seen = [], set()
    for item in data["models"]:
        if not isinstance(item, dict) or item.get("visibility") != "list":
            continue
        slug = item.get("slug")
        if not isinstance(slug, str) or not slug or len(slug) > 200 or slug in seen:
            continue
        seen.add(slug)
        result.append({"id": slug, "name": str(item.get("display_name") or slug)[:200]})
        if len(result) == 500:
            break
    return result
