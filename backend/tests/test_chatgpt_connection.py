"""Synthetic keys/OAuth/model service only; no real account or production data."""
from __future__ import annotations

from app.services import daily_chat_context
from app.services import daily_recall_engine

import asyncio
import io
import json
import stat
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app import chatgpt_auth as auth, chatgpt_connections as connections, model_profiles
from app.services import daily_model_io
from app.services import chatgpt_model as model, daily_context
from app.db import connect

_FETCH_PROVIDER_WINDOW = model_profiles.fetch_provider_window


@pytest.fixture
def identity(monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update(kid="synthetic-key", alg="RS256")
    def token(nonce="test-nonce", **extra):
        return jwt.encode({"iss": auth.ISSUER, "aud": "oaiapp_test", "sub": "synthetic-user", "email": "test@example.invalid",
                           "iat": int(time.time()), "exp": int(time.time()) + 3600, "nonce": nonce, **extra}, key, algorithm="RS256", headers={"kid": "synthetic-key"})
    original = auth.http_json
    monkeypatch.setattr(auth, "http_json", lambda method, url, **kw: {"keys": [jwk]} if url == auth.JWKS else original(method, url, **kw))
    return token, jwk


@pytest.fixture
def record(identity):
    return {"client_id": "oaiapp_test", "subject": "synthetic-user", "email": "test@example.invalid", "id_token": identity[0](),
            "access_token": "synthetic-access", "refresh_token": "synthetic-refresh", "scopes": auth.SCOPES.split(), "expires_at": time.time() + 3600}


def test_authorization_pkce_dynamic_registration_and_state(tmp_path, identity, monkeypatch):
    attempt = auth.begin_sign_in(tmp_path, "http://127.0.0.1:12345/auth/callback")
    query = parse_qs(urlsplit(attempt["url"]).query)
    assert query["client_id"] == ["dynamic_agent_client"]
    assert query["agent_name_hint"] == ["Aevora"]
    assert query["ext_agent_host_id"] == [auth.host_id(tmp_path)]
    assert query["code_challenge_method"] == ["S256"]
    calls = []
    def http(method, url, **kw):
        calls.append((method, url, kw))
        if url == auth.JWKS:
            return {"keys": [identity[1]]}
        assert kw["data"]["client_id"] == "oaiapp_test"
        assert kw["data"]["code_verifier"] == attempt["verifier"]
        return {"access_token": "synthetic-access", "refresh_token": "synthetic-refresh", "id_token": identity[0](attempt["nonce"]), "expires_in": 3600, "scope": auth.SCOPES}
    monkeypatch.setattr(auth, "http_json", http)
    with pytest.raises(auth.ChatGPTError):
        auth.finish_sign_in(attempt, {"state": "wrong", "code": "one-time-code", "client_id": "oaiapp_test"}, tmp_path)
    assert not calls
    result = auth.finish_sign_in(attempt, {"state": attempt["state"], "code": "one-time-code", "client_id": "oaiapp_test"}, tmp_path)
    assert auth.list_accounts(tmp_path)[0]["plan_enabled"]
    assert result["client_id"] == "oaiapp_test"
    assert stat.S_IMODE((tmp_path / "accounts.json").stat().st_mode) == 0o600
    assert stat.S_IMODE(tmp_path.stat().st_mode) & 0o077 == 0


@pytest.mark.parametrize("case", ["nonce", "audience", "expired", "signature"])
def test_identity_must_verify_signature_and_claims(identity, case):
    token = identity[0](nonce="different" if case == "nonce" else "test-nonce", **({"aud": "wrong"} if case == "audience" else {"exp": int(time.time()) - 120} if case == "expired" else {}))
    if case == "signature":
        parts = token.split("."); parts[1] = parts[1][:-3] + "AAA"; token = ".".join(parts)
    with pytest.raises(auth.ChatGPTError):
        auth.verify_identity(token, "oaiapp_test", nonce="test-nonce")


def test_import_preserves_vm_host_and_no_credentials_in_status(tmp_path, record):
    vm_host = auth.host_id(tmp_path)
    account = auth.import_account(tmp_path, {**record, "ext_agent_host_id": "urn:uuid:laptop"})
    assert auth.host_id(tmp_path) == vm_host
    rendered = json.dumps(auth.list_accounts(tmp_path))
    assert account in rendered
    assert "synthetic-access" not in rendered and "synthetic-refresh" not in rendered and record["id_token"] not in rendered


def test_no_plan_permission_never_calls_inference(tmp_path, record, monkeypatch):
    account = auth.import_account(tmp_path, {**record, "scopes": ["openid"]})
    monkeypatch.setattr(auth, "http_json", lambda *a, **kw: pytest.fail("no inference without subscription permission"))
    with pytest.raises(auth.ChatGPTError, match="尚未授权"):
        auth.access_token(tmp_path, account)


def test_refresh_is_serialized_and_rotating_token_is_saved(tmp_path, record, monkeypatch):
    account = auth.import_account(tmp_path, {**record, "expires_at": 0})
    calls = []
    def refresh(method, url, **kw):
        assert url == auth.TOKEN
        calls.append(kw["data"])
        time.sleep(.05)
        return {"access_token": "rotated-access", "refresh_token": "rotated-refresh", "expires_in": 3600}
    monkeypatch.setattr(auth, "http_json", refresh)
    with ThreadPoolExecutor(2) as executor:
        values = list(executor.map(lambda _: auth.access_token(tmp_path, account), range(2)))
    assert values == ["rotated-access", "rotated-access"] and len(calls) == 1
    assert calls[0]["client_id"] == "oaiapp_test"
    assert calls[0]["resource"] == auth.RESOURCE
    assert auth.read_store(tmp_path)[account]["refresh_token"] == "rotated-refresh"


@pytest.mark.parametrize("terminal", [True, False])
def test_refresh_failure_distinguishes_terminal_and_temporary(tmp_path, record, monkeypatch, terminal):
    account = auth.import_account(tmp_path, {**record, "expires_at": 0})
    def fail(*a, **kw):
        raise auth.ChatGPTError("合成错误", "invalid_grant" if terminal else "chatgpt_network_error")
    monkeypatch.setattr(auth, "http_json", fail)
    with pytest.raises(auth.ChatGPTError):
        auth.access_token(tmp_path, account)
    assert bool(auth.read_store(tmp_path)[account].get("refresh_token")) != terminal


def test_disconnect_reports_unconfirmed_revocation(tmp_path, record, monkeypatch):
    account = auth.import_account(tmp_path, record)
    def fail(*a, **kw): raise auth.ChatGPTError("合成离线")
    monkeypatch.setattr(auth, "http_json", fail)
    assert auth.disconnect(tmp_path, account) == {"disconnected": True, "revocation_confirmed": False}
    assert auth.list_accounts(tmp_path)[0]["needs_reconnect"]
    assert "refresh_token" not in auth.read_store(tmp_path)[account]


def test_official_catalog_uses_models_visibility_and_slug(tmp_path, record, monkeypatch):
    account = auth.import_account(tmp_path, record)
    monkeypatch.setattr(auth, "http_json", lambda *a, **kw: {"models": [{"slug": "allowed", "display_name": "Shown", "visibility": "list"}, {"slug": "hidden", "visibility": "hidden"}, {"slug": "allowed", "visibility": "list"}]})
    assert auth.list_models(tmp_path, account) == [{"id": "allowed", "name": "Shown"}]


@pytest.fixture
def subscription(client, settings, record, monkeypatch):
    account = auth.import_account(connections.root(settings), record)
    monkeypatch.setattr(auth, "list_models", lambda *a: [{"id": "synthetic-chat", "name": "Synthetic"}])
    body = {"provider": connections.PROVIDER, "base_url": auth.RESOURCE, "model": "synthetic-chat", "account_id": account, "max_input_tokens": 110000, "hard_input_tokens": 110000}
    return account, body


def test_subscription_save_switch_back_preserves_original_api_bytes(client, settings, subscription):
    _, body = subscription
    api = {"base_url": "https://provider.invalid/v1", "model": "original-model", "api_key": "original-api-secret"}
    assert client.put("/api/daily/model-profiles/assistant_primary", json=api).status_code == 200
    original = model_profiles._path(settings).read_bytes()
    response = client.put("/api/daily/model-profiles/assistant_primary", json=body)
    assert response.status_code == 200, response.text
    assert response.json()["provider"] == connections.PROVIDER
    assert model_profiles._path(settings).read_bytes() == original
    payload = response.text + client.get("/api/daily/model-profiles").text + client.get("/api/daily/chatgpt/accounts").text
    for secret in ("original-api-secret", "synthetic-access", "synthetic-refresh"):
        assert secret not in payload
    # Saving API selection does not need the original secret from the browser.
    assert client.put("/api/daily/model-profiles/assistant_primary", json={"provider": "openai_compatible", "base_url": api["base_url"], "model": api["model"]}).status_code == 200
    active = model_profiles.get_chat_profile(settings)
    assert active["api_key"] == api["api_key"] and active["model"] == "original-model"
    assert connections.read(settings)["assistant_primary"]["account_id"] == body["account_id"]


def test_background_models_and_unknown_account_or_model_rejected(client, subscription):
    _, body = subscription
    assert client.put("/api/daily/model-profiles/embedding", json=body).status_code == 422
    assert client.put("/api/daily/model-profiles/assistant_primary", json={**body, "account_id": "wrong"}).status_code == 422
    assert client.put("/api/daily/model-profiles/assistant_primary", json={**body, "model": "not-in-catalog"}).status_code == 422


def test_connector_download_and_all_management_routes_require_app_auth(client):
    for url in ("/api/daily/chatgpt/accounts", "/api/daily/chatgpt/connector", "/api/daily/chatgpt/accounts/other/models"):
        assert client.get(url, headers={"Authorization": "Bearer wrong"}).status_code == 401
    response = client.get("/api/daily/chatgpt/connector")
    assert response.status_code == 200
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    assert set(archive.namelist()) == {"connect_chatgpt.py", "chatgpt_auth.py", "requirements.txt", "README.md"}
    assert not any("accounts.json" in name for name in archive.namelist())


class Pieces(httpx.AsyncByteStream):
    def __init__(self, events, closed=None): self.events, self.closed = events, closed
    async def __aiter__(self):
        for event in self.events:
            if event is None:
                await asyncio.sleep(60)
            else:
                raw = ("data: " + json.dumps(event, ensure_ascii=False) + "\r\n\r\n").encode()
                yield raw[:7]
                yield raw[7:]
    async def aclose(self):
        if self.closed: self.closed.set()


def completed(text="合成回复", calls=None):
    output = [{"type": "reasoning", "id": "rs-test", "summary": [], "encrypted_content": "encrypted-only"}]
    if text:
        output.append({"type": "message", "id": "msg-test", "role": "assistant", "phase": "final_answer" if not calls else "commentary", "status": "completed", "content": [{"type": "output_text", "text": text, "annotations": []}]})
    output.extend(calls or [])
    return {"type": "response.completed", "response": {"status": "completed", "output": output, "usage": {"input_tokens": 20, "output_tokens": 5, "total_tokens": 25}}}


@pytest.fixture
def transport(monkeypatch):
    original = httpx.AsyncClient
    def install(handler):
        monkeypatch.setattr(model.httpx, "AsyncClient", lambda **kw: original(**kw, transport=httpx.MockTransport(handler)))
    return install


def model_profile(settings, account):
    return {"provider": connections.PROVIDER, "model": "synthetic-chat", "account_id": account, "_chatgpt_root": str(connections.root(settings))}


def test_responses_payload_uses_developer_and_namespaces_without_api_parameters():
    profile = {"model": "test", "account_id": "test"}
    tools = [{"type": "function", "function": {"name": "list_memories", "parameters": {"type": "object"}}}]
    payload = model.request_payload(profile, [{"role": "system", "content": "人设与召回"}, {"role": "user", "content": "你好"}], tools)
    assert payload["store"] is False and payload["stream"] is True
    assert payload["input"][0]["role"] == "developer"
    assert payload["tools"][0]["type"] == "namespace"
    assert not ({"max_tokens", "max_output_tokens", "previous_response_id", "temperature", "conversation"} & payload.keys())


def test_stream_only_visible_text_and_completed_confirm_success(settings, subscription, transport):
    account, _ = subscription
    seen, visible = [], []
    class Writer:
        def text(self, text): visible.append(text)
    def handler(request):
        assert str(request.url) == auth.RESOURCE + "/responses"
        assert request.headers["Authorization"] == "Bearer synthetic-access"
        seen.append(json.loads(request.content))
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=Pieces([
            {"type": "response.reasoning_text.delta", "delta": "不可显示的内部文本"},
            {"type": "response.output_text.delta", "delta": "合成回复"}, completed()]))
    transport(handler)
    result = asyncio.run(model.request(model_profile(settings, account), [{"role": "user", "content": "你好"}], writer=Writer()))
    assert visible == ["合成回复"] and result["content"] == "合成回复"
    assert result["usage"]["prompt_tokens"] == 20
    assert "不可显示" not in json.dumps(result)


