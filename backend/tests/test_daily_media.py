"""上下文组合批次四：媒体块直传、生成图登记、视觉描述管线与媒体预算（方案 §8/§9/§11/§12）。"""

from __future__ import annotations

import base64
import io
import json

import pytest

from app.services import daily_model_io
from app.config import Settings
from app.db import connect, tx
from app.services import daily_assets, daily_context, daily_distillation


def _persona(client, label: str = "媒体人格"):
    return client.post(
        "/api/daily/personas", json={"label": label, "ai_persona": "准确"},
    ).json()


def _configure_primary_model(client):
    response = client.put(
        "/api/daily/model-profiles/assistant_primary",
        json={"base_url": "https://provider.invalid/v1", "model": "test-model",
              "api_key": "test-secret"},
    )
    assert response.status_code == 200, response.text


def _conversation(client, persona_id: str):
    return client.post(
        "/api/daily/conversations", json={"persona_id": persona_id},
    ).json()


def _png_bytes() -> bytes:
    return b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def _upload(client, persona_id: str, conversation_id: str, *, kind="image",
            name="cat.png", data: bytes | None = None, mime="image/png"):
    return client.post(
        f"/api/daily/conversations/{conversation_id}/assets",
        data={"persona_id": persona_id, "kind": kind},
        files={"file": (name, io.BytesIO(data or _png_bytes()), mime)},
    )


def _patch_model(monkeypatch, replies: list[str] | None = None):
    queue = list(replies or ["回复"])

    def fake_model(profile, messages, tools=None):
        return {"content": queue.pop(0) if len(queue) > 1 else queue[0], "tool_calls": []}

    monkeypatch.setattr(daily_model_io, "_request_model", fake_model)


def _send(client, conversation_id: str, content: str, key: str,
          asset_ids: list[str] | None = None) -> dict:
    """走 API 发一轮（send_turn 是 async，测试统一走 HTTP 层）。"""
    body: dict = {"content": content, "idempotency_key": key}
    if asset_ids:
        body["asset_ids"] = asset_ids
    response = client.post(
        f"/api/daily/conversations/{conversation_id}/turns", json=body,
    )
    assert response.status_code == 200, response.text
    return response.json()


# ── 块数组直传 ────────────────────────────────────────────────────


def test_user_image_becomes_block_array_current_high_history_low(client, settings, monkeypatch):
    """带图消息：当前回合高清（无 detail），进历史后 detail=low。"""
    persona = _persona(client)
    conversation = _conversation(client, persona["id"])
    _configure_primary_model(client)
    _patch_model(monkeypatch)

    asset = _upload(client, persona["id"], conversation["id"]).json()["asset"]
    first = _send(client, conversation["id"], "帮我看这张图", "key-media-0001", [asset["id"]])
    assert first["turn"]["status"] == "completed"
    # 第二轮：图片进入历史窗口，应带 detail=low。
    _send(client, conversation["id"], "那文件呢", "key-media-0002")

    conn = connect(settings.db_path)
    try:
        turn_ids = [
            row["id"] for row in conn.execute(
                "SELECT id FROM daily_turns WHERE conversation_id=? ORDER BY seq",
                (conversation["id"],),
            ).fetchall()
        ]
        state = daily_distillation.pending_state(conn, conversation["id"], 40)
        undistilled = state["undistilled"]
        history, _, _ = daily_context.build_history(
            conn, settings, persona["id"], undistilled, current_turn_id=turn_ids[-1])
    finally:
        conn.close()

    user_rows = [m for m in history if m["role"] == "user"]
    assert isinstance(user_rows[0]["content"], list), "带图历史消息必须是块数组"
    types = [b["type"] for b in user_rows[0]["content"]]
    assert types[0] == "text" and "image_url" in types
    image_block = next(
        b for b in user_rows[0]["content"] if b["type"] == "image_url")
    assert image_block["image_url"]["detail"] == "low", "历史回合图片必须压缩口径"
    assert image_block["image_url"]["url"].startswith("data:image/png;base64,")
    # 纯文字第二轮保持字符串 content。
    assert isinstance(user_rows[1]["content"], str)


