"""批 4：执行器的隔离边界与工具行为。

这一批的验收点不是"能跑命令"，而是三条不能退让的边界：

1. **路径**：越出环境目录一律拒绝，符号链接绕不过去，且不弹确认（弹了也不该给）。
2. **开关**：代码上线不等于能力上线；`AEVORA_EXEC_ENABLED` 未开时所有工具拒绝服务。
3. **登记**：内置包只插数据、幂等，不建表、不改结构。
"""

from __future__ import annotations

import json
import os
import sys

import pytest

from app.errors import InvalidRequest
from app.services import daily_executor, daily_tool_schema

import exec_harness


@pytest.fixture()
def exec_env(settings, tmp_path, monkeypatch):
    """把执行根目录指到临时目录，打开开关，并把 fs 请求接到沙箱实现。"""
    monkeypatch.setenv("AEVORA_EXEC_ENABLED", "1")
    monkeypatch.setattr(daily_executor, "ENV_ROOT", tmp_path / "env")
    exec_harness.install(monkeypatch)
    env = daily_executor.ensure_persona_workspace("persona_test")
    return settings, "persona_test", "conversation_test", env


# ── 开关 ────────────────────────────────────────────────────────

def test_disabled_by_default(monkeypatch):
    monkeypatch.delenv("AEVORA_EXEC_ENABLED", raising=False)
    assert daily_executor.enabled() is False


def test_enabled_reads_explicit_switch(monkeypatch):
    for value in ("1", "true", "YES", "on"):
        monkeypatch.setenv("AEVORA_EXEC_ENABLED", value)
        assert daily_executor.enabled() is True
    monkeypatch.setenv("AEVORA_EXEC_ENABLED", "0")
    assert daily_executor.enabled() is False


def test_disabled_executor_refuses_calls(settings, tmp_path, monkeypatch):
    monkeypatch.delenv("AEVORA_EXEC_ENABLED", raising=False)
    monkeypatch.setattr(daily_executor, "ENV_ROOT", tmp_path / "env")
    with pytest.raises(InvalidRequest, match="未启用"):
        daily_executor.call(settings, "persona_test", "conversation_test",
                            "read_file", {"path": "x"})


# ── 环境目录 ─────────────────────────────────────────────────────

def test_workspace_is_created_with_group_write(exec_env):
    _, _, _, env = exec_env
    assert env.is_dir()
    assert env.name == daily_executor.WORKSPACE_NAME
    if os.name == "posix":
        mode = env.stat().st_mode & 0o7777
        assert mode == 0o2770, f"应为 setgid + 770，实际 {oct(mode)}"


def test_workspace_rejects_bad_persona_identifier():
    for bad in ("../x", "a/b", "", "a b", "x" * 65):
        with pytest.raises(InvalidRequest):
            daily_executor.workspace_path(bad)


def test_workspace_is_shared_across_conversations(exec_env):
    """换会话仍是同一份文件与同一目录：持久工作区的核心承诺。"""
    settings, persona, _conv, workspace = exec_env
    daily_executor.call(settings, persona, "conversation_one", "write_file",
                        {"path": "scripts/build.sh", "content": "echo hi\n"})
    seen = daily_executor.call(settings, persona, "conversation_two",
                               "read_file", {"path": "scripts/build.sh"})
    assert "echo hi" in seen["content"]
    assert (workspace / "scripts/build.sh").is_file()


def test_mcp_environment_is_separate_from_workspace(exec_env):
    """stdio 包目录与工作区互不可见，不再复用会话目录。"""
    _, persona, _, workspace = exec_env
    mcp = daily_executor.ensure_mcp_environment(persona, "pkg_demo")
    assert mcp != workspace
    assert mcp.name == "tool-pkg_demo"
    assert not mcp.is_relative_to(workspace)
    assert not workspace.is_relative_to(mcp)
    if os.name == "posix":
        assert mcp.stat().st_mode & 0o7777 == 0o2770


def test_mcp_environment_sanitizes_package_identifier(exec_env):
    _, persona, _, _ = exec_env
    path = daily_executor.mcp_environment_path(persona, "../odd/pkg id")
    assert path.parent.name == persona
    assert path.name.startswith("tool-")
    assert "/" not in path.name
    with pytest.raises(InvalidRequest):
        daily_executor.mcp_environment_path(persona, "")


def test_legacy_conversation_directory_is_left_alone(exec_env):
    """旧版本按会话建的目录不迁移、不合并，也不被新代码读写。"""
    settings, persona, conv, workspace = exec_env
    legacy = workspace.parent / "conversation_legacy"
    legacy.mkdir()
    (legacy / "old.txt").write_text("old", encoding="utf-8")
    daily_executor.call(settings, persona, conv, "write_file",
                        {"path": "new.txt", "content": "new"})
    assert (legacy / "old.txt").read_text(encoding="utf-8") == "old"
    assert not (workspace / "old.txt").exists()