@pytest.mark.parametrize("case", ["eof", "incomplete", "quota", "wrong_content_type"])
def test_incomplete_stream_and_quota_do_not_commit_as_success(settings, subscription, transport, case):
    account, _ = subscription
    events = [{"type": "response.output_text.delta", "delta": "部分草稿"}]
    if case == "incomplete": events.append({"type": "response.incomplete", "response": {"status": "incomplete"}})
    if case == "quota": events.append({"type": "response.failed", "response": {"error": {"code": "subscription_sharing_usage_limit_exceeded", "message": "synthetic-access must never leak"}}})
    transport(lambda request: httpx.Response(200, headers={"Content-Type": "application/json" if case == "wrong_content_type" else "text/event-stream"}, stream=Pieces(events)))
    with pytest.raises(auth.ChatGPTError) as error:
        asyncio.run(model.request(model_profile(settings, account), [{"role": "user", "content": "你好"}]))
    assert "synthetic-access" not in str(error.value)
    if case == "quota": assert "额度" in str(error.value)


def test_tool_replay_preserves_namespace_phase_and_encrypted_items():
    profile = {"model": "test", "account_id": "account"}
    tool = {"type": "function_call", "id": "fc-test", "call_id": "call-test", "namespace": "aevora", "name": "list_memories", "arguments": "{}"}
    tools = [{"type": "function", "function": {"name": "list_memories"}}]
    result = model._result(completed("我查一下", [tool])["response"], profile, tools)
    message = {"role": "assistant", "content": result["content"], "tool_calls": result["tool_calls"], "_response_items": result["_response_items"], "_response_scope": result["_response_scope"]}
    payload = model.request_payload(profile, [message, {"role": "tool", "tool_call_id": "call-test", "content": "[]"}], tools)
    assert payload["input"][0]["encrypted_content"] == "encrypted-only"
    assert payload["input"][1]["phase"] == "commentary"
    assert payload["input"][2]["namespace"] == "aevora"
    assert payload["input"][-1]["type"] == "function_call_output"
    assert len([item for item in payload["input"] if item.get("type") == "function_call"]) == 1
    switched = model.request_payload({**profile, "account_id": "another-account"}, [message], tools)
    assert "encrypted-only" not in json.dumps(switched)