def test_missing_original_fails_loudly(client, settings, monkeypatch):
    """图片加载失败不静默降级：原件缺失直接报错（方案 §4/§8）。"""
    persona = _persona(client)
    conversation = _conversation(client, persona["id"])
    _configure_primary_model(client)
    _patch_model(monkeypatch)

    asset = _upload(client, persona["id"], conversation["id"]).json()["asset"]
    _send(client, conversation["id"], "帮我看这张图", "key-media-0011", [asset["id"]])
    _send(client, conversation["id"], "第二轮", "key-media-0012")

    import os

    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            "SELECT storage_relpath FROM daily_assets WHERE id=?", (asset["id"],)
        ).fetchone()
        state = daily_distillation.pending_state(conn, conversation["id"], 40)
        turn_ids = [item["turn_id"] for item in state["undistilled"]]
        # 原件删除后重建必须明确报错，不静默降级成路径文本。
        os.remove(settings.daily_media_dir / row["storage_relpath"])
        with pytest.raises(Exception, match="原件缺失"):
            daily_context.build_history(
                conn, settings, persona["id"], state["undistilled"],
                current_turn_id=turn_ids[-1],
            )
    finally:
        conn.close()


# ── 生成图登记与媒体背景消息 ──────────────────────────────────────


def test_register_generated_asset_validates_and_dedupes(client, settings):
    persona = _persona(client)
    conversation = _conversation(client, persona["id"])

    response = client.post(
        f"/api/daily/conversations/{conversation['id']}/generated-assets"
        f"?persona_id={persona['id']}",
        json={"data_base64": base64.b64encode(_png_bytes()).decode()},
    )
    assert response.status_code == 201, response.text
    asset = response.json()["asset"]
    assert asset["origin"] == "model_generated"
    assert asset["extraction_status"] == "pending"

    # 非图片字节明确拒绝。
    bad = client.post(
        f"/api/daily/conversations/{conversation['id']}/generated-assets"
        f"?persona_id={persona['id']}",
        json={"data_base64": base64.b64encode(b"not an image").decode()},
    )
    assert bad.status_code == 422 or bad.status_code == 400

    # 同内容幂等。
    again = client.post(
        f"/api/daily/conversations/{conversation['id']}/generated-assets"
        f"?persona_id={persona['id']}",
        json={"data_base64": base64.b64encode(_png_bytes()).decode()},
    )
    assert again.json()["asset"]["id"] == asset["id"]


def test_generated_image_media_background_message(client, settings, monkeypatch):
    """助手回合生成图 → 紧随 assistant 的媒体背景消息，注明来源。"""
    persona = _persona(client)
    conversation = _conversation(client, persona["id"])
    _configure_primary_model(client)
    _patch_model(monkeypatch)

    first = _send(client, conversation["id"], "画一张猫", "key-media-0021")
    # 模拟生成链路：登记生成图并绑定到该回合的助手消息。
    asset = daily_assets.register_generated_asset(
        settings, persona["id"], conversation["id"], data=_png_bytes())
    turn_id = first["turn"]["id"]
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            assistant_row = conn.execute(
                "SELECT id FROM daily_messages WHERE conversation_id=? AND role='assistant' "
                "ORDER BY created_at DESC LIMIT 1", (conversation["id"],),
            ).fetchone()
            conn.execute(
                "INSERT INTO daily_message_assets (id, turn_id, source_message_id, "
                "assistant_message_id, asset_id, purpose, ordinal, created_at) "
                "VALUES (?,?,?,?,?,'generated_output',0,datetime('now'))",
                ("ma-bg-1", turn_id, None, assistant_row["id"], asset["id"]),
            )
    finally:
        conn.close()
    _send(client, conversation["id"], "谢谢", "key-media-0022")

    conn = connect(settings.db_path)
    try:
        state = daily_distillation.pending_state(conn, conversation["id"], 40)
        history, _, _ = daily_context.build_history(
            conn, settings, persona["id"], state["undistilled"],
            current_turn_id=state["undistilled"][-1]["turn_id"],
        )
    finally:
        conn.close()
    roles = [m["role"] for m in history]
    # assistant 回复之后紧跟一条 user 角色的媒体背景消息。
    bg_index = roles.index("assistant") + 1
    assert bg_index < len(history) and history[bg_index]["role"] == "user"
    blocks = history[bg_index]["content"]
    assert blocks[0]["type"] == "text"
    assert "生成图片" in blocks[0]["text"] and "不是用户新上传" in blocks[0]["text"]
    assert any(b["type"] == "image_url" for b in blocks)


