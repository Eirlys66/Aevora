"""批 6：工具包知识的提议/审核/发布，以及「真的进了请求」的验证。

这一批最容易自欺欺人的地方是「库里存了」当成「模型看到了」。所以测试分两层：

* 状态机层：谁能发布、发布要什么凭据、篡改与过期怎么拒；
* 注入层：`build_toolset` 产出的 guides 文本里到底有没有那条经验、`guide_parts`
  的指纹能不能和文本一一对上（回合事件就是靠它留痕的）。
"""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

import pytest

from app.errors import Conflict, InvalidRequest, NotFound
from app.services import daily_tool_knowledge as knowledge
from app.services import daily_executor, daily_toolset, tool_packages

PACKAGE = {
    "label": "论坛",
    "summary": "读写论坛帖子",
    "endpoint": "https://mcp.example.com",
    "token": "sekrit-token",
}

TOOL_READ = {"name": "read_board", "description": "读取棋盘与当前局面",
             "inputSchema": {"type": "object", "properties": {}}}


@pytest.fixture(autouse=True)
def _clean_tool_store(settings, tmp_path, monkeypatch):
    data_dir = settings.db_path.parent
    for path in [data_dir / "tool_secrets.json", data_dir / "tool_packages.json"]:
        path.unlink(missing_ok=True)
    for stale in data_dir.glob("tool_packages.json.imported-*"):
        stale.unlink()
    shutil.rmtree(data_dir / "tool_results", ignore_errors=True)
    root = tmp_path / "env-root"
    root.mkdir()
    monkeypatch.setattr(daily_executor, "ENV_ROOT", root)
    tool_packages._LEGACY_CHECKED = False
    yield
    tool_packages._LEGACY_CHECKED = False


def _fake_runner(monkeypatch):
    """假执行器：stdio 包登记时会真实探查目录，单测里换成固定响应。"""

    def fake(settings, env, manifest, body):
        requests = [
            json.loads(line)
            for line in body.splitlines() if line.strip()
        ]
        responses = []
        for item in requests:
            method, request_id = item.get("method"), item.get("id")
            if method == "initialize":
                responses.append({"jsonrpc": "2.0", "id": request_id,
                                  "result": {"protocolVersion": "2025-11-25",
                                             "capabilities": {}}})
            elif method == "tools/list":
                responses.append({"jsonrpc": "2.0", "id": request_id,
                                  "result": {"tools": [TOOL_READ]}})
        return {"ok": True, "exit_code": 0, "timed_out": False, "duration_ms": 5,
                "stdout": "\n".join(json.dumps(item) for item in responses), "stderr": ""}

    monkeypatch.setattr(daily_executor, "run_stdio", fake)


def _catalog(monkeypatch, tools):
    monkeypatch.setattr(tool_packages, "list_remote_tools",
                        lambda endpoint, token="": list(tools))


def _seed(client, settings, monkeypatch, *, label="论坛", tools=None, extra=None):
    _catalog(monkeypatch, tools or [TOOL_READ])
    persona = client.post(
        "/api/daily/personas", json={"label": f"{label}人格", "ai_persona": "准确"},
    ).json()
    package = tool_packages.add_package(
        settings, {**PACKAGE, "label": label, **(extra or {})})
    tool_packages.set_persona_package(
        settings, persona["id"], package["id"],
        enabled=True, fixed_injection=True, allowed_tools=[t["name"] for t in (tools or [TOOL_READ])],
    )
    return persona, package


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ── 1. 谁有资格发布 ──────────────────────────────────────────────


def test_ai_guide_can_only_be_proposed(client, settings, monkeypatch):
    _, package = _seed(client, settings, monkeypatch)

    guide = knowledge.propose_guide(
        settings, package["id"], "先看板块再发帖。", author="ai")

    assert guide["status"] == "proposed"
    assert guide["reviewed_by"] is None
    assert tool_packages._guide_body(
        tool_packages.connect(settings.db_path), package["id"]) == ""


def test_ai_cannot_force_publish(client, settings, monkeypatch):
    _, package = _seed(client, settings, monkeypatch)

    with pytest.raises(InvalidRequest):
        knowledge.propose_guide(
            settings, package["id"], "我自己发布一下。", author="ai", publish_now=True)