@pytest.mark.parametrize("credential_delay", [0, .1])
def test_cancel_closes_actual_transport(settings, subscription, transport, monkeypatch, credential_delay):
    account, _ = subscription
    closed = threading.Event()
    original_access_token = auth.access_token
    def delayed_access_token(*args, **kwargs):
        time.sleep(credential_delay)
        return original_access_token(*args, **kwargs)
    monkeypatch.setattr(auth, "access_token", delayed_access_token)
    async def run():
        started = asyncio.Event()
        class ActiveStream(Pieces):
            async def __aiter__(self):
                started.set()
                async for part in super().__aiter__():
                    yield part
        transport(lambda request: httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=ActiveStream([None], closed)))
        task = asyncio.create_task(model.request(model_profile(settings, account), [{"role": "user", "content": "hello"}]))
        try:
            # Token preparation runs in a thread; a fixed 50ms wait may cancel
            # before any transport exists, which cannot test transport cleanup.
            await asyncio.wait_for(started.wait(), timeout=3)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError): await task
    asyncio.run(run())
    assert closed.is_set()


def test_complete_chat_tool_round_and_next_turn_replay(client, settings, subscription, transport, monkeypatch):
    account, body = subscription
    assert client.put("/api/daily/model-profiles/assistant_primary", json=body).status_code == 200
    daily_model_io._TOOL_SUPPORT_CACHE.clear()
    async def no_review(*args, **kw): return {"reviewed": False}
    async def no_recall(*args, **kw): return {"engine": "v2", "context": "", "injected": [], "reserved": [], "scores": {}}
    monkeypatch.setattr(daily_chat_context, "_cognition_residency_review", no_review)
    monkeypatch.setattr(daily_recall_engine, "prepare", no_recall)
    persona = client.post("/api/daily/personas", json={"label": "合成订阅人格", "ai_persona": "请保留人设设定"}).json()
    conversation = client.post("/api/daily/conversations", json={"persona_id": persona["id"]}).json()
    requests = []
    def handler(request):
        payload = json.loads(request.content); requests.append(payload)
        assert payload["input"][0]["role"] == "developer"
        assert "请保留人设设定" in payload["input"][0]["content"]
        if len(requests) == 1:
            call = {"type": "function_call", "id": "fc-memory", "call_id": "memory-read-1", "namespace": "aevora", "name": "list_memories", "arguments": '{"limit":1}'}
            event = completed("我查看一下记忆。", [call])
        else:
            assert any(item.get("type") == "function_call_output" and item["call_id"] == "memory-read-1" for item in payload["input"])
            assert any(item.get("encrypted_content") == "encrypted-only" for item in payload["input"])
            event = completed("已查看当前记忆。")
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=Pieces([event]))
    transport(handler)
    endpoint = f"/api/daily/conversations/{conversation['id']}"
    response = client.post(endpoint + "/turns", json={"content": "看看记忆", "idempotency_key": "subscription-tool-0001"})
    assert response.status_code == 200, response.text
    assert len(requests) == 2
    assert client.get(endpoint + "/messages").json()["messages"][-1]["content"] == "已查看当前记忆。"
    response = client.post(endpoint + "/turns", json={"content": "继续聊聊", "idempotency_key": "subscription-tool-0002"})
    assert response.status_code == 200, response.text
    assert len(requests) == 3
    conn = connect(settings.db_path)
    try:
        saved = conn.execute("SELECT payload_json FROM daily_turn_context_items WHERE kind='tool_call_batch'").fetchone()
        assert "response_items" in json.loads(saved["payload_json"])
    finally: conn.close()


