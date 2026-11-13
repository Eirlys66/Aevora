"""日常区附件资源：上传、消息绑定、幂等、相册与 attempt 行（schema v116）。"""

from __future__ import annotations

import io

from app.db import connect
from app.services import daily as daily_svc


def _persona(client, label: str = "附件人格"):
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


def _patch_model(monkeypatch, replies: list[str] | None = None):
    """固定模型回复；replies 依次出栈，耗尽后用最后一个。"""
    queue = list(replies or ["回复"])

    def fake_model(profile, messages, tools=None):
        return {"content": queue.pop(0) if len(queue) > 1 else queue[0], "tool_calls": []}

    monkeypatch.setattr(daily_svc, "_request_model", fake_model)


def _png_bytes() -> bytes:
    return b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def _upload(client, persona_id: str, conversation_id: str, *, kind="image",
            name="cat.png", data: bytes | None = None, mime="image/png"):
    return client.post(
        f"/api/daily/conversations/{conversation_id}/assets",
        data={"persona_id": persona_id, "kind": kind},
        files={"file": (name, io.BytesIO(data or _png_bytes()), mime)},
    )


def test_upload_image_send_turn_and_rebuild(client, settings, monkeypatch):
    persona = _persona(client)
    conversation = _conversation(client, persona["id"])
    _configure_primary_model(client)
    _patch_model(monkeypatch)

    upload = _upload(client, persona["id"], conversation["id"])
    assert upload.status_code == 201, upload.text
    asset = upload.json()["asset"]
    assert asset["kind"] == "image"
    assert asset["mime_type"] == "image/png"
    assert asset["status"] == "ready"
    assert asset["extraction_status"] == "pending"  # 图片待视觉描述
    assert "storage_relpath" not in asset  # 相对路径不外泄

    turn = client.post(
        f"/api/daily/conversations/{conversation['id']}/turns",
        json={"content": "看看这张图", "idempotency_key": "asset-turn-0000001",
              "asset_ids": [asset["id"]]},
    )
    assert turn.status_code == 200, turn.text
    messages = turn.json()["messages"]
    user_assets = [a for m in messages if m["role"] == "user" for a in m.get("assets", [])]
    assert [a["asset_id"] for a in user_assets] == [asset["id"]]
    assert user_assets[0]["kind"] == "image"

    conn = connect(settings.db_path)
    try:
        attempts = conn.execute(
            "SELECT attempt_no,status FROM daily_turn_attempts WHERE turn_id=? ORDER BY attempt_no",
            (turn.json()["turn"]["id"],),
        ).fetchall()
        bindings = conn.execute(
            "SELECT purpose,source_message_id,assistant_message_id FROM daily_message_assets WHERE turn_id=?",
            (turn.json()["turn"]["id"],),
        ).fetchall()
    finally:
        conn.close()
    assert [(r["attempt_no"], r["status"]) for r in attempts] == [(1, "completed")]
    assert bindings[0]["purpose"] == "user_attachment"
    assert bindings[0]["source_message_id"] is not None
    assert bindings[0]["assistant_message_id"] is None


def test_upload_kind_image_rejects_non_image_bytes(client, persona=None):
    client_ = client
    persona_ = client_.post(
        "/api/daily/personas", json={"label": "拒绝人格", "ai_persona": "准确"},
    ).json()
    conversation = _conversation(client_, persona_["id"])
    upload = _upload(client_, persona_["id"], conversation["id"],
                     data=b"plain text, not an image")
    assert upload.status_code == 422
    assert "不支持的图片格式" in upload.json()["error"]["message"]


def test_idempotent_upload_returns_same_asset(client, settings):
    persona = _persona(client, "幂等人格")
    conversation = _conversation(client, persona["id"])
    first = _upload(client, persona["id"], conversation["id"])
    second = _upload(client, persona["id"], conversation["id"])
    assert first.status_code == 201 and second.status_code == 201
    assert first.json()["asset"]["id"] == second.json()["asset"]["id"]

    # 磁盘上只有一份原件。
    media = settings.daily_media_dir
    files = [p for p in media.rglob("*") if p.is_file()]
    assert len(files) == 1


def test_cross_conversation_asset_rejected(client, monkeypatch):
    persona = _persona(client, "越权人格")
    conversation_a = _conversation(client, persona["id"])
    conversation_b = _conversation(client, persona["id"])
    _configure_primary_model(client)
    _patch_model(monkeypatch)

    asset = _upload(client, persona["id"], conversation_a["id"]).json()["asset"]
    denied = client.post(
        f"/api/daily/conversations/{conversation_b['id']}/turns",
        json={"content": "借来用用", "idempotency_key": "asset-turn-0000002",
              "asset_ids": [asset["id"]]},
    )
    assert denied.status_code == 422
    assert "其他会话" in denied.json()["error"]["message"]


