"""Batch E1 tests: 100-tool compact pagination, exact JSON truncation, and experience isolation."""
from __future__ import annotations

import json

import pytest

from app.db import connect, tx
from app.services import (
    daily_external_tools,
    daily_personas,
    daily_tool_knowledge,
    daily_toolset,
    tool_packages,
)


def _seed_many(settings, monkeypatch, count: int, *, desc_extra: str = ""):
    persona = daily_personas.create_persona(settings, {"label": "阿青"})
    pid = persona["id"]
    raw_tools = [
        {
            "name": f"tool_{i:03d}",
            "title": f"工具 {i:03d}",
            "description": f"第 {i:03d} 个工具，用于测试大目录分页与预算控制。{desc_extra}",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "target": {"type": "string", "description": "目标标识"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                },
                "required": ["target"],
            },
        }
        for i in range(count)
    ]
    tools, _ = tool_packages._normalize_catalog(raw_tools)
    monkeypatch.setattr(tool_packages, "_load_catalog", lambda endpoint, token="": (tools, []))
    pkg = tool_packages.add_package(
        settings,
        {
            "label": "超大型百工具包",
            "summary": "包含 100 个工具的外部服务",
            "instructions": "请按分页浏览目录后再查询目标工具完整参数。",
            "endpoint": "https://mcp.example/large100",
            "token": "",
        },
    )
    tool_packages.set_persona_package(
        settings, pid, pkg["id"],
        enabled=True, fixed_injection=False, on_demand=True,
        allowed_tools=[f"tool_{i:03d}" for i in range(count)],
    )
    return pid, pkg["id"]


def test_100_tool_compact_catalog_pagination_complete_and_within_budget(isolated_settings, monkeypatch):
    pid, pkg_id = _seed_many(isolated_settings, monkeypatch, 100, desc_extra="包含中英文描述 with \"quotes\" and params.")

    seen_names: list[str] = []
    cursor = 0
    pages = 0
    while True:
        pages += 1
        assert pages <= 20, "Pagination did not terminate (possible infinite loop)"
        page = daily_toolset.describe_load(isolated_settings, pid, pkg_id, cursor=cursor)
        assert page["catalog_mode"] == "compact"
        assert page["needs_selection"] is True
        assert page["tool_count"] == 100
        assert page["cursor"] == cursor
        assert 1 <= page["returned_count"] <= daily_toolset.MAX_COMPACT_PAGE_TOOLS
        assert len(page["tools"]) == page["returned_count"]
        encoded = json.dumps(page, ensure_ascii=False, separators=(",", ":"))
        assert len(encoded) <= daily_toolset.MAX_LOAD_RESULT_CHARS
        seen_names.extend(t["name"] for t in page["tools"])
        if not page["has_more"]:
            assert page["next_cursor"] is None
            break
        assert isinstance(page["next_cursor"], int) and page["next_cursor"] > cursor
        cursor = page["next_cursor"]

    expected = [f"tool_{i:03d}" for i in range(100)]
    assert seen_names == expected
    assert "tool_099" in seen_names

    # Catalog shrinks / authorization narrows mid-pagination: stale cursor never leaks unauthorized tools
    tool_packages.set_persona_package(
        isolated_settings, pid, pkg_id,
        enabled=True, fixed_injection=False, on_demand=True,
        allowed_tools=["tool_000", "tool_001"],
    )
    stale_page = daily_toolset.describe_load(isolated_settings, pid, pkg_id, cursor=40)
    assert stale_page["tools"] == []
    assert stale_page["returned_count"] == 0
    assert stale_page["has_more"] is False
    assert stale_page["next_cursor"] is None


def test_truncate_external_result_exact_limit_under_heavy_escaping():
    # Payload full of quotes, backslashes, and newlines whose JSON-escaped string length nearly doubles
    hostile = {
        "ok": True,
        "id": "exec_1",
        "payload": ('"\\n\\t\\\\"中文引号测试"' + "\n") * 2000,
    }
    for limit in (20_000, 4_000, 500):
        out = daily_external_tools._truncate_external_result(hostile, limit=limit)
        assert len(out) <= limit, f"len={len(out)} exceeded limit={limit}"
        parsed = json.loads(out)
        assert parsed["truncated"] is True
        assert parsed["original_chars"] > limit
        assert "preview" in parsed


