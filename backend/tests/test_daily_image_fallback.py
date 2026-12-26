"""Synthetic Codex events and Images responses only."""
import asyncio
import base64
import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from types import SimpleNamespace

import pytest

from app.db import connect
from app.errors import InvalidRequest
from app.services import daily_image_fallback as fallback, daily_image_settings as prefs
from app.services import daily_image_providers as providers, notification_activity
from test_daily_album_tools import enable
from test_daily_tool_batch3 import _chat
from test_daily_tool_images import photo, tool


@pytest.fixture
def cli(tmp_path, monkeypatch):
    (tmp_path / "auth.json").write_text("{}")
    monkeypatch.setenv("AEVORA_IMAGE_CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("AEVORA_IMAGE_CODEX_BIN", "/bin/false")
    calls = []

    def images(cfg, prompt, shape):
        calls.append((prompt, shape))
        assert cfg["api_key"] == "test-secret"
        return base64.b64decode(photo()["data"])

    monkeypatch.setattr(providers, "images_request", images)
    return calls


def config(client, label="图片", **changes):
    pid = client.post("/api/daily/personas", json={"label": label}).json()["id"]
    path = enable(client, pid, **dict({"backup_enabled": True, "provider": "codex",
                                     "daily_limit": 5, "backup_limit": 2}, **changes))
    return pid, path


def preview(client, path):
    return client.post(path + "/preview", json={"preview_token": client.get(path).json()["preview_token"]})


async def exchange(events):
    async def drain():
        pass
    stream = asyncio.StreamReader()
    for event in [dict(id=1), dict(id=2, result={"thread": {"id": "T"}}), *events]:
        stream.feed_data(json.dumps(event).encode() + b"\n")
    stream.feed_eof()
    proc = SimpleNamespace(stdout=stream, stdin=SimpleNamespace(write=lambda _: None, drain=drain))
    return await providers._exchange(proc, "test", "square", None, None)


def item(method="item/completed", **fields):
    return dict(method=method, params=dict(threadId="T", item=dict(
        type="imageGeneration", id="i1", status="failed", **fields)))


def end(error=None, items=None):
    return dict(method="turn/completed", params=dict(threadId="T", turn=dict(
        status="failed" if error else "completed", items=items or [],
        error={"codexErrorInfo": error} if error else None)))


QUOTA = {"type": "usageLimitExceeded", "limitId": "image"}


@pytest.mark.parametrize("events", [
    [end("rateLimitExceeded")], [end("unauthorized")], [end("contextWindowExceeded")],
    [item("item/started"), end("usageLimitExceeded")],
    [item(failure=QUOTA)], [item(failure=QUOTA), end("other")],
    [item(failure=QUOTA, fileId="output"), end()],
    [item(failure=QUOTA), item(failure=QUOTA), end()],
    [item(failure={"type": "policy"}), end()],
    [end("usageLimitExceeded", [{"type": "imageGeneration", "status": "completed"}])],
    [dict(error={"message": "usageLimitExceeded"})],
])
def test_ambiguous_and_non_quota_events_never_switch(events):
    with pytest.raises(ValueError):
        asyncio.run(exchange(events))


def test_usage_limit_before_start():
    with pytest.raises(fallback.QuotaExhausted):
        asyncio.run(exchange([end("usageLimitExceeded")]))


def test_shared_cooldown_personal_limits_and_auto_resume(client, settings, cli, monkeypatch):
    a, path = config(client, "甲")
    _, other = config(client, "乙", backup_limit=1)
    _, off = config(client, "丙", backup_enabled=False)
    reset = int(time.time()) + 3600
    attempted = []

    async def codex(*args):
        attempted.append(1)
        if len(attempted) == 1:
            return await exchange([item(failure=dict(QUOTA, resetsAt=reset)), end()])
        return base64.b64decode(photo()["data"])

    monkeypatch.setattr(providers, "codex_request", codex)
    for endpoint in (path, other, path):
        data = preview(client, endpoint).json()
        assert data["image"] and data["backup"] and data["provider"] == "images"
    view = client.get(path).json()
    assert view["codex_reset_at"] == reset and view["backup_used"] == view["used_today"] == 2
    assert preview(client, other).status_code == preview(client, path).status_code == 422
    assert preview(client, off).status_code == 422
    assert len(cli) == 3 and len(attempted) == 1
    rows = notification_activity.feed(settings, kind="image_switch", persona_id=a)["items"]
    assert len(rows) == 1
    notification_activity.mark_read(settings, [rows[0]["id"]])
    assert notification_activity.feed(settings, kind="image_switch", persona_id=a)["items"][0]["read_at"]
    monkeypatch.setattr(fallback, "time", SimpleNamespace(time=lambda: reset + 1))
    assert preview(client, path).json()["provider"] == "codex"
    assert len(cli) == 3 and len(attempted) == 2


@pytest.mark.parametrize("problem", [TimeoutError(), ValueError("quota"), OSError(), RuntimeError()])
def test_no_retry_on_failure(client, cli, monkeypatch, problem):
    _, path = config(client)
    async def fail(*args):
        raise problem
    monkeypatch.setattr(providers, "codex_request", fail)
    assert "error" in preview(client, path).json()
    assert not cli and client.get(path).json()["backup_used"] == 0


def test_chat_fallback_and_no_replay(client, settings, cli, monkeypatch):
    def model(*args, **kwargs):
        return tool("generate_and_send_image", {"prompt": "wave", "shape": "portrait"}, 1)
    p, _, c = _chat(client, settings, monkeypatch, model)
    path = enable(client, p["id"], provider="codex", backup_enabled=True)
    async def fail(*args):
        raise fallback.QuotaExhausted()
    monkeypatch.setattr(providers, "codex_request", fail)
    for _ in range(2):
        data = client.post("/api/daily/conversations/" + c["id"] + "/turns",
                           json={"content": "画", "idempotency_key": "image-fallback-001"}).json()
        assert len(data["messages"][-1]["assets"]) == 1
    assert cli == [("wave", "portrait")]
    assert preview(client, path).status_code == 422
    with closing(connect(settings.db_path)) as conn:
        job = json.loads(conn.execute("SELECT value FROM meta WHERE key LIKE 'image_job:%'").fetchone()[0])
    assert job["provider"] == "images" and job["backup"] and job["state"] == "published"


def test_concurrent_last_slot_and_consent(client, settings, cli):
    pid, path = config(client, backup_limit=1)
    def reserve():
        return prefs.reserve_preview(settings, pid, client.get(path).json()["preview_token"])
    first, second = reserve(), reserve()
    def attempt(cfg):
        try:
            fallback.after_rejection(settings, pid, cfg, None)
            return True
        except InvalidRequest:
            return False
    with ThreadPoolExecutor(2) as pool:
        assert sum(pool.map(attempt, [first, second])) == 1
    assert client.get(path).json()["backup_used"] == 1
    cfg = reserve()
    assert client.put(path, json={"backup_enabled": False}).status_code == 200
    with pytest.raises(InvalidRequest, match="设置"):
        fallback.after_rejection(settings, pid, cfg, None)
    assert not attempt(reserve())
    assert not cli


def test_no_backup_by_default_and_no_implicit_consent_on_key_change(client, settings, cli, monkeypatch):
    pid = client.post("/api/daily/personas", json={"label": "默认关闭"}).json()["id"]
    path = enable(client, pid, provider="codex", daily_limit=4)
    assert not client.get(path).json()["backup_enabled"]
    async def reject(*args):
        raise fallback.QuotaExhausted()
    monkeypatch.setattr(providers, "codex_request", reject)
    assert "未启用" in preview(client, path).json()["error"]
    assert client.put(path, json={"backup_enabled": True, "backup_limit": 0}).status_code == 422
    assert client.put(path, json={"backup_enabled": True}).status_code == 200
    cfg = prefs.reserve_preview(settings, pid, client.get(path).json()["preview_token"])
    assert client.put(path, json={"api_key": "updated-secret"}).status_code == 200
    with pytest.raises(InvalidRequest, match="设置"):
        fallback.after_rejection(settings, pid, cfg, None)
    assert client.get(path).json()["backup_used"] == 0 and not cli


def test_failed_paid_attempt_is_counted_once(client, cli, monkeypatch):
    _, path = config(client, backup_limit=1)
    async def reject(*args):
        raise fallback.QuotaExhausted()
    def fail(*args):
        cli.append(1)
        raise TimeoutError()
    monkeypatch.setattr(providers, "codex_request", reject)
    monkeypatch.setattr(providers, "images_request", fail)
    data = preview(client, path).json()
    assert data["backup"] and "超时" in data["error"]
    assert "已用完" in preview(client, path).json()["error"]
    assert client.get(path).json()["backup_used"] == 1 and cli == [1]