# ── 路径边界 ─────────────────────────────────────────────────────

def test_escape_via_relative_path_is_rejected(exec_env):
    settings, persona, conv, _ = exec_env
    for path in ("../outside.txt", "../../etc/passwd", "/etc/passwd"):
        with pytest.raises(InvalidRequest, match="超出执行环境范围"):
            daily_executor.call(settings, persona, conv, "read_file", {"path": path})


def test_escape_via_symlink_is_rejected(exec_env):
    settings, persona, conv, env = exec_env
    (env / "link").symlink_to("/etc/passwd")
    with pytest.raises(InvalidRequest, match="超出执行环境范围"):
        daily_executor.call(settings, persona, conv, "read_file", {"path": "link"})


def test_write_cannot_escape(exec_env):
    settings, persona, conv, _ = exec_env
    with pytest.raises(InvalidRequest, match="超出执行环境范围"):
        daily_executor.call(settings, persona, conv, "write_file",
                            {"path": "../../evil.sh", "content": "x"})


# ── 工具 Schema 自身要过本地校验器 ───────────────────────────────

def test_every_tool_schema_is_supported():
    """加载期校验器必须接受自己声明的 Schema，否则工具进不了 tools 数组。"""
    for name in daily_executor.EXEC_TOOL_NAMES:
        daily_tool_schema.check_supported(daily_executor.schema_of(name))


def test_definitions_cover_every_tool():
    definitions = daily_executor.tool_definitions()
    names = [item["function"]["name"] for item in definitions]
    assert names == list(daily_executor.EXEC_TOOL_NAMES)
    # 八个执行类工具 + 一个只读主机查询；加工具就要同步改这里，避免悄悄进上下文。
    assert len(names) == 9
    for item in definitions:
        assert item["type"] == "function"
        assert item["function"]["parameters"]["type"] == "object"


def test_schema_rejects_missing_required_argument(exec_env):
    settings, persona, conv, _ = exec_env
    with pytest.raises(daily_tool_schema.SchemaViolation):
        daily_tool_schema.validate(daily_executor.schema_of("run_shell"), {})


# ── 文件工具 ─────────────────────────────────────────────────────

def test_write_read_edit_roundtrip(exec_env):
    settings, persona, conv, env = exec_env
    written = daily_executor.call(settings, persona, conv, "write_file",
                                  {"path": "notes/a.txt", "content": "第一行\n第二行\n"})
    assert written["created"] is True
    assert (env / "notes/a.txt").read_text(encoding="utf-8") == "第一行\n第二行\n"

    read = daily_executor.call(settings, persona, conv, "read_file", {"path": "notes/a.txt"})
    assert read["total_lines"] == 2
    assert "1\t第一行" in read["content"]

    edited = daily_executor.call(settings, persona, conv, "edit_file",
                                 {"path": "notes/a.txt", "old": "第二行", "new": "第二行（改）"})
    assert "第二行（改）" in edited["diff"]
    assert "第二行（改）" in (env / "notes/a.txt").read_text(encoding="utf-8")


def test_edit_requires_unique_fragment(exec_env):
    settings, persona, conv, _ = exec_env
    daily_executor.call(settings, persona, conv, "write_file",
                        {"path": "dup.txt", "content": "same\nsame\n"})
    with pytest.raises(InvalidRequest, match="不唯一"):
        daily_executor.call(settings, persona, conv, "edit_file",
                            {"path": "dup.txt", "old": "same", "new": "changed"})
    with pytest.raises(InvalidRequest, match="找不到"):
        daily_executor.call(settings, persona, conv, "edit_file",
                            {"path": "dup.txt", "old": "missing", "new": "changed"})


def test_read_rejects_binary(exec_env):
    settings, persona, conv, env = exec_env
    (env / "blob.bin").write_bytes(b"\x00\x01\x02")
    with pytest.raises(InvalidRequest, match="不是文本文件"):
        daily_executor.call(settings, persona, conv, "read_file", {"path": "blob.bin"})


def test_list_dir_and_glob(exec_env):
    settings, persona, conv, env = exec_env
    daily_executor.call(settings, persona, conv, "write_file",
                        {"path": "pkg/main.py", "content": "print(1)\n"})
    daily_executor.call(settings, persona, conv, "write_file",
                        {"path": "pkg/readme.md", "content": "# hi\n"})

    listing = daily_executor.call(settings, persona, conv, "list_dir", {"path": "pkg"})
    assert {entry["name"] for entry in listing["entries"]} == {"main.py", "readme.md"}

    found = daily_executor.call(settings, persona, conv, "glob", {"pattern": "**/*.py"})
    # 路径按宿主机原样返回：模型拿到的是可以直接再传给别的工具的真实位置。
    assert str(env / "pkg" / "main.py") in found["matches"]