def test_quota_error_visible_and_no_automatic_api_fallback(client, settings, subscription, transport, monkeypatch):
    _, body = subscription
    assert client.put("/api/daily/model-profiles/assistant_primary", json=body).status_code == 200
    async def no_review(*args, **kw): return {"reviewed": False}
    async def no_recall(*args, **kw): return {"engine": "v2", "context": "", "injected": [], "reserved": [], "scores": {}}
    monkeypatch.setattr(daily_chat_context, "_cognition_residency_review", no_review)
    monkeypatch.setattr(daily_recall_engine, "prepare", no_recall)
    monkeypatch.setattr(daily_model_io, "_request_model", lambda *a, **kw: pytest.fail("subscription must not fall back to API billing"))
    persona = client.post("/api/daily/personas", json={"label": "合成额度失败"}).json()
    conversation = client.post("/api/daily/conversations", json={"persona_id": persona["id"]}).json()
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(429, json={"error": {"code": "subscription_sharing_usage_limit_exceeded", "message": "synthetic-access"}})
    transport(handler)
    endpoint = f"/api/daily/conversations/{conversation['id']}"
    response = client.post(endpoint + "/turns", json={"content": "额度失败", "idempotency_key": "subscription-quota-0001"})
    assert response.status_code == 502 and "额度" in response.text
    assert response.json()["error"]["detail"]["connection_code"] == "subscription_sharing_usage_limit_exceeded"
    assert "synthetic-access" not in response.text
    assert len(calls) == 1
    messages = client.get(endpoint + "/messages").json()["messages"]
    assert len(messages) == 1 and messages[0]["role"] == "user"


