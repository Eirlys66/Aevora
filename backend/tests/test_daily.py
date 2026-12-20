"""日常区聊天闭环：归档、人格隔离、幂等与失败重试。"""

from __future__ import annotations

import pytest

from app.services import daily_model_io
from app.db import connect


def _persona(client, label: str, ai_persona: str):
    response = client.post(
        "/api/daily/personas",
        json={"label": label, "ai_persona": ai_persona},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _conversation(client, persona_id: str):
    response = client.post(
        "/api/daily/conversations",
        json={"persona_id": persona_id},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _configure_primary_model(client):
    response = client.put(
        "/api/daily/model-profiles/assistant_primary",
        json={
            "base_url": "https://provider.invalid/v1",
            "model": "test-model",
            "api_key": "test-secret",
        },
    )
    assert response.status_code == 200, response.text


def test_send_turn_archives_user_and_assistant_and_replays_idempotently(
    client, monkeypatch
):

    persona = _persona(client, "日常人格", "保持温和、直接")
    conversation = _conversation(client, persona["id"])
    renamed = client.patch(f"/api/daily/conversations/{conversation['id']}/title", json={'title': '我的自定义名称'})
    assert renamed.status_code == 200, renamed.text
    _configure_primary_model(client)
    calls = []

    def fake_model(profile, messages, tools=None):
        calls.append((profile, messages, tools))
        return {"content": "收到，我会记住。", "tool_calls": []}

    monkeypatch.setattr(daily_model_io, "_request_model", fake_model)
    payload = {"content": "今天有点累", "idempotency_key": "daily-request-001"}

    first = client.post(
        f"/api/daily/conversations/{conversation['id']}/turns", json=payload
    )
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["turn"]["status"] == "completed"
    assert client.get(f"/api/daily/conversations/{conversation['id']}").json()['title'] == '我的自定义名称'
    assert [message["role"] for message in body["messages"]] == ["user", "assistant"]
    assert body["messages"][0]["id"] == body["turn"]["user_message_id"]
    assert body["messages"][1]["id"] == body["turn"]["assistant_message_id"]
    assert calls[0][1][0]["role"] == "system"
    assert calls[0][1][0]["content"].startswith("【你是谁】\n保持温和、直接")
    assert calls[0][2]

    replay = client.post(
        f"/api/daily/conversations/{conversation['id']}/turns", json=payload
    )
    assert replay.status_code == 200, replay.text
    assert replay.json() == body
    assert len(calls) == 1

    history = client.get(
        f"/api/daily/conversations/{conversation['id']}/messages"
    ).json()["messages"]
    assert [message["role"] for message in history] == ["user", "assistant"]
    events = client.get(
        f"/api/daily/conversations/{conversation['id']}/events"
    ).json()["events"]
    assert [event["type"] for event in events if event["type"] != "daily.context.tokens"] == [
        "daily.conversation.created",
        "daily.message.archived",
        "daily.turn.started",
        "daily.memory_recall.started",
        "daily.memory_recall.surfaced",
        "daily.memory_recall.skipped",
        # 路由诊断随 prepare 收尾写入（finally），因此在 skipped 之后。
        "daily.memory_recall.diagnostics",
        "daily.recall.snapshot.saved",
        "daily.recall.snapshot.sent",
        "daily.model.usage",
        "daily.turn.completed",
    ]

    surface = next(event["payload"] for event in events if event["type"] == "daily.memory_recall.surfaced")
    assert surface["surfaced_ids"] == []
    assert surface["tokens"] == 0


def test_same_idempotency_key_cannot_change_content(client, monkeypatch):
    persona = _persona(client, "人格", "")
    conversation = _conversation(client, persona["id"])
    _configure_primary_model(client)
    monkeypatch.setattr(
        daily_model_io, "_request_model",
        lambda _profile, _messages, _tools=None: {"content": "回复", "tool_calls": []},
    )

    first = client.post(
        f"/api/daily/conversations/{conversation['id']}/turns",
        json={"content": "原始内容", "idempotency_key": "daily-request-002"},
    )
    assert first.status_code == 200

    conflict = client.post(
        f"/api/daily/conversations/{conversation['id']}/turns",
        json={"content": "不同内容", "idempotency_key": "daily-request-002"},
    )
    assert conflict.status_code == 409


def test_model_failure_keeps_source_and_same_key_retry_completes(
    client, settings, monkeypatch
):

    persona = _persona(client, "人格", "")
    conversation = _conversation(client, persona["id"])
    _configure_primary_model(client)

    def failed_model(_profile, _messages, _tools=None):
        raise RuntimeError("provider unavailable")

    monkeypatch.setattr(daily_model_io, "_request_model", failed_model)
    payload = {"content": "需要保留的原文", "idempotency_key": "daily-request-003"}
    failed = client.post(
        f"/api/daily/conversations/{conversation['id']}/turns", json=payload
    )
    assert failed.status_code == 502

    conn = connect(settings.db_path)
    try:
        source_rows = conn.execute(
            "SELECT id,content FROM daily_source_messages WHERE conversation_id=?",
            (conversation["id"],),
        ).fetchall()
        turns = conn.execute(
            "SELECT status,attempt_count FROM daily_turns WHERE conversation_id=?",
            (conversation["id"],),
        ).fetchall()
        assistant_count = conn.execute(
            "SELECT COUNT(*) FROM daily_messages WHERE conversation_id=?",
            (conversation["id"],),
        ).fetchone()[0]
    finally:
        conn.close()
    assert [row["content"] for row in source_rows] == ["需要保留的原文"]
    assert [(row["status"], row["attempt_count"]) for row in turns] == [("failed", 1)]
    assert assistant_count == 0

    monkeypatch.setattr(
        daily_model_io, "_request_model",
        lambda _profile, _messages, _tools=None: {"content": "重试成功", "tool_calls": []},
    )
    retried = client.post(
        f"/api/daily/conversations/{conversation['id']}/turns", json=payload
    )
    assert retried.status_code == 200, retried.text
    assert retried.json()["turn"]["attempt_count"] == 2
    assert [message["role"] for message in retried.json()["messages"]] == [
        "user",
        "assistant",
    ]


def test_conversation_prompt_isolated_by_bound_persona(client, monkeypatch):
    persona_a = _persona(client, "人格甲", "只属于甲的提示")
    persona_b = _persona(client, "人格乙", "只属于乙的提示")
    conversation_a = _conversation(client, persona_a["id"])
    conversation_b = _conversation(client, persona_b["id"])
    _configure_primary_model(client)
    received = []

    def fake_model(_profile, messages, _tools=None):
        received.append(messages)
        return {"content": "回复", "tool_calls": []}

    monkeypatch.setattr(daily_model_io, "_request_model", fake_model)
    for index, conversation in enumerate((conversation_a, conversation_b), start=1):
        response = client.post(
            f"/api/daily/conversations/{conversation['id']}/turns",
            json={"content": "你好", "idempotency_key": f"persona-test-{index}"},
        )
        assert response.status_code == 200, response.text

    assert received[0][0]["content"].startswith("【你是谁】\n只属于甲的提示")
    assert received[1][0]["content"].startswith("【你是谁】\n只属于乙的提示")
    assert "只属于乙的提示" not in received[0][0]["content"]
    assert "只属于甲的提示" not in received[1][0]["content"]
    listed_a = client.get(
        f"/api/daily/personas/{persona_a['id']}/conversations"
    ).json()["conversations"]
    assert [item["id"] for item in listed_a] == [conversation_a["id"]]


def test_schema_reinitialization_preserves_existing_workspace_rows(client, settings):
    """幂等建表不会覆盖既有工作区数据，且版本仍等于程序版本。"""
    project = client.post(
        "/api/projects", json={"name": "before-v4", "goal": "existing row"}
    ).json()
    from app.db import SCHEMA_VERSION, init_db

    init_db(settings.db_path)
    conn = connect(settings.db_path)
    try:
        version = conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()["value"]
        tables = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        existing = conn.execute(
            "SELECT id,name,goal FROM projects WHERE id=?", (project["id"],)
        ).fetchone()
    finally:
        conn.close()

    # 不写死版本号：这条测的是"重建后版本仍与程序一致"，不是 v4 这一版。
    # 写死会在下一次抬版本时变成一条假失败（v5 落地时已经发生过一次）。
    assert version == SCHEMA_VERSION
    assert {
        "daily_personas",
        "daily_conversations",
        "daily_turns",
        "daily_source_messages",
        "daily_messages",
        "daily_events",
    } <= tables
    assert (existing["id"], existing["name"], existing["goal"]) == (
        project["id"],
        "before-v4",
        "existing row",
    )


def test_schema_initializer_refuses_any_version_other_than_current(
    client, settings
):
    from app.db import SCHEMA_VERSION, init_db

    # 基线化之后不再有升级路径：任何非当前版本的库（更高、更低）都必须拒绝，
    # 且拒绝时不得改写版本号。
    conn = connect(settings.db_path)
    try:
        conn.execute(
            "UPDATE meta SET value=? WHERE key='schema_version'", ("99",)
        )
    finally:
        conn.close()

    with pytest.raises(RuntimeError, match="旧版 Aevora 数据库"):
        init_db(settings.db_path)

    conn = connect(settings.db_path)
    try:
        version = conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()["value"]
    finally:
        conn.close()
    assert version == "99", "被拒之后不许顺手把版本号改回去"

    conn = connect(settings.db_path)
    try:
        conn.execute(
            "UPDATE meta SET value=? WHERE key='schema_version'",
            (str(int(SCHEMA_VERSION) + 1),),
        )
    finally:
        conn.close()
    # 库比程序新是相反方向：说明代码被回退，要说"换回新版本或恢复备份"，
    # 不能也叫"旧版"，更不能指向 old-memory-pipeline-final（它停在 schema 22，
    # 照着做只会越降越远）。这里顺带守住数值比较——按字符串比 "99" > "122"，
    # 上面那半段就会把真正的旧库误判成新库。
    with pytest.raises(RuntimeError) as newer_database:
        init_db(settings.db_path)
    assert "比当前程序支持的" in str(newer_database.value)
    assert "old-memory-pipeline-final" not in str(newer_database.value)
    conn = connect(settings.db_path)
    try:
        version = conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()["value"]
    finally:
        conn.close()
    assert version == str(int(SCHEMA_VERSION) + 1), "被拒之后不许顺手把版本号改回去"


def test_initializer_refuses_nonempty_database_without_meta(tmp_path):
    """非空但无 meta 表的库不是 Aevora 的：必须拒绝，绝不能顺手初始化。"""
    import sqlite3

    from app.db import init_db

    db_path = tmp_path / "aevora.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY, note TEXT)")
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(RuntimeError, match="不是空的"):
        init_db(db_path)

    conn = sqlite3.connect(str(db_path))
    try:
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    finally:
        conn.close()
    assert "unrelated" in tables
    assert "meta" not in tables, "被拒的库里不得出现 Aevora 表"


def test_rejected_database_keeps_its_journal_mode(tmp_path):
    """拒绝必须是零写入的：身份核验之前连 journal_mode 都不能动。"""
    import sqlite3

    from app.db import init_db

    db_path = tmp_path / "aevora.db"
    init_db(db_path)
    # 模拟一份 delete 日志模式的旧库。
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode = DELETE")
        conn.execute("UPDATE meta SET value='22' WHERE key='schema_version'")
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(RuntimeError, match="旧版 Aevora 数据库"):
        init_db(db_path)

    assert not (tmp_path / "aevora.db-wal").exists(), "拒绝旧库时不得切换到 WAL"
    conn = sqlite3.connect(str(db_path))
    try:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        version = conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert mode.lower() == "delete", "拒绝路径不得改写日志模式"
    assert version == "22", "拒绝路径不得改写版本号"


def test_failed_initialization_rolls_back_and_can_retry(tmp_path, monkeypatch):
    """建表与版本标记必须原子：失败回滚留空库，重试不得撞上"有 meta 无版本"死锁。"""
    import sqlite3

    import app.db as db_module

    db_path = tmp_path / "aevora.db"
    original_schema = db_module.SCHEMA_PATH
    bad_schema = tmp_path / "bad-schema.sql"
    # 先建 meta 表，再注入一条非法语句：半成品实现的典型破坏面。
    bad_schema.write_text(
        "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT);\n"
        "THIS IS NOT VALID SQL;\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(db_module, "SCHEMA_PATH", bad_schema)
    with pytest.raises(sqlite3.OperationalError):
        db_module.init_db(db_path)

    conn = sqlite3.connect(str(db_path))
    try:
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    finally:
        conn.close()
    assert tables == set(), f"失败的初始化不得留下半成品表；实际残留：{tables}"

    # 恢复正确 schema 后重试必须成功，而不是被"有 meta 无版本号"拒绝。
    monkeypatch.setattr(db_module, "SCHEMA_PATH", original_schema)
    db_module.init_db(db_path)
    conn = sqlite3.connect(str(db_path))
    try:
        version = conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert version == db_module.SCHEMA_VERSION