def test_grep_finds_lines_and_limits(exec_env):
    settings, persona, conv, _ = exec_env
    daily_executor.call(settings, persona, conv, "write_file",
                        {"path": "log.txt", "content": "alpha\nbeta\nALPHA\n"})
    hits = daily_executor.call(settings, persona, conv, "grep",
                               {"pattern": "alpha", "path": "log.txt"})
    assert len(hits["hits"]) == 1
    insensitive = daily_executor.call(settings, persona, conv, "grep",
                                      {"pattern": "alpha", "path": "log.txt",
                                       "ignore_case": True})
    assert len(insensitive["hits"]) == 2


def test_grep_rejects_invalid_regex(exec_env):
    settings, persona, conv, _ = exec_env
    with pytest.raises(InvalidRequest, match="正则表达式无效"):
        daily_executor.call(settings, persona, conv, "grep", {"pattern": "("})


# ── run_shell ────────────────────────────────────────────────────

def test_shell_reports_missing_install(exec_env, monkeypatch):
    settings, persona, conv, _ = exec_env
    monkeypatch.setenv("AEVORA_EXEC_SOCKET", "/nonexistent/aevora-exec.sock")
    with pytest.raises(InvalidRequest, match="执行服务不可用"):
        daily_executor.call(settings, persona, conv, "run_shell", {"command": "true"})


def test_shell_rejects_empty_and_oversized_command(exec_env):
    settings, persona, conv, _ = exec_env
    with pytest.raises(InvalidRequest, match="命令不能为空"):
        daily_executor.run_command(settings, daily_executor.ENV_ROOT, "   ")
    with pytest.raises(InvalidRequest, match="字符上限"):
        daily_executor.run_command(
            settings, daily_executor.ENV_ROOT, "x" * (daily_executor.MAX_COMMAND_CHARS + 1))


def test_shell_clamps_timeout(exec_env, monkeypatch):
    settings, persona, conv, env = exec_env
    captured = {}

    def fake_run(payload, *, timeout):
        captured.update(payload=payload, timeout=timeout)
        return {"ok": True, "stdout": "ok", "stderr": "", "timed_out": False}
    monkeypatch.setattr(daily_executor, "_broker_request", fake_run)
    result = daily_executor.run_command(settings, env, "echo hi", timeout=99999)
    assert result["ok"] is True
    assert captured["payload"]["timeout"] == 1800
    assert captured["timeout"] == 1800


def test_timeout_exit_code_is_translated(exec_env, monkeypatch):
    """124 是封装的约定：超时终止。要能和「命令自己返回失败」区分开。"""
    settings, persona, conv, env = exec_env

    monkeypatch.setattr(daily_executor, "_broker_request", lambda *a, **k:
                        {"ok": False, "exit_code": 124, "timed_out": True, "stdout": "", "stderr": ""})
    result = daily_executor.run_command(settings, env, "sleep 30", timeout=3)
    assert result["ok"] is False
    assert result["timed_out"] is True
    assert "已终止整个进程树" in result["error"]


def test_nonzero_exit_keeps_real_code(exec_env, monkeypatch):
    settings, persona, conv, env = exec_env

    monkeypatch.setattr(daily_executor, "_broker_request", lambda *a, **k:
                        {"ok": False, "exit_code": 7, "timed_out": False, "stdout": "", "stderr": "failed"})
    result = daily_executor.run_command(settings, env, "false")
    assert result["ok"] is False
    assert result["timed_out"] is False
    assert result["exit_code"] == 7
    assert "error" not in result


# ── 登记（只插数据，不改结构） ───────────────────────────────────

def test_builtin_registration_is_idempotent(client, settings):
    daily_executor.ensure_builtin_registration(settings)
    daily_executor.ensure_builtin_registration(settings)

    conn = daily_executor.connect(settings.db_path)
    try:
        package = conn.execute(
            "SELECT transport, status FROM daily_tool_packages WHERE id=?",
            (daily_executor.BUILTIN_PACKAGE_ID,)).fetchone()
        assert package["transport"] == "builtin"
        assert package["status"] == "ready"
        rows = conn.execute(
            "SELECT tool_key FROM daily_package_tools WHERE package_id=? AND retired_at IS NULL",
            (daily_executor.BUILTIN_PACKAGE_ID,)).fetchall()
        assert sorted(row["tool_key"] for row in rows) == sorted(daily_executor.EXEC_TOOL_NAMES)
    finally:
        conn.close()


def test_tool_row_returns_registered_schema(client, settings):
    daily_executor.ensure_builtin_registration(settings)
    row = daily_executor.tool_row(settings, "run_shell")
    assert row is not None
    stored = json.loads(row["input_schema"])
    assert stored == daily_executor.schema_of("run_shell")