def test_album_excludes_unsent_staging(client, settings, monkeypatch):
    persona = _persona(client, "相册人格")
    conversation = _conversation(client, persona["id"])
    asset = _upload(client, persona["id"], conversation["id"]).json()["asset"]

    empty = client.get(
        f"/api/daily/personas/{persona['id']}/album?conversation_id={conversation['id']}"
    )
    assert empty.status_code == 200
    assert empty.json()["items"] == []  # 未发送 staging 不进相册

    _configure_primary_model(client)
    from app.services import daily as daily_svc
    def _fake(profile, messages, tools=None):
        return {"content": "好", "tool_calls": []}
    monkeypatch.setattr(daily_svc, "_request_model", _fake)
    sent = client.post(
        f"/api/daily/conversations/{conversation['id']}/turns",
        json={"content": "", "idempotency_key": "asset-turn-0000003",
              "asset_ids": [asset["id"]]},
    )
    assert sent.status_code == 200, sent.text

    album = client.get(
        f"/api/daily/personas/{persona['id']}/album?conversation_id={conversation['id']}"
    )
    assert [row["id"] for row in album.json()["items"]] == [asset["id"]]


def test_attachment_only_message_and_empty_rejection(client, monkeypatch):
    persona = _persona(client, "纯附件人格")
    conversation = _conversation(client, persona["id"])
    _configure_primary_model(client)
    _patch_model(monkeypatch)

    blank = client.post(
        f"/api/daily/conversations/{conversation['id']}/turns",
        json={"content": "", "idempotency_key": "asset-turn-0000004"},
    )
    assert blank.status_code == 422

    asset = _upload(client, persona["id"], conversation["id"]).json()["asset"]
    only_asset = client.post(
        f"/api/daily/conversations/{conversation['id']}/turns",
        json={"content": "", "idempotency_key": "asset-turn-0000005",
              "asset_ids": [asset["id"]]},
    )
    assert only_asset.status_code == 200, only_asset.text


def test_retry_creates_second_attempt(client, settings, monkeypatch):
    persona = _persona(client, "重试人格")
    conversation = _conversation(client, persona["id"])
    _configure_primary_model(client)

    calls = {"n": 0}

    def flaky_model(*_args, **_kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("第一次炸")
        return {"content": "第二次好了", "tool_calls": []}

    monkeypatch.setattr(daily_svc, "_request_model", flaky_model)
    payload = {"content": "会失败的轮次", "idempotency_key": "asset-turn-0000006"}
    first = client.post(
        f"/api/daily/conversations/{conversation['id']}/turns", json=payload,
    )
    assert first.status_code in (500, 502, 503)

    retry = client.post(
        f"/api/daily/conversations/{conversation['id']}/turns", json=payload,
    )
    assert retry.status_code == 200, retry.text

    conn = connect(settings.db_path)
    try:
        attempts = conn.execute(
            "SELECT attempt_no,status,error_code FROM daily_turn_attempts WHERE turn_id=? ORDER BY attempt_no",
            (retry.json()["turn"]["id"],),
        ).fetchall()
    finally:
        conn.close()
    assert [r["attempt_no"] for r in attempts] == [1, 2]
    assert attempts[0]["status"] == "failed"
    assert attempts[1]["status"] == "completed"


def test_old_pure_text_idempotency_unchanged(client, monkeypatch):
    """旧纯文字请求的幂等语义保持：同键同内容重放返回原结果。"""
    persona = _persona(client, "兼容人格")
    conversation = _conversation(client, persona["id"])
    _configure_primary_model(client)
    _patch_model(monkeypatch, replies=["第一条回复", "第二条回复"])

    payload = {"content": "纯文字消息", "idempotency_key": "asset-turn-0000007"}
    first = client.post(
        f"/api/daily/conversations/{conversation['id']}/turns", json=payload,
    )
    assert first.status_code == 200
    replay = client.post(
        f"/api/daily/conversations/{conversation['id']}/turns", json=payload,
    )
    assert replay.status_code == 200
    assert replay.json()["turn"]["id"] == first.json()["turn"]["id"]
    assert replay.json()["messages"][0]["content"] == "纯文字消息"

    conflict = client.post(
        f"/api/daily/conversations/{conversation['id']}/turns",
        json={"content": "换了内容", "idempotency_key": "asset-turn-0000007"},
    )
    assert conflict.status_code == 409


# ── 缩略图（批五）：Pillow 生成 + 损坏降级原件 ────────────────────────


def test_thumbnail_degrades_to_original_on_undecodable_image(client, settings):
    """假 PNG（magic 对但字节不可解码）：缩略图端点降级返回原件，不 500。"""
    persona = _persona(client, "缩略图降级")
    conversation = _conversation(client, persona["id"])
    upload = _upload(client, persona["id"], conversation["id"])
    assert upload.status_code == 201, upload.text
    asset = upload.json()["asset"]

    response = client.get(
        f"/api/daily/assets/{asset['id']}/thumbnail?persona_id={persona['id']}")
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "image/png"
    assert response.content == _png_bytes()  # 降级 = 原件原字节
    # 失败不留下半个缓存文件
    assert not (settings.daily_media_dir / "thumbs" / f"{asset['id']}.jpg").exists()


def test_thumbnail_generates_and_caches_jpeg(client, settings):
    """真 PNG：生成 JPEG 缩略图并缓存；重复请求命中缓存；非图片 404。"""
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (100, 80), color=(200, 30, 30)).save(buffer, "PNG")
    real_png = buffer.getvalue()

    persona = _persona(client, "缩略图生成")
    conversation = _conversation(client, persona["id"])
    upload = _upload(client, persona["id"], conversation["id"], data=real_png)
    assert upload.status_code == 201, upload.text
    asset = upload.json()["asset"]

    response = client.get(
        f"/api/daily/assets/{asset['id']}/thumbnail?persona_id={persona['id']}")
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "image/jpeg"
    thumb_path = settings.daily_media_dir / "thumbs" / f"{asset['id']}.jpg"
    assert thumb_path.is_file()

    # 幂等缓存：再请求一次仍 200，且没有生成额外文件
    again = client.get(
        f"/api/daily/assets/{asset['id']}/thumbnail?persona_id={persona['id']}")
    assert again.status_code == 200, again.text
    assert again.headers["content-type"] == "image/jpeg"

    # 非图片资源没有缩略图
    file_upload = _upload(client, persona["id"], conversation["id"], kind="file",
                          name="note.txt", data="纯文本".encode("utf-8"), mime="text/plain")
    assert file_upload.status_code == 201, file_upload.text
    missing = client.get(
        f"/api/daily/assets/{file_upload.json()['asset']['id']}/thumbnail"
        f"?persona_id={persona['id']}")
    assert missing.status_code == 404, missing.text