# ── 视觉描述提取 ─────────────────────────────────────────────────


def test_extract_description_idempotent_and_failed_path(client, settings, monkeypatch):
    persona = _persona(client)
    conversation = _conversation(client, persona["id"])
    _configure_primary_model(client)
    asset = _upload(client, persona["id"], conversation["id"]).json()["asset"]

    calls: list[list] = []

    def fake_vision(profile, messages, tools=None):
        calls.append(messages)
        assert any(
            b.get("type") == "image_url"
            for m in messages for b in (m.get("content") or [])
            if isinstance(b, dict)
        ), "描述提取必须真实携带图片块"
        return {"content": "一张纯色 PNG 测试图。", "tool_calls": []}

    conn = connect(settings.db_path)
    try:
        row = dict(conn.execute(
            "SELECT * FROM daily_assets WHERE id=?", (asset["id"],),
        ).fetchone())
    finally:
        conn.close()
    description = daily_assets.extract_image_description(settings, row, fake_vision)
    assert description == "一张纯色 PNG 测试图。"
    after = daily_assets.get_asset(settings, persona["id"], asset["id"])
    assert after["extraction_status"] == "ready"
    assert after["extraction_version"] == daily_assets.DESCRIPTION_EXTRACTION_VERSION

    # 幂等：ready 直接复用，不再调模型。
    daily_assets.extract_image_description(settings, after, fake_vision)
    assert len(calls) == 1


def _relpath(settings: Settings, asset_id: str) -> str:
    conn = connect(settings.db_path)
    try:
        return conn.execute(
            "SELECT storage_relpath FROM daily_assets WHERE id=?", (asset_id,),
        ).fetchone()["storage_relpath"]
    finally:
        conn.close()


# ── 媒体预算（§12） ──────────────────────────────────────────────


def test_media_bytes_are_not_counted_as_text_chars():
    """data URI 本体不计文本字符；按估算字符折算 + 原始字节单独核账。"""
    uri = "data:image/png;base64," + base64.b64encode(b"x" * 3000).decode()
    messages = [
        {"role": "user", "content": [
            {"type": "text", "text": "看这张图"},
            {"type": "image_url", "image_url": {"url": uri}},
        ]},
    ]
    from app.services.daily_chat_context import _media_bytes, _media_image_count, _payload_tokens

    chars = _payload_tokens(messages, None)
    assert 1024 < chars < 1500, f"URI 本体被计入文本字符：{chars}"
    assert _media_image_count(messages) == 1
    assert 2000 <= _media_bytes(messages) <= 4000  # base64→原始字节的上界估算


def test_media_request_budget_enforced(settings):
    """媒体字节超限明确 413；文本口径含每图估算字符。"""
    import dataclasses

    from app.errors import AevoraError
    from app.services.daily_chat_context import _assert_payload_within_budget

    uri = "data:image/png;base64," + base64.b64encode(b"y" * (35 * 1024 * 1024)).decode()
    messages = [
        {"role": "user", "content": [
            {"type": "text", "text": "图"},
            {"type": "image_url", "image_url": {"url": uri}},
        ]},
    ]
    settings = dataclasses.replace(
        settings, daily_media_max_request_bytes=10 * 1024 * 1024)
    profile = {"max_input_tokens": 1_000_000}
    with pytest.raises(AevoraError) as excinfo:
        _assert_payload_within_budget(
            profile, messages, None, phase="first", settings=settings)
    assert "媒体上限" in str(excinfo.value)


