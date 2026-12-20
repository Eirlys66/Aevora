"""Approval migration preserves scopes and rows, rejects live writers, and is repeatable."""
import importlib.util
from pathlib import Path
import sqlite3

import pytest

ROOT=Path(__file__).parents[2]
spec=importlib.util.spec_from_file_location('upgrade134', ROOT/'scripts/upgrade_v134.py')
upgrade=importlib.util.module_from_spec(spec);spec.loader.exec_module(upgrade)


@pytest.fixture
def old(tmp_path):
    from migration_fixtures import open_frozen_schema
    path=tmp_path/'v133.db'
    with open_frozen_schema('schema_v133.sql', path) as c:
        c.execute("INSERT INTO meta(key,value,updated_at) VALUES ('schema_version','133','now')")
        c.execute("INSERT INTO daily_tool_approvals(id,persona_id,scope_json,scope_sha256,status,requested_at,expires_at) "
                  "VALUES ('old','persona','{\"package_id\":\"pkg_builtin_exec\",\"tool\":\"run_shell\",\"args_sha256\":\"unchanged\"}','frozen','pending','2026-11-27T00:00:00Z','2026-11-27T01:00:00Z')")
    return path


def test_add_columns_without_rewriting_any_approval(old):
    import re
    def dump_norm(conn):
        # 幂等重跑会合法刷新 schema_version 的 updated_at（秒级），比对时归一化，
        # 避免 1 秒边界下的偶发失败；业务行仍要求逐字节一致。
        return [re.sub(r"('schema_version','\d+',')[^']*('\);)$", r"\1ts\2", ln) for ln in conn.iterdump()]
    with sqlite3.connect(old) as c:before=c.execute('SELECT * FROM daily_tool_approvals').fetchone()
    upgrade.upgrade(old)
    with sqlite3.connect(old) as c:
        after=c.execute('SELECT * FROM daily_tool_approvals').fetchone()
        assert after[:-2]==before and after[-2:]==(None,None)
        assert c.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]=='134'
        assert c.execute('PRAGMA foreign_key_check').fetchall()==[]
        snapshot=dump_norm(c)
    upgrade.upgrade(old)
    with sqlite3.connect(old) as c:assert dump_norm(c)==snapshot


def test_rejects_active_writer_atomically(old):
    with sqlite3.connect(old) as c:
        c.execute('DROP TABLE daily_chat_streams')
        c.execute('CREATE TABLE daily_chat_streams(state TEXT)')
        c.execute("INSERT INTO daily_chat_streams VALUES ('generating')")
        before=list(c.iterdump())
    with pytest.raises(RuntimeError,match='活动处理'):upgrade.upgrade(old)
    with sqlite3.connect(old) as c:assert list(c.iterdump())==before


def test_rejects_version_jump(old):
    with sqlite3.connect(old) as c:c.execute("UPDATE meta SET value='132' WHERE key='schema_version'")
    with pytest.raises(RuntimeError,match='跳版'):upgrade.upgrade(old)