def test_check_endpoint_requires_completed_request(client, subscription, transport):
    account, _ = subscription
    transport(lambda request: httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=Pieces([completed("Aevora connection OK")])))
    response = client.post("/api/daily/chatgpt/check", json={"account_id": account, "model": "synthetic-chat"})
    assert response.status_code == 200 and response.json()["completed"]
    assert "synthetic-access" not in response.text


def test_registration_is_retained_when_code_exchange_fails(tmp_path, monkeypatch):
    attempt = auth.begin_sign_in(tmp_path, "http://127.0.0.1:12345/auth/callback")
    def fail(*a, **kw): raise auth.ChatGPTError("授权码已过期", "invalid_grant")
    monkeypatch.setattr(auth, "http_json", fail)
    with pytest.raises(auth.ChatGPTError):
        auth.finish_sign_in(attempt, {"state": attempt["state"], "code": "expired", "client_id": "oaiapp_test"}, tmp_path)
    assert json.loads((tmp_path / "registration.json").read_text())["client_id"] == "oaiapp_test"
    returning = auth.begin_sign_in(tmp_path, "http://127.0.0.1:54321/auth/callback", {"client_id": "oaiapp_test"})
    assert parse_qs(urlsplit(returning["url"]).query)["client_id"] == ["oaiapp_test"]
    assert "agent_name_hint" not in parse_qs(urlsplit(returning["url"]).query)