def test_album_source_location_and_generated_origin(client, settings, monkeypatch):
    """相册验收（方案 §15）：来源定位字段、origin 筛选、生成图归属。"""
    import base64

    persona = _persona(client, "相册来源人格")
    conversation = _conversation(client, persona["id"])
    _configure_primary_model(client)
    _patch_model(monkeypatch)

    upload = _upload(client, persona["id"], conversation["id"])
    asset = upload.json()["asset"]
    sent = client.post(
        f"/api/daily/conversations/{conversation['id']}/turns",
        json={"content": "发张图", "idempotency_key": "album-turn-0000001",
              "asset_ids": [asset["id"]]},
    )
    assert sent.status_code == 200, sent.text
    user_messages = [m for m in sent.json()["messages"] if m["role"] == "user"]
    user_message = user_messages[-1]

    album = client.get(f"/api/daily/personas/{persona['id']}/album").json()
    assert [row["id"] for row in album["items"]] == [asset["id"]]
    row = album["items"][0]
    assert row["origin"] == "user_upload"
    assert row["source_message_id"] == user_message["id"]
    assert row["turn_id"] == user_message["turn_id"]

    # origin 筛选
    only_upload = client.get(
        f"/api/daily/personas/{persona['id']}/album?origin=user_upload").json()
    assert [r["id"] for r in only_upload["items"]] == [asset["id"]]
    only_generated = client.get(
        f"/api/daily/personas/{persona['id']}/album?origin=model_generated").json()
    assert only_generated["items"] == []

    # 生成图：登记（未绑定）不进相册；绑定助手消息后归属正确
    # 字节必须与上传图不同：同会话同内容幂等会撞回 user_upload 既有资源
    gen_png = _png_bytes()[:-1] + b""
    gen = client.post(
        f"/api/daily/conversations/{conversation['id']}/generated-assets"
        f"?persona_id={persona['id']}",
        json={"data_base64": base64.b64encode(gen_png).decode("ascii"),
              "mime_type": "image/png"},
    )
    assert gen.status_code == 201, gen.text
    gen_asset = gen.json()["asset"]
    assert gen_asset["origin"] == "model_generated"

    still_hidden = client.get(
        f"/api/daily/personas/{persona['id']}/album?origin=model_generated").json()
    assert still_hidden["items"] == []  # 未完成归属（未绑消息）不进相册

    from app.db import connect
    assistant_message = [m for m in sent.json()["messages"] if m["role"] == "assistant"][-1]
    conn = connect(settings.db_path)
    try:
        with conn:
            conn.execute(
                "INSERT INTO daily_message_assets (id, turn_id, source_message_id, "
                "assistant_message_id, asset_id, ordinal, purpose, created_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                ("masset-albumfixture1", assistant_message["turn_id"], None,
                 assistant_message["id"], gen_asset["id"], 0, "generated_output",
                 "2026-11-08T00:00:00+00:00"),
            )
    finally:
        conn.close()

    generated_rows = client.get(
        f"/api/daily/personas/{persona['id']}/album?origin=model_generated").json()["items"]
    assert [r["id"] for r in generated_rows] == [gen_asset["id"]]
    assert generated_rows[0]["assistant_message_id"] == assistant_message["id"]
    assert generated_rows[0]["turn_id"] == assistant_message["turn_id"]
