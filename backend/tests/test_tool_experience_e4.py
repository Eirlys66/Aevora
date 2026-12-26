"""Batch E4 tests: management APIs (revise/rollback/retire/restore/publish-shared/unshare) & Starcore notifications."""
from __future__ import annotations

from app.db import connect, tx
from app.services import (
    daily_tool_experience_store as exp_store,
    notification_activity,
    notification_attention,
    tool_packages,
)
from test_daily_toolset_batch2 import TOOL_READ, TOOL_WRITE, _seed


def test_experience_management_apis_and_starcore_integration(client, settings, monkeypatch):
    persona, pkg = _seed(
        client, settings, monkeypatch,
        tools=[TOOL_READ, TOOL_WRITE],
        allowed=["read_board", "write_post"],
        fixed=False,
    )
    pid, pkg_id = persona["id"], pkg["id"]
    tool_packages.set_persona_package(
        settings, pid, pkg_id, enabled=True, fixed_injection=False, on_demand=True,
        allowed_tools=["read_board", "write_post"],
    )

    # 1. User creates personal experience via API
    r_create = client.post(f"/api/daily/tool-packages/{pkg_id}/experiences", json={
        "body": "发帖前先检查标题非空。",
        "tool_key": "write_post",
        "scope": "personal",
        "persona_id": pid,
        "author": "user",
        "publish_now": True,
    })
    assert r_create.status_code == 201, r_create.text
    exp = r_create.json()
    assert exp["scope"] == "personal" and exp["revision"] == 1

    # Normal personal experience appears in activity feed, NOT in unread attention
    att_before = notification_attention.collect_attention(settings)
    assert not any(it["source_type"] == "tool_experience" for it in att_before["items"])
    act_before = notification_activity.feed(settings, kind="tool_experience")
    assert any(it["source_id"] == exp["id"] for it in act_before["items"])

    target = next(it for it in act_before["items"] if it["source_id"] == exp["id"])
    notification_activity.mark_read(settings, [target["id"]])
    assert any(it["source_id"] == exp["id"] and it["read_at"]
               for it in notification_activity.feed(settings, kind="tool_experience")["items"])

    # 2. Revise -> Rollback -> Retire -> Restore
    r_rev = client.patch(f"/api/daily/tool-experiences/{exp['id']}", json={
        "body": "发帖前先检查标题和正文都非空。",
        "expected_revision": 1,
    })
    assert r_rev.status_code == 200 and r_rev.json()["revision"] == 2

    r_rb = client.post(f"/api/daily/tool-experiences/{exp['id']}/rollback", json={"expected_revision": 2})
    assert r_rb.status_code == 200 and r_rb.json()["body"] == "发帖前先检查标题非空。"

    r_ret = client.post(f"/api/daily/tool-experiences/{exp['id']}/retire", json={"reason": "测试停用"})
    assert r_ret.status_code == 200 and r_ret.json()["status"] == "retired"

    r_res = client.post(f"/api/daily/tool-experiences/{exp['id']}/restore")
    assert r_res.status_code == 200 and r_res.json()["status"] == "published"

    # 3. Publish shared from personal -> independent copy + unshare
    r_share = client.post(f"/api/daily/tool-experiences/{exp['id']}/publish-shared", json={
        "body": "共享规范：发帖必须提供标题。",
        "tool_key": "write_post",
    })
    assert r_share.status_code == 201
    shared = r_share.json()
    assert shared["scope"] == "shared" and shared["source_experience_id"] == exp["id"]

    r_unshare = client.post(f"/api/daily/tool-experiences/{shared['id']}/unshare", json={"reason": "撤销共享"})
    assert r_unshare.status_code == 200 and r_unshare.json()["status"] == "retired"

    # 4. AI suggests share -> creates proposed shared -> shows 1 unread Starcore attention card with deep-link target
    ai_exp = exp_store.save_experience(
        settings, pkg_id, "读取看板时无需额外参数。",
        scope="personal", persona_id=pid, tool_key="read_board",
        author_kind="ai", suggest_share=True,
    )
    assert ai_exp.get("share_proposal_id")
    att_prop = notification_attention.collect_attention(settings)
    prop_cards = [it for it in att_prop["items"] if it["id"].startswith(f"attention:tool_exp_proposal:{pkg_id}:")]
    assert len(prop_cards) == 1
    assert "section=experiences" in (prop_cards[0]["target"] or "")
    assert "exp_tab=proposed" in (prop_cards[0]["target"] or "")

    # 5. Stale experiences after tool upgrade -> merged into 1 Starcore attention card per package
    conn = connect(settings.db_path)
    with tx(conn):
        conn.execute(
            "UPDATE daily_tool_experiences SET applies_sha256='0000000000000000000000000000000000000000000000000000000000000000'"
            " WHERE package_id=? AND status='published' AND tool_id IS NOT NULL",
            (pkg_id,),
        )
    conn.close()
    att_stale = notification_attention.collect_attention(settings)
    stale_cards = [it for it in att_stale["items"] if it["id"].startswith(f"attention:tool_exp_stale:{pkg_id}:")]
    assert len(stale_cards) == 1
    assert stale_cards[0]["diagnostics"]["stale_count"] >= 2
    assert "exp_tab=inactive" in (stale_cards[0]["target"] or "")

    # 6. Detail endpoint returns clean record
    r_detail = client.get(f"/api/daily/tool-experiences/{exp['id']}")
    assert r_detail.status_code == 200 and r_detail.json()["id"] == exp["id"]