def test_user_guide_publishes_by_default(client, settings, monkeypatch):
    _, package = _seed(client, settings, monkeypatch)

    guide = knowledge.propose_guide(settings, package["id"], "先看板块再发帖。")

    assert guide["status"] == "published"
    assert guide["reviewed_by"] == "owner"


# ── 2. 发布必须指纹匹配 ──────────────────────────────────────────


def test_review_rejects_wrong_digest(client, settings, monkeypatch):
    _, package = _seed(client, settings, monkeypatch)
    guide = knowledge.propose_guide(settings, package["id"], "待审内容", author="ai")

    with pytest.raises(Conflict) as excinfo:
        knowledge.review_guide(
            settings, guide["id"], publish=True, actor="owner",
            expected_sha256=_sha("别的正文"))

    assert "变化" in str(excinfo.value)


def test_review_rejects_tampered_body(client, settings, monkeypatch):
    """审核后偷偷改正文：库里 body 与 body_sha256 对不上，必须拒。"""
    _, package = _seed(client, settings, monkeypatch)
    guide = knowledge.propose_guide(settings, package["id"], "原始内容", author="ai")

    conn = tool_packages.connect(settings.db_path)
    try:
        with conn:
            conn.execute(
                "UPDATE daily_tool_guides SET body=? WHERE id=?", ("被改过的内容", guide["id"]))
    finally:
        conn.close()

    with pytest.raises(Conflict) as excinfo:
        knowledge.review_guide(
            settings, guide["id"], publish=True, actor="owner",
            expected_sha256=_sha("原始内容"))

    assert "修改过" in str(excinfo.value)


def test_review_rejects_second_time(client, settings, monkeypatch):
    _, package = _seed(client, settings, monkeypatch)
    guide = knowledge.propose_guide(settings, package["id"], "内容", author="ai")
    knowledge.review_guide(
        settings, guide["id"], publish=True, actor="owner",
        expected_sha256=guide["body_sha256"])

    with pytest.raises(Conflict):
        knowledge.review_guide(
            settings, guide["id"], publish=True, actor="owner",
            expected_sha256=guide["body_sha256"])


def test_reject_retires_and_keeps_old_published(client, settings, monkeypatch):
    _, package = _seed(client, settings, monkeypatch)
    live = knowledge.propose_guide(settings, package["id"], "现行指南")
    candidate = knowledge.propose_guide(settings, package["id"], "想替换的版本", author="ai")

    knowledge.review_guide(
        settings, candidate["id"], publish=False, actor="owner",
        expected_sha256=candidate["body_sha256"])

    conn = tool_packages.connect(settings.db_path)
    try:
        body = tool_packages._guide_body(conn, package["id"])
    finally:
        conn.close()
    assert body == "现行指南"
    assert live["status"] == "published"


def test_new_publication_supersedes_previous(client, settings, monkeypatch):
    _, package = _seed(client, settings, monkeypatch)
    knowledge.propose_guide(settings, package["id"], "第一版")
    second = knowledge.propose_guide(settings, package["id"], "第二版")

    conn = tool_packages.connect(settings.db_path)
    try:
        body = tool_packages._guide_body(conn, package["id"])
        published = conn.execute(
            "SELECT COUNT(*) FROM daily_tool_guides"
            " WHERE package_id=? AND status='published'", (package["id"],)).fetchone()[0]
    finally:
        conn.close()

    assert body == "第二版"
    assert published == 1
    assert second["revision"] == 2


# ── 3. 经验：不进上下文就不算数 ──────────────────────────────────


def test_ai_experience_invisible_until_published(client, settings, monkeypatch):
    persona, package = _seed(client, settings, monkeypatch)
    note = knowledge.propose_experience(
        settings, package["id"], "发帖前先读置顶公告。", author="ai")

    before = daily_toolset.build_toolset(settings, persona["id"])
    assert "置顶公告" not in before.guides
    before_load = daily_toolset.describe_load(settings, persona["id"], package["id"])
    assert not any("置顶公告" in n["body"] for n in before_load["experience_notes"])

    knowledge.review_experience(
        settings, note["id"], publish=True, actor="owner",
        expected_sha256=note["body_sha256"])

    # Phase D1: 动态经验不再拼入系统提示词 guides，而是在工具查询结果中返回
    after = daily_toolset.build_toolset(settings, persona["id"])
    assert after.guides == before.guides
    after_load = daily_toolset.describe_load(settings, persona["id"], package["id"])
    assert any("置顶公告" in n["body"] for n in after_load["experience_notes"])