def _media_settings(*, request_bytes: int) -> Settings:
    """测试专用的最小 Settings 替身：只带媒体预算字段。"""
    settings = object.__new__(Settings)
    settings.daily_media_max_request_bytes = request_bytes
    settings.daily_media_image_estimated_tokens = 1024
    return settings


# ── 蒸馏媒体管线 ─────────────────────────────────────────────────


def test_distillation_freezes_assets_and_sends_media_notes(client, settings, monkeypatch):
    """带图批次：冻结引用含 asset_id/sha256；蒸馏请求捕获 media_notes。"""
    persona = _persona(client)
    # 手动整理模式：manual intent 才能取到全部未整理消息（retain 模式
    # 的 pending 只算超出保留端的部分）。
    conversation = client.post(
        "/api/daily/conversations",
        json={"persona_id": persona["id"], "distill_mode": "manual"},
    ).json()
    _configure_primary_model(client)
    _patch_model(monkeypatch)

    asset = _upload(client, persona["id"], conversation["id"]).json()["asset"]
    _send(client, conversation["id"], "看图说话", "key-media-0031", [asset["id"]])
    from test_daily_phase3 import _conn_first_turn, _seed_tool_records
    _seed_tool_records(settings, _conn_first_turn(settings, conversation["id"]), count=1, content_chars=2000)

    # 先把描述置 ready（模拟此前提取成功：状态、版本、路径与描述文件齐全）。
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "UPDATE daily_assets SET extraction_status='ready', extraction_version=?, "
                "extracted_relpath=? WHERE id=?",
                (daily_assets.DESCRIPTION_EXTRACTION_VERSION,
                 f"descriptions/{asset['id']}.txt", asset["id"]),
            )
    finally:
        conn.close()
    desc_path = settings.daily_media_dir / "descriptions"
    desc_path.mkdir(parents=True, exist_ok=True)
    (desc_path / f"{asset['id']}.txt").write_text("一张测试图片。", encoding="utf-8")

    captured: dict = {}

    def fake_distill_model(profile, messages, tools=None):
        captured["payload"] = messages[-1]["content"]
        assert profile["model"] == "test-media-memory-processing"
        frozen = json.loads(captured["payload"])["messages"]
        return {"content": json.dumps({"items": [{
            "domain": "life", "content": "我看过了一张测试图片。",
            "sources": [{"kind": item["role"], "message_id": item["message_id"]}
                        for item in frozen],
        }]}), "tool_calls": []}

    monkeypatch.setattr(daily_distillation, "get_chat_profile",
                        lambda settings, role="memory_processing": {"model": "test-media-memory-processing", "max_input_tokens": 50000})
    outcome = daily_distillation.run_distillation(
        settings, conversation["id"], request_model=fake_distill_model, intent="manual")
    assert outcome["status"] == "succeeded", outcome

    payload = json.loads(captured["payload"])
    assert set(payload) == {"messages", "media_notes", "timezone"}
    assert payload["timezone"] == settings.owner_timezone
    assert all(message["message_id"] and message["created_at"] and message["local_time"]
               for message in payload["messages"])
    notes = payload.get("media_notes", {}).get("notes") or []
    assert notes and notes[0]["asset_id"] == asset["id"]
    assert notes[0]["description"] == "一张测试图片。"

    # 冻结 scope_json 含 assets 引用。
    conn = connect(settings.db_path)
    try:
        scope = json.loads(conn.execute(
            "SELECT scope_json FROM daily_distillations WHERE id=?",
            (outcome["batch_id"],),
        ).fetchone()["scope_json"])
    finally:
        conn.close()
    binding, = scope["assets"]
    assert binding["binding_id"] and binding["asset_id"] == asset["id"] and binding["sha256"] == asset["sha256"]
    assert notes[0]["sender"] == "user" and notes[0]["message_id"] == scope["messages"][0]["message_id"]
    assert scope["assets"][0]["sha256"]
