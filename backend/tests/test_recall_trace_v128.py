"""Phase 3 P3-F：召回路由诊断（Debug 面板数据）。

覆盖：诊断随召回记录一起返回、四路分数与丢弃原因可见、载荷被收敛
（长串截断）、以及最关键的一条——诊断里不得出现记忆正文或 private 内容。
"""

from __future__ import annotations

import hashlib
import json

from app.clock import utcnow_iso
from app.db import connect, tx
from app.services import daily_domains
from app.services import daily_message_recall
from app.services import daily_recall_diagnostics as diagnostics


def _persona(client, label: str = "诊断测试") -> str:
    return client.post("/api/daily/personas", json={
        "label": label, "ai_persona": "客观"}).json()["id"]


def _completed_turn(conn, conversation_id: str, *, content: str, item_id: str) -> str:
    """一个带召回清单的已完成回合，返回 assistant message id。"""
    now = utcnow_iso()
    turn_id, message_id, attempt_id = "turn_diag", "msg_diag", "att_diag"
    conn.execute(
        "INSERT INTO daily_turns (id,conversation_id,idempotency_key,request_digest,"
        "status,seq,user_message_id,created_at,updated_at) "
        "VALUES (?,?,?,?,'completed',1,'u_diag',?,?)",
        (turn_id, conversation_id, "k_diag", "d_diag", now, now))
    conn.execute(
        "INSERT INTO daily_source_messages (id,conversation_id,turn_id,content,created_at) "
        "VALUES ('u_diag',?,'turn_diag','聊聊最近的事',?)", (conversation_id, now))
    conn.execute(
        "INSERT INTO daily_messages (id,conversation_id,turn_id,content,created_at) "
        "VALUES (?,?,?,'回复',?)", (message_id, conversation_id, turn_id, now))
    # assistant_message_id 的外键是即时的，而消息又要引用回合：先插回合再回填。
    conn.execute("UPDATE daily_turns SET assistant_message_id=? WHERE id=?",
                 (message_id, turn_id))
    conn.execute(
        "INSERT INTO daily_turn_attempts (id,turn_id,attempt_no,status,"
        "context_schema_version,created_at) VALUES (?,?,1,'completed','1',?)",
        (attempt_id, turn_id, now))
    payload_json = json.dumps({"content": content, "title": "窗边的记忆"}, ensure_ascii=False)
    conn.execute(
        "INSERT INTO daily_turn_context_items "
        "(id,turn_id,attempt_id,ordinal,kind,payload_json,payload_sha256,"
        "trust_class,material_role,source_kind,entity_id,revision_id,paragraph_no,"
        "created_at,sent_at) "
        "VALUES (?,?,?,0,'recalled_memory',?,?,'recalled_background',"
        "'memory_background','atomic_memory','a1','r1',1,?,?)",
        (item_id, turn_id, attempt_id, payload_json,
         hashlib.sha256(payload_json.encode("utf-8")).hexdigest(), now, now))
    for kind, payload in (
        ("daily.recall.snapshot.saved",
         {"attempt_id": attempt_id, "record_ids": [item_id], "complete": True, "engine": "v3"}),
        ("daily.recall.snapshot.sent", {"attempt_id": attempt_id}),
    ):
        conn.execute(
            "INSERT INTO daily_events(conversation_id,turn_id,type,payload,created_at) "
            "VALUES (?,?,?,?,?)",
            (conversation_id, turn_id, kind, json.dumps(payload), now))
    return message_id