def test_experience_isolation_across_tools_revocation_and_schema_drift(isolated_settings, monkeypatch):
    persona = daily_personas.create_persona(isolated_settings, {"label": "阿青"})
    pid = persona["id"]
    raw_tools = [
        {
            "name": "tool_a",
            "description": "工具 A",
            "inputSchema": {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]},
        },
        {
            "name": "tool_b",
            "description": "工具 B",
            "inputSchema": {"type": "object", "properties": {"b": {"type": "string"}}, "required": ["b"]},
        },
    ]
    tools, _ = tool_packages._normalize_catalog(raw_tools)
    monkeypatch.setattr(tool_packages, "_load_catalog", lambda endpoint, token="": (tools, []))
    pkg = tool_packages.add_package(
        isolated_settings,
        {
            "label": "隔离测试包",
            "summary": "用于验证经验隔离",
            "instructions": "遵守授权边界",
            "endpoint": "https://mcp.example/iso",
            "token": "",
        },
    )
    pkg_id = pkg["id"]
    tool_packages.set_persona_package(
        isolated_settings, pid, pkg_id,
        enabled=True, fixed_injection=False, on_demand=True,
        allowed_tools=["tool_a", "tool_b"],
    )

    # Save published experiences: tool_a-specific, tool_b-specific, and package-level
    daily_tool_knowledge.propose_experience(
        isolated_settings, pkg_id, "工具A专属技巧：必须传前缀A",
        tool_key="tool_a", author="user", publish_now=True,
    )
    daily_tool_knowledge.propose_experience(
        isolated_settings, pkg_id, "工具B专属技巧：必须传前缀B",
        tool_key="tool_b", author="user", publish_now=True,
    )
    daily_tool_knowledge.propose_experience(
        isolated_settings, pkg_id, "工具包通用提示：注意速率限制",
        author="user", publish_now=True,
    )

    # 1. Both authorized: querying tool_b MUST NOT return tool_a's experience
    schema_b = daily_toolset.describe_schema(isolated_settings, pid, "tool_b", pkg_id)
    bodies_b = [n["body"] for n in schema_b["experience_notes"]]
    assert "工具B专属技巧：必须传前缀B" in bodies_b
    assert "工具包通用提示：注意速率限制" in bodies_b
    assert "工具A专属技巧：必须传前缀A" not in bodies_b

    load_b = daily_toolset.describe_load(isolated_settings, pid, pkg_id, ["tool_b"])
    load_b_bodies = [n["body"] for n in load_b["experience_notes"]]
    assert "工具B专属技巧：必须传前缀B" in load_b_bodies
    assert "工具A专属技巧：必须传前缀A" not in load_b_bodies

    # 2. Revoke tool_a, keep tool_b: tool_a's experience MUST NOT appear in runtime or package load
    tool_packages.set_persona_package(
        isolated_settings, pid, pkg_id,
        enabled=True, fixed_injection=False, on_demand=True,
        allowed_tools=["tool_b"],
    )
    load_all = daily_toolset.describe_load(isolated_settings, pid, pkg_id)
    load_all_bodies = [n["body"] for n in load_all["experience_notes"]]
    assert "工具A专属技巧：必须传前缀A" not in load_all_bodies
    assert "工具B专属技巧：必须传前缀B" in load_all_bodies

    # 3. Schema drift on tool_b (applies_sha256 mismatch): stale experience stops being auto-provided
    conn = connect(isolated_settings.db_path)
    with tx(conn):
        conn.execute(
            "UPDATE daily_tool_experiences SET applies_sha256='0000000000000000000000000000000000000000000000000000000000000000'"
            " WHERE body LIKE '%工具B专属技巧%'",
        )
    conn.close()
    schema_b_stale = daily_toolset.describe_schema(isolated_settings, pid, "tool_b", pkg_id)
    stale_bodies = [n["body"] for n in schema_b_stale["experience_notes"]]
    assert "工具B专属技巧：必须传前缀B" not in stale_bodies
    assert "工具包通用提示：注意速率限制" in stale_bodies
