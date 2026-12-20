"""现役测试共用的合成 T0、人格、档案与只读查询夹具。

不导入 test_* 文件或旧材料／摘要生产服务。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from app.db import connect

_TS = "2026-11-01T00:00:00Z"


def _persona(client) -> dict:
    response = client.post(
        "/api/daily/personas", json={"label": "摘要测试人格", "ai_persona": "简洁"}
    )
    assert response.status_code == 201, response.text
    return response.json()



def _conversation(client, persona_id: str) -> dict:
    response = client.post("/api/daily/conversations", json={"persona_id": persona_id})
    assert response.status_code == 201, response.text
    return response.json()



def _seed_turns(settings, conversation_id: str, count: int) -> None:
    conn = connect(settings.db_path)
    try:
        conn.execute("PRAGMA defer_foreign_keys = ON")
        conn.execute("BEGIN IMMEDIATE")
        for index in range(1, count + 1):
            turn_id = f"turn_{conversation_id}_{index}"
            user_id = f"srcmsg_{conversation_id}_{index}"
            assistant_id = f"msg_{conversation_id}_{index}"
            conn.execute(
                "INSERT INTO daily_turns (id,conversation_id,idempotency_key,request_digest,"
                "status,attempt_count,seq,user_message_id,assistant_message_id,created_at,updated_at) "
                "VALUES (?,?,?,?,'completed',1,?,?,?,?,?)",
                (turn_id, conversation_id, f"seed-{index}", "digest", index,
                 user_id, assistant_id, _TS, _TS),
            )
            conn.execute(
                "INSERT INTO daily_source_messages (id,conversation_id,turn_id,content,created_at) "
                "VALUES (?,?,?,?,?)",
                (user_id, conversation_id, turn_id, f"用户第 {index} 句。", _TS),
            )
            conn.execute(
                "INSERT INTO daily_messages (id,conversation_id,turn_id,content,created_at) "
                "VALUES (?,?,?,?,?)",
                (assistant_id, conversation_id, turn_id, f"助手第 {index} 句。", _TS),
            )
        conn.execute("COMMIT")
    finally:
        conn.close()



def _configure(client, role: str, *, max_input_tokens: int | None = None) -> None:
    payload: dict = {"base_url": "https://models.invalid/v1", "model": f"{role}-test",
                     "api_key": "k"}
    if max_input_tokens is not None:
        payload["max_input_tokens"] = max_input_tokens
    response = client.put(f"/api/daily/model-profiles/{role}", json=payload)
    assert response.status_code == 200, response.text



def _rows(settings, sql: str, params: tuple = ()) -> list[dict]:
    conn = connect(settings.db_path)
    try:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()



def _later(days: float) -> str:
    """可控时钟：把"现在"推到未来。用真实 now + timedelta，只影响传进去的 now。"""
    moment = datetime.now(timezone.utc) + timedelta(days=days)
    return moment.replace(microsecond=0).isoformat().replace("+00:00", "Z")



def _minutes(count: float) -> str:
    """可控时钟：分钟级推进（租约 300 秒，用天数会一步跨过租约）。"""
    moment = datetime.now(timezone.utc) + timedelta(minutes=count)
    return moment.replace(microsecond=0).isoformat().replace("+00:00", "Z")