def test_local_connector_completes_loopback_callback_without_logging_codes(tmp_path, identity, monkeypatch, capsys):
    import importlib.util
    import sys
    import urllib.request
    from pathlib import Path
    monkeypatch.setitem(sys.modules, "chatgpt_auth", auth)
    path = Path(__file__).resolve().parents[2] / "tools/chatgpt-connector/connect_chatgpt.py"
    spec = importlib.util.spec_from_file_location("aevora_connector_test", path)
    helper = importlib.util.module_from_spec(spec); spec.loader.exec_module(helper)
    pending_nonce = []
    threads = []
    def browser(url):
        q = parse_qs(urlsplit(url).query); pending_nonce.append(q["nonce"][0])
        callback = q["redirect_uri"][0] + "?" + auth.urlencode({"state": q["state"][0], "code": "one-time-code-not-for-logs", "client_id": "oaiapp_test"})
        def get():
            with urllib.request.urlopen(callback, timeout=5) as response: assert response.status == 200
        thread = threading.Thread(target=get); thread.start(); threads.append(thread)
        return True
    monkeypatch.setattr(helper.webbrowser, "open", browser)
    def http(method, url, **kw):
        if url == auth.JWKS: return {"keys": [identity[1]]}
        assert url == auth.TOKEN
        return {"access_token": "synthetic-access", "refresh_token": "synthetic-refresh", "id_token": identity[0](pending_nonce[0]), "expires_in": 3600, "scope": auth.SCOPES}
    monkeypatch.setattr(auth, "http_json", http)
    result = helper.connect(tmp_path)
    for thread in threads: thread.join(5)
    assert result["account_id"] in auth.read_store(tmp_path)
    output = capsys.readouterr()
    assert "one-time-code-not-for-logs" not in output.out + output.err
    assert "synthetic-access" not in output.out + output.err