def test_trace_is_attached_and_shows_four_paths_without_content(client, settings):
    pid = _persona(client)
    conv = client.post("/api/daily/conversations", json={
        "persona_id": pid, "title": "诊断"}).json()["id"]
    body = "这是不该出现在诊断里的记忆正文。"
    stages = [
        {"stage": "router", "status": "ok", "recall": True},
        {"stage": "embedding", "status": "vector", "model": "embed", "shared": True},
        {"stage": "retrieval", "vector_mode": "vector",
         "keyword": [{"key": ["atomic_memory", "a1", "r1", 1], "rank": 1, "paths": ["keyword", "cue"]}],
         "vector": [{"key": ["atomic_memory", "a1", "r1", 1], "rank": 1}],
         "cue": [{"key": ["atomic_memory", "a1", "r1", 1], "rank": 1}],
         "entity": []},
        {"stage": "rerank_scores", "role": "reranker", "threshold": 0.65},
        {"stage": "rank_result", "mode": "keyword+vector+rerank",
         "dropped": [{"key": ["batch", "m9", "r9", 2], "reason": "below_threshold"}]},
        {"stage": "surface", "mode": "weak",
         "surfaced": [{"atomic_memory_id": "a1", "revision_id": "r1", "surfaced_by": "weak_topic",
                       "score": 0.71, "tokens": 12}]},
        {"stage": "t0", "mode": "t0", "tokens": 40, "budget": 1500,
         "items": [{"atomic_memory_id": "a1", "message_id": "u_diag", "tokens": 40}], "dropped": []},
        {"stage": "injection", "injected": [{"key": ["atomic_memory", "a1", "r1", 1], "rank": 1}],
         "dropped": [{"key": ["batch", "m9", "r9", 2], "reason": "cooldown"}]},
    ]
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            message_id = _completed_turn(conn, conv, content=body, item_id="ctx_diag")
            conn.execute(
                "INSERT INTO daily_events(conversation_id,turn_id,type,payload,created_at) "
                "VALUES (?,?,?,?,?)",
                (conv, "turn_diag", "daily.memory_recall.diagnostics",
                 # 故意塞一段正文进去：接口必须把它收敛掉，而不是原样透出。
                 json.dumps({"engine": "v3", "version": 1, "query_chars": 6,
                             "stages": stages + [{"stage": "leak", "content": body * 20}]},
                            ensure_ascii=False), now))
    finally:
        conn.close()

    data = daily_message_recall.get_message_recall(settings, conv, message_id)
    trace = data["trace"]
    # 事件里存的是 version=1（旧格式），载荷按当前契约版本投影出来——面板标签
    # 写的是"契约 vN"，说的就是这份投影形状，不是存下来的那个数字。
    assert trace["engine"] == "v3" and trace["version"] == diagnostics.TRACE_VERSION == 3
    names = [stage["stage"] for stage in trace["stages"]]
    assert names[:3] == ["router", "embedding", "retrieval"]
    retrieval = next(stage for stage in trace["stages"] if stage["stage"] == "retrieval")
    # 四路各自的命中与"哪几路都提名了"都要能看见。
    assert sorted(retrieval["keyword"][0]["paths"]) == ["cue", "keyword"]
    assert len(retrieval["vector"]) == 1 and len(retrieval["cue"]) == 1
    injection = next(stage for stage in trace["stages"] if stage["stage"] == "injection")
    assert injection["dropped"][0]["reason"] == "cooldown"

    # 隐私与完整性：召回正文属于 items（面板本来就要展示），但诊断里不得出现；
    # 被误塞进诊断的长串必须在 200 字处截断。
    trace_json = json.dumps(data["trace"], ensure_ascii=False)
    assert body not in trace_json
    assert len(trace_json) < 6000, "诊断载荷必须是有界的"

    connection = connect(settings.db_path)
    try:
        private_domain = next(
            d["id"] for d in daily_domains.list_domains(settings, pid)
            if d["system_key"] == "private")
        assert private_domain  # 域存在本身不出现在诊断里
    finally:
        connection.close()
    assert "private" not in trace_json


def test_trace_missing_when_no_diagnostics_event(client, settings):
    pid = _persona(client, "诊断缺失")
    conv = client.post("/api/daily/conversations", json={
        "persona_id": pid, "title": "诊断"}).json()["id"]
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            message_id = _completed_turn(conn, conv, content="旧回合召回", item_id="ctx_old")
    finally:
        conn.close()
    data = daily_message_recall.get_message_recall(settings, conv, message_id)
    assert data["trace"] is None
    assert data["state"] == "available"


def test_diagnostics_candidates_include_four_path_ranks():
    rows = [{
        "source": {"source_kind": "atomic_memory", "entity_id": "a1", "revision_id": "r1"},
        "paragraph_no": 1, "score": 0.9, "rrf_score": 0.05,
        "keyword_rank": 1, "keyword_score": 0.8,
        "vector_rank": 2, "vector_score": 0.7,
        "cue_rank": 1, "cue_score": 0.66,
        "paths": {"keyword", "vector", "cue"},
    }]
    item = diagnostics.candidates(rows)[0]
    assert item["cue_rank"] == 1 and item["cue_score"] == 0.66
    assert item["paths"] == ["cue", "keyword", "vector"]
    assert "content" not in item