def test_experience_injection_is_capped(client, settings, monkeypatch):
    persona, package = _seed(client, settings, monkeypatch)
    for index in range(knowledge.MAX_EXPERIENCE_NOTES + 2):
        knowledge.propose_experience(
            settings, package["id"], f"经验条目{index}", publish_now=True)

    loaded = daily_toolset.describe_load(settings, persona["id"], package["id"])
    assert len(loaded["experience_notes"]) == knowledge.MAX_EXPERIENCE_NOTES


def test_experience_requires_existing_tool(client, settings, monkeypatch):
    _, package = _seed(client, settings, monkeypatch)

    with pytest.raises(NotFound):
        knowledge.propose_experience(
            settings, package["id"], "针对不存在的工具", tool_key="nope")


def test_experience_records_schema_digest(client, settings, monkeypatch):
    _, package = _seed(client, settings, monkeypatch)

    note = knowledge.propose_experience(
        settings, package["id"], "读棋盘前先确认轮到谁", tool_key="read_board",
        publish_now=True)

    assert note["applies_sha256"]
    assert len(note["applies_sha256"]) == 64


# ── 4. 注入证据：指纹与文本必须对得上 ────────────────────────────


def test_guide_parts_digest_matches_injected_text(client, settings, monkeypatch):
    persona, package = _seed(client, settings, monkeypatch)
    knowledge.propose_guide(settings, package["id"], "先看板块再发帖。")
    knowledge.propose_experience(settings, package["id"], "发帖前先读置顶。", publish_now=True)

    toolset = daily_toolset.build_toolset(settings, persona["id"])

    assert len(toolset.guide_parts) == 1
    part = toolset.guide_parts[0]
    assert part["package_id"] == package["id"]
    assert part["experiences"] == 0
    assert part["chars"] > 0
    # 事件里存的就是这个摘要；它能对上的前提是块内容与这里一致。
    block = toolset.guides
    assert _sha(block) == part["block_sha256"]


def test_injection_snapshot_only_counts_published(client, settings, monkeypatch):
    _, package = _seed(client, settings, monkeypatch)
    knowledge.propose_guide(settings, package["id"], "已发布指南")
    knowledge.propose_guide(settings, package["id"], "待审指南", author="ai")
    knowledge.propose_experience(settings, package["id"], "待审经验", author="ai")

    snapshot = knowledge.injection_snapshot(settings, package["id"])

    assert snapshot["guide_revision"] == 1
    assert snapshot["guide_chars"] == len("已发布指南")
    assert snapshot["experiences"] == []
    assert snapshot["total_chars"] == len("已发布指南")


# ── 5. 联合：不同类型包共存注入 ──────────────────────────────────


def test_stdio_and_remote_packages_inject_together(client, settings, monkeypatch):
    """批 5 的 stdio 包与远程包同在一份 guides 里，各段指纹独立可查。"""
    persona, _remote = _seed(client, settings, monkeypatch, label="论坛")

    _catalog(monkeypatch, [TOOL_READ])
    _fake_runner(monkeypatch)
    stdio_package = tool_packages.add_package(settings, {
        "label": "本地工具",
        "summary": "本机 stdio 工具包",
        "transport": "local_stdio",
        "command": "/usr/bin/python3",
        "args": ["/tmp/server.py"],
    })
    tool_packages.set_persona_package(
        settings, persona["id"], stdio_package["id"],
        enabled=True, fixed_injection=True, allowed_tools=["read_board"],
    )
    knowledge.propose_guide(settings, stdio_package["id"], "本地包的使用说明。")

    toolset = daily_toolset.build_toolset(settings, persona["id"])

    ids = {part["package_id"] for part in toolset.guide_parts}
    assert ids == {_remote["id"], stdio_package["id"]}
    assert "本地包的使用说明" in toolset.guides
    assert len({part["block_sha256"] for part in toolset.guide_parts}) == 2


def test_list_guides_excludes_retired_by_default(client, settings, monkeypatch):
    _, package = _seed(client, settings, monkeypatch)
    candidate = knowledge.propose_guide(settings, package["id"], "会被废弃", author="ai")
    knowledge.review_guide(
        settings, candidate["id"], publish=False, actor="owner",
        expected_sha256=candidate["body_sha256"])

    assert knowledge.list_guides(settings, package["id"]) == []
    assert len(knowledge.list_guides(settings, package["id"], include_all=True)) == 1
