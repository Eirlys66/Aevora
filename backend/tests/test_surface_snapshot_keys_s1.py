"""S1（2026-12-14）：背景浮现快照必须留下可见段落键。

此前 _record_surface_block 落库的 keys 恒为空，build_visible_keys
读不到历史证据，同一条原子记忆在相邻轮重复注入（12-14 实测）。
验证：落库 keys 与注入正文确定性拆段一致 → 下一轮 build_visible_keys
还原出这些键 → build_surface 以 already_visible 去重；旧快照 keys
为空时行为不变、不报错。
"""

from __future__ import annotations

import json

from app.clock import utcnow_iso
from app.db import connect, tx
from app.services import (
    daily_atomic_memories as atomic_svc,
    daily_context,
    daily_domains,
    daily_recall_surface as surface,
)
from app.services.daily_recall_index import split_passages
from app.services.daily_turn_context import record_item
from app.services.daily_turn_run import _SendTurnRun

CONTENT = (
    "第一段：我们一起搭好了背景浮现管线。\n\n"
    "第二段：第二天她把浮现窗口调宽了一格。\n\n"
    "第三段：傍晚验收全部通过。"
)


def _setup(client, settings):
    """建 persona/会话/一条原子 + completed 回合骨架（最小行写法）。"""
    persona = client.post("/api/daily/personas", json={
        "label": "S1浮现", "ai_persona": "客观"}).json()
    pid = persona["id"]
    conv = client.post("/api/daily/conversations",
                       json={"persona_id": pid, "title": "S1"}).json()
    cid = conv["id"]
    domains = daily_domains.list_domains(settings, pid)
    work_id = next(d["id"] for d in domains if d["system_key"] == "work")
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_distillations (id,conversation_id,persona_id,"
                "status,retain_count,first_turn_seq,last_turn_seq,message_count,"
                "char_count,digest,scope_json,output_kind,created_at,updated_at) "
                "VALUES ('batch_s1',?,?,'succeeded',0,1,1,2,40,'dig_s1','{}',"
                "'atomic',?,?)", (cid, pid, now, now))
            created = atomic_svc.insert_batch_atomic_memories_tx(
                conn, settings, batch_id="batch_s1", persona_id=pid,
                conversation_id=cid,
                items=[{"content": CONTENT, "domain_id": work_id,
                        "event_date": "2026-12-14",
                        "event_date_precision": "day",
                        "epistemic_status": "confirmed",
                        "cues": [], "entities": [], "importance": 0.95,
                        "sources": []}], enqueue_index=True)
            atom_id = created[0]["id"]
            conn.execute(
                "INSERT INTO daily_turns (id,conversation_id,idempotency_key,"
                "request_digest,status,user_message_id,created_at,updated_at) "
                "VALUES ('turn_s1',?,'key_s1','digest_s1','completed',"
                "'msg_s1',?,?)", (cid, now, now))
            conn.execute(
                "INSERT INTO daily_source_messages (id,conversation_id,turn_id,"
                "content,created_at) VALUES ('msg_s1',?,'turn_s1','你好',?)",
                (cid, now))
            conn.execute(
                "INSERT INTO daily_turn_attempts (id,turn_id,attempt_no,status,"
                "created_at) VALUES ('attempt_s1','turn_s1',1,'completed',?)",
                (now,))
    finally:
        conn.close()
    return pid, cid, atom_id


def _block(atom_id, rev_id, content=CONTENT):
    """构造与 daily_recall_surface._block() 同形状的浮现块。"""
    return {"source_kind": "atomic_memory", "atomic_memory_id": atom_id,
            "revision_id": rev_id, "domain_name": "工作",
            "content": content, "importance": 0.95, "surfaced_by": "cosine"}


def _record(run, conn, block, ordinal=0):
    with tx(conn):
        return run._record_surface_block(block, ordinal=ordinal)


def test_snapshot_keys_match_passages_and_dedup_next_turn(client, settings):
    pid, cid, atom_id = _setup(client, settings)
    paras = split_passages(CONTENT)
    assert len(paras) >= 2
    conn = connect(settings.db_path)
    try:
        rev_id = conn.execute("SELECT current_revision_id FROM "
            "daily_atomic_memories WHERE id=?", (atom_id,)).fetchone()[0]
        run = object.__new__(_SendTurnRun)
        run.conn, run.turn_id, run.attempt_id = conn, "turn_s1", "attempt_s1"
        _record(run, conn, _block(atom_id, rev_id))
        row = conn.execute("SELECT payload_json FROM daily_turn_context_items "
            "WHERE turn_id='turn_s1' AND kind='recalled_memory'").fetchone()
        payload = json.loads(row["payload_json"])
        assert payload["keys"] == sorted(
            ["atomic_memory", atom_id, rev_id, int(p["paragraph_no"])]
            for p in paras), "快照 keys 必须与当时注入正文的拆段一致"
        vkeys = daily_context.build_visible_keys(
            conn, settings, cid, current_turn_id="turn_next",
            injected_atomic_memory_ids=[], undistilled_message_ids={"msg_s1"})
        assert ("atomic_memory", atom_id, rev_id, 1) in vkeys
    finally:
        conn.close()
    result = surface.build_surface(settings, pid, visible_keys=vkeys)
    reasons = {d["atomic_memory_id"]: d["reason"] for d in result["dropped"]}
    assert reasons[atom_id] == "already_visible"
    assert all(s.get("atomic_memory_id") != atom_id for s in result["surfaced"])


def test_legacy_empty_keys_snapshot_keeps_old_behavior(client, settings):
    """旧快照 keys 为空：不报错、不去重（旧行为：窗口内允许再浮）。"""
    pid, cid, atom_id = _setup(client, settings)
    conn = connect(settings.db_path)
    try:
        run = object.__new__(_SendTurnRun)
        run.conn, run.turn_id, run.attempt_id = conn, "turn_s1", "attempt_s1"
        _record(run, conn, _block(atom_id, "rev_x", content=""))
        row = conn.execute("SELECT payload_json FROM daily_turn_context_items "
            "WHERE turn_id='turn_s1' AND kind='recalled_memory'").fetchone()
        payload = json.loads(row["payload_json"])
        assert payload["keys"] == []
        vkeys = daily_context.build_visible_keys(
            conn, settings, cid, current_turn_id="turn_next",
            injected_atomic_memory_ids=[], undistilled_message_ids={"msg_s1"})
        assert vkeys == set()
    finally:
        conn.close()
    result = surface.build_surface(settings, pid)
    reasons = {d["atomic_memory_id"]: d["reason"] for d in result["dropped"]}
    assert atom_id in reasons and reasons[atom_id] != "already_visible"


def test_snapshot_keys_single_paragraph(client, settings):
    """单段正文 → 恰一个键（paragraph_no=1）。"""
    pid, cid, atom_id = _setup(client, settings)
    conn = connect(settings.db_path)
    try:
        rev_id = conn.execute("SELECT current_revision_id FROM "
            "daily_atomic_memories WHERE id=?", (atom_id,)).fetchone()[0]
        run = object.__new__(_SendTurnRun)
        run.conn, run.turn_id, run.attempt_id = conn, "turn_s1", "attempt_s1"
        _record(run, conn, _block(atom_id, rev_id, content="只有一段。"),
                ordinal=1)
        row = conn.execute("SELECT payload_json FROM daily_turn_context_items "
            "WHERE ordinal=1 AND kind='recalled_memory'").fetchone()
        payload = json.loads(row["payload_json"])
        assert payload["keys"] == [["atomic_memory", atom_id, rev_id, 1]]
    finally:
        conn.close()
