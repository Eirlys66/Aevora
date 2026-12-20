"""A7: Daily-chat studio share card availability, unpublish invalidation & tool guardrails."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import pytest

from app.errors import Conflict, Forbidden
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


def test_share_card_lifecycle_from_published_to_unpublished(client, settings):
    p1 = client.post("/api/daily/personas", json={"label": "阿青分享"}).json()["id"]
    p2 = client.post("/api/daily/personas", json={"label": "其他人格"}).json()["id"]

    available = daily_builtin_tools.catalog(daily_tool_definitions.MEMORY_TOOLS)
    names = {t["function"]["name"] for t in daily_builtin_tools.describe(available, "studio")["tools"]}
    assert "share_creation" in names

    c = studio_creations.create_creation(settings, p1, title="雪夜站台", summary="冬日互动景")
    cid = c["id"]
    ws_dir = studio_creations.creation_workspace_dir(p1, cid)
    (ws_dir / "index.html").write_text("<!doctype html><html><body><h1>雪夜站台</h1></body></html>", encoding="utf-8")

    ctx_p1 = SimpleNamespace(settings=settings, persona_id=p1, conversation_id="c1", turn_id="t1")
    ctx_p2 = SimpleNamespace(settings=settings, persona_id=p2, conversation_id="c2", turn_id="t2")
    handler = daily_tool_dispatch._select_handler("share_creation")

    # Unpublished creation cannot be shared
    with pytest.raises(Conflict):
        handler(ctx_p1, "share_creation", {"creation_id": cid})
    assert client.get(f"/api/studio/cards/{cid}").json()["available"] is False

    # Preview -> review accepted -> publish
    prev = client.post(f"/api/studio/creations/{cid}/preview", json={"persona_id": p1}).json()
    assert prev["check_status"] == "passed"
    vid = prev["version_id"]
    assert client.post(f"/api/studio/creations/{cid}/review", json={"version_id": vid, "decision": "accepted", "persona_id": p1}).status_code == 200
    assert client.post(f"/api/studio/creations/{cid}/visibility", json={"action": "publish", "version_id": vid, "persona_id": p1, "actor": "persona"}).status_code == 200

    # Cross-persona share rejected
    with pytest.raises(Forbidden):
        handler(ctx_p2, "share_creation", {"creation_id": cid})

    # Owner persona gets share token & live card is available
    shared = handler(ctx_p1, "share_creation", {"creation_id": cid})
    assert shared["card_token"] == f"[[studio-card:{cid}]]"
    card_ok = client.get(f"/api/studio/cards/{cid}").json()
    assert card_ok["available"] is True and card_ok["title"] == "雪夜站台"

    # Unpublish -> share card IMMEDIATELY reports unavailable!
    assert client.post(f"/api/studio/creations/{cid}/visibility", json={"action": "unpublish", "persona_id": p1, "actor": "owner"}).status_code == 200
    card_gone = client.get(f"/api/studio/cards/{cid}").json()
    assert card_gone["available"] is False