def test_input_images_files_and_tool_output_are_converted_without_upload_api():
    payload = model.request_payload({"model": "test", "account_id": "account"}, [{"role": "user", "content": [
        {"type": "text", "text": "附件"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,synthetic"}},
        {"type": "file", "file": {"filename": "sample.txt", "file_data": "data:text/plain;base64,c2FtcGxl"}},
    ]}])
    assert [part["type"] for part in payload["input"][0]["content"]] == ["input_text", "input_image", "input_file"]
    assert "file_id" not in json.dumps(payload)


def test_subscription_ignores_api_tool_unsupported_cache(client, settings, subscription, transport, monkeypatch):
    _, body = subscription
    assert client.put("/api/daily/model-profiles/assistant_primary", json=body).status_code == 200
    daily_model_io._TOOL_SUPPORT_CACHE[(auth.RESOURCE, "synthetic-chat")] = False
    async def no_review(*args, **kw): return {"reviewed": False}
    async def no_recall(*args, **kw): return {"engine": "v2", "context": "", "injected": [], "reserved": [], "scores": {}}
    monkeypatch.setattr(daily_chat_context, "_cognition_residency_review", no_review)
    monkeypatch.setattr(daily_recall_engine, "prepare", no_recall)
    p = client.post("/api/daily/personas", json={"label": "缓存隔离"}).json()
    c = client.post("/api/daily/conversations", json={"persona_id": p["id"]}).json()
    seen = []
    def handler(request):
        seen.append(json.loads(request.content))
        assert seen[-1].get("tools"), "API compatibility cache must not remove subscription tools"
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=Pieces([completed()]))
    transport(handler)
    response = client.post(f"/api/daily/conversations/{c['id']}/turns", json={"content": "你好", "idempotency_key": "cache-subscription-0001"})
    assert response.status_code == 200 and len(seen) == 1
    conn = connect(settings.db_path)
    try:
        row = conn.execute("SELECT payload FROM daily_events WHERE conversation_id=? AND type='daily.model.usage'",
                           (c["id"],)).fetchone()
    finally:
        conn.close()
    usage = json.loads(row["payload"])
    assert usage["chatgpt_cache"]["state"] == "unreported"
    assert usage["cached_tokens"] is None and usage["chatgpt_cache"]["tool_count"] > 0


def test_subscription_capacity_unknown_is_explicit_and_known_window_is_checked(client, subscription, monkeypatch):
    _, body = subscription
    monkeypatch.setattr(model_profiles, "fetch_provider_window", _FETCH_PROVIDER_WINDOW)
    response = client.put("/api/daily/model-profiles/assistant_primary", json=body)
    assert response.status_code == 200 and response.json()["window_notice"]
    assert response.json()["window_source"] == "hard_fallback"
    response = client.put("/api/daily/model-profiles/assistant_primary", json={**body, "model_context_tokens": 128000})
    assert response.status_code == 200 and response.json()["window_source"] == "manual"
    response = client.put("/api/daily/model-profiles/assistant_primary", json={**body, "model_context_tokens": 128000, "hard_input_tokens": 120000})
    assert response.status_code == 422


@pytest.mark.parametrize("content_type", [None, "", "  "])
def test_headerless_sse_requires_completed_response(settings, subscription, transport, content_type):
    account, _ = subscription
    def handler(request):
        assert request.headers["Accept"] == "text/event-stream"
        headers = {} if content_type is None else {"Content-Type": content_type}
        return httpx.Response(200, headers=headers, stream=Pieces([
            {"type": "response.output_text.delta", "delta": "合成回复"}, completed()]))
    transport(handler)
    result = asyncio.run(model.request(model_profile(settings, account), [{"role": "user", "content": "合成测试"}]))
    assert result['content'] == '合成回复'
    assert result['usage']['total_tokens'] == 25


