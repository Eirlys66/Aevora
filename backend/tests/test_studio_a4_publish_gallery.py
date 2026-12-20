"""A4: Full no-Codex self-creation -> preview -> review -> publish -> gallery ->
broken v2 protection -> rollback -> immediate unpublish revocation -> builtin tools.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import pytest

from app.db import connect
from app.errors import Forbidden
from app.services import (
    daily_builtin_tools,
    daily_executor,
    daily_tool_definitions,
    daily_tool_dispatch,
    studio_creations,
)


@pytest.fixture(autouse=True)
def _isolated_exec_root(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(daily_executor, "ENV_ROOT", tmp_path / "aevora-env")


def _make_persona(client, label: str) -> str:
    resp = client.post("/api/daily/personas", json={"label": label})
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def test_full_self_creation_to_gallery_rollback_and_immediate_unpublish(client, settings):
    p1 = _make_persona(client, "阿青自制")
    conv = client.post("/api/daily/conversations", json={"persona_id": p1}).json()

    created = client.post(
        "/api/studio/creations",
        json={"persona_id": p1, "title": "雨夜车站", "summary": "纯自制静态网页", "kind": "interactive"},
    ).json()
    cid = created["id"]
    ws_dir = studio_creations.creation_workspace_dir(p1, cid)
    (ws_dir / "style.css").write_text("body{background:#111;color:#eee;}", encoding="utf-8")
    (ws_dir / "index.html").write_text(
        "<!doctype html><html><head><link rel='stylesheet' href='style.css'><title>v1</title></head>"
        "<body><h1>雨夜车站 v1</h1></body></html>",
        encoding="utf-8",
    )

    # 1. Preview v1 -> check passes
    p_v1 = client.post(f"/api/studio/creations/{cid}/preview", json={"persona_id": p1}).json()
    assert p_v1["check_status"] == "passed", p_v1
    v1_id = p_v1["version_id"]

    # 2. Auto-check CANNOT substitute for persona acceptance
    pub_before_review = client.post(
        f"/api/studio/creations/{cid}/visibility",
        json={"action": "publish", "version_id": v1_id, "persona_id": p1, "actor": "persona"},
    )
    assert pub_before_review.status_code == 409

    # 3. Review accepted -> publish succeeds atomically
    rev1 = client.post(
        f"/api/studio/creations/{cid}/review",
        json={"version_id": v1_id, "decision": "accepted", "note": "站台灯光很满意", "persona_id": p1},
    )
    assert rev1.status_code == 200 and rev1.json()["review_status"] == "accepted"

    pub1 = client.post(
        f"/api/studio/creations/{cid}/visibility",
        json={"action": "publish", "version_id": v1_id, "persona_id": p1, "actor": "persona"},
    )
    assert pub1.status_code == 200 and pub1.json()["published_version_id"] == v1_id

    # Publishing itself MUST NOT auto-send any daily chat message!
    conn = connect(settings.db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM daily_messages WHERE conversation_id=?", (conv["id"],)).fetchone()[0] == 0
    finally:
        conn.close()

    # 4. Appears in private gallery & sandbox ticket serves HTML + relative CSS with strict CSP
    gal = client.get("/api/studio/gallery", params={"persona_id": p1, "kind": "interactive"}).json()
    assert gal["total"] == 1 and gal["items"][0]["published_version_id"] == v1_id

    t1 = client.post(f"/api/studio/gallery/{cid}/view-ticket").json()
    html_res = client.get(t1["url"])
    assert html_res.status_code == 200
    assert "雨夜车站 v1" in html_res.text
    assert "connect-src 'none'" in html_res.headers.get("content-security-policy", "")
    assert html_res.headers.get("x-content-type-options") == "nosniff"
    css_res = client.get(f"/studio-sandbox/{t1['ticket']}/style.css")
    assert css_res.status_code == 200 and "#111" in css_res.text

    # 5. Broken v2 fails check & cannot be published; v1 remains published & intact!
    (ws_dir / "index.html").write_text(
        "<!doctype html><html><body><img src='broken.png'></body></html>",
        encoding="utf-8",
    )
    p_v2 = client.post(f"/api/studio/creations/{cid}/preview", json={"persona_id": p1}).json()
    assert p_v2["check_status"] == "failed"
    v2_id = p_v2["version_id"]
    assert client.post(
        f"/api/studio/creations/{cid}/review",
        json={"version_id": v2_id, "decision": "accepted", "persona_id": p1},
    ).status_code == 200
    pub2 = client.post(
        f"/api/studio/creations/{cid}/visibility",
        json={"action": "publish", "version_id": v2_id, "persona_id": p1, "actor": "persona"},
    )
    assert pub2.status_code == 409
    assert client.get(t1["url"]).status_code == 200  # v1 unaffected!

    # 6. Good v3 published -> rollback to v1
    (ws_dir / "index.html").write_text("<!doctype html><html><body><h1>雪景 v3</h1></body></html>", encoding="utf-8")
    p_v3 = client.post(f"/api/studio/creations/{cid}/preview", json={"persona_id": p1}).json()
    assert p_v3["check_status"] == "passed"
    v3_id = p_v3["version_id"]
    assert client.post(f"/api/studio/creations/{cid}/review", json={"version_id": v3_id, "decision": "accepted", "persona_id": p1}).status_code == 200
    assert client.post(f"/api/studio/creations/{cid}/visibility", json={"action": "publish", "version_id": v3_id, "persona_id": p1, "actor": "persona"}).status_code == 200

    # Rollback to v1
    rb = client.post(f"/api/studio/creations/{cid}/visibility", json={"action": "rollback", "version_id": v1_id, "persona_id": p1, "actor": "owner"})
    assert rb.status_code == 200 and rb.json()["published_version_id"] == v1_id

    # 7. Unpublish immediately blocks even an active gallery ticket!
    unpub = client.post(
        f"/api/studio/creations/{cid}/visibility",
        json={"action": "unpublish", "persona_id": p1, "actor": "owner", "reason": "紧急撤下"},
    )
    assert unpub.status_code == 200 and unpub.json()["published_version_id"] is None
    assert client.get("/api/studio/gallery").json()["total"] == 0
    assert client.get(t1["url"]).status_code == 404


def test_a4_studio_builtin_tools_registered_and_persona_scoped(client, settings):
    p1 = _make_persona(client, "工具作者")
    p2 = _make_persona(client, "旁观者")

    available = daily_builtin_tools.catalog(daily_tool_definitions.MEMORY_TOOLS)
    names = {t["function"]["name"] for t in daily_builtin_tools.describe(available, "studio")["tools"]}
    assert {"review_creation", "set_creation_visibility", "archive_creation"} <= names

    created = studio_creations.create_creation(settings, p1, title="工具闭环作品")
    cid = created["id"]
    ws_dir = studio_creations.creation_workspace_dir(p1, cid)
    (ws_dir / "index.html").write_text("<!doctype html><html><body>ok</body></html>", encoding="utf-8")
    ver = studio_creations.create_snapshot(settings, cid, persona_id=p1)

    ctx_p1 = SimpleNamespace(settings=settings, persona_id=p1, conversation_id="c1", turn_id="t1")
    ctx_p2 = SimpleNamespace(settings=settings, persona_id=p2, conversation_id="c2", turn_id="t2")

    with pytest.raises(Forbidden):
        daily_tool_dispatch._select_handler("review_creation")(
            ctx_p2, "review_creation", {"creation_id": cid, "version_id": ver["id"], "decision": "accepted"}
        )

    reviewed = daily_tool_dispatch._select_handler("review_creation")(
        ctx_p1, "review_creation", {"creation_id": cid, "version_id": ver["id"], "decision": "rework", "note": "微调边距"}
    )
    assert reviewed["review_status"] == "rework"

    archived = daily_tool_dispatch._select_handler("archive_creation")(
        ctx_p1, "archive_creation", {"creation_id": cid, "lifecycle_status": "archived"}
    )
    assert archived["lifecycle_status"] == "archived"