@pytest.mark.parametrize("case", ["html", "json", "invalid_data", "partial", "failed", "incomplete"])
def test_headerless_response_cannot_turn_errors_or_partial_output_into_success(settings, subscription, transport, case):
    account, _ = subscription
    class Raw(httpx.AsyncByteStream):
        async def __aiter__(self):
            value = {'html': '<html>not a model stream</html>\n',
                     'json': json.dumps(completed()['response']) + '\n',
                     'invalid_data': 'data: not-json\n\n'}[case]
            yield value.encode()
    if case in {'html', 'json', 'invalid_data'}:
        stream = Raw()
    else:
        events = [{"type": "response.output_text.delta", "delta": "部分回复"}]
        if case == 'failed': events.append({'type':'response.failed', 'response':{'error':{'code':'subscription_sharing_usage_limit_exceeded'}}})
        if case == 'incomplete': events.append({'type':'response.incomplete','response':{'status':'incomplete'}})
        stream = Pieces(events)
    transport(lambda request: httpx.Response(200, stream=stream))
    with pytest.raises(auth.ChatGPTError) as error:
        asyncio.run(model.request(model_profile(settings, account), [{"role":"user", "content":"合成测试"}]))
    if case == 'failed': assert error.value.code == 'subscription_sharing_usage_limit_exceeded'


def test_headerless_tool_result_uses_existing_function_validation(settings, subscription, transport):
    account, _ = subscription
    call = {'type':'function_call','call_id':'headerless-tool','name':'list_memories',
            'namespace':'aevora','arguments':'{}'}
    transport(lambda request: httpx.Response(200, stream=Pieces([completed('', [call])])))
    tools = [{'type':'function','function':{'name':'list_memories','parameters':{'type':'object'}}}]
    result = asyncio.run(model.request(model_profile(settings, account), [{'role':'user','content':'合成工具测试'}], tools))
    assert result['tool_calls'][0]['id'] == 'headerless-tool'
    with pytest.raises(auth.ChatGPTError):
        asyncio.run(model.request(model_profile(settings, account), [{'role':'user','content':'合成工具测试'}]))


@pytest.mark.parametrize("count,state", [(0, "miss"), (12, "hit"), (True, "invalid"),
                                         (-1, "invalid"), (21, "invalid"), (None, "invalid")])
def test_gpt_cache_diagnostics(settings, subscription, transport, count, state):
    profile = model_profile(settings, subscription[0])
    event = completed()
    event["response"]["usage"]["input_tokens_details"] = {"cached_tokens": count}
    transport(lambda req: httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                                         stream=Pieces([event])))
    messages = [{"role": "system", "content": "private-persona"}, {"role": "user", "content": "private-chat"}]
    tools = [{"type": "function", "function": {"name": "private-tool"}}]
    result = asyncio.run(model.request(profile, messages, tools))
    diag = result["_chatgpt_cache"]
    assert diag["state"] == state and not diag["has_cache_key"]
    assert all(x not in json.dumps(diag) for x in ("private-", "synthetic-access", profile["account_id"]))
    messages.append({"role": "tool", "tool_call_id": "id", "content": "private-output"})
    def check():
        return model._cache_diagnostic(model.request_payload(profile, messages, tools), {})
    assert check()["tools_tag"] == diag["tools_tag"] and check()["tool_outputs"] == 1
    assert check()["first_developer_tag"] == diag["first_developer_tag"]
    tools[0]["function"]["description"] = "changed"
    assert check()["tools_tag"] != diag["tools_tag"]
    messages[0]["content"] = "changed"
    assert check()["first_developer_tag"] != diag["first_developer_tag"]
