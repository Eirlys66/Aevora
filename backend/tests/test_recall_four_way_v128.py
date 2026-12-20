"""Phase 3 P3-D：四路提名、RRF 席位保护、精排后冷却与 require_detail。

覆盖：FTS/Cue/实体三路提名的落点与版本过滤、四路 RRF 累加、四路保底席位、
降级兜底只认有校准门槛的通道、近 5 轮冷却与追问穿透、追问标记的字面判定。
全部使用临时库与手写向量/索引行，不调真实模型。
"""

from __future__ import annotations

import hashlib
import json

from types import SimpleNamespace

from app.clock import utcnow_iso
from app.db import connect, tx
from app.ids import new_id
from app.services import daily_domains
from app.services import daily_recall_context as drc
from app.services import daily_recall_fts as fts
from app.services import daily_recall_rank as drk
from app.services import daily_recall_retrieval as dret
from app.services import daily_recall_engine as engine
from app.services.daily_recall_index import split_passages


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _persona(client, settings, label: str = "四路测试"):
    persona = client.post("/api/daily/personas", json={
        "label": label, "ai_persona": "客观",
    }).json()
    domains = daily_domains.list_domains(settings, persona["id"])
    return persona["id"], {d["system_key"]: d["id"] for d in domains}


def _insert_atomic(
    settings, persona_id: str, *, domain_id: str, content: str,
    importance: float = 0.5, event_date: str = "2026-11-22",
    entities: tuple[str, ...] = (), cues: tuple[str, ...] = (),
) -> tuple[str, str]:
    atom_id = new_id("atomic")
    revision_id = new_id("atomicrev")
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_atomic_memories "
                "(id,persona_id,status,current_revision_id,domain_id,spoken_at,"
                "created_at,updated_at) VALUES (?,?,'active',?,?,?,?,?)",
                (atom_id, persona_id, revision_id, domain_id, now, now, now),
            )
            conn.execute(
                "INSERT INTO daily_atomic_memory_revisions "
                "(id,atomic_memory_id,persona_id,revision_no,state,content,"
                "content_sha256,event_date,event_date_precision,epistemic_status,"
                "cues_json,entities_json,importance,edit_origin,created_at) "
                "VALUES (?,?,?,1,'current',?,?,?,'day','reported',?,?,?,'distill',?)",
                (revision_id, atom_id, persona_id, content, _sha(content), event_date,
                 json.dumps(list(cues), ensure_ascii=False),
                 json.dumps(list(entities), ensure_ascii=False), importance, now),
            )
    finally:
        conn.close()
    return atom_id, revision_id


def _index_atomic(settings, persona_id: str, atom_id: str, revision_id: str, content: str) -> None:
    """写段落行 + FTS 行，模拟索引任务产物。"""
    now = utcnow_iso()
    body_sha = _sha(content)
    rows = []
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            for para in split_passages(content):
                passage_id = new_id("psg")
                conn.execute(
                    "INSERT INTO daily_recall_passages "
                    "(id,persona_id,source_kind,atomic_memory_id,entity_id,revision_id,"
                    "paragraph_no,char_start,char_end,parser_version,generation,"
                    "body_sha256,passage_sha256,content,state,created_at) "
                    "VALUES (?,?,'atomic_memory',?,?,?,?,?,?,'p1',1,?,?,?,'active',?)",
                    (passage_id, persona_id, atom_id, atom_id, revision_id,
                     int(para["paragraph_no"]), int(para["char_start"]), int(para["char_end"]),
                     body_sha, _sha(str(para["content"])), str(para["content"]), now),
                )
                rows.append({
                    "passage_id": passage_id, "persona_id": persona_id,
                    "source_kind": "atomic_memory", "entity_id": atom_id,
                    "revision_id": revision_id, "paragraph_no": int(para["paragraph_no"]),
                    "parser_version": "p1", "generation": 1,
                    "tokens": fts.tokenized(str(para["content"])),
                })
        with tx(conn):
            fts.replace_revision(conn, rows)
    finally:
        conn.close()


def _add_cue(settings, persona_id: str, atom_id: str, revision_id: str, vector: list[float]) -> None:
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_recall_cue_embeddings "
                "(persona_id,atomic_memory_id,revision_id,cue_no,cue_text_sha256,"
                "model,dimensions,vector_json,recipe_version,created_at) "
                "VALUES (?,?,?,1,?,'test-embed',?,?,'r1',?)",
                (persona_id, atom_id, revision_id, _sha("cue"), len(vector),
                 json.dumps(vector), utcnow_iso()),
            )
    finally:
        conn.close()


def _source(atom_id: str, revision_id: str, content: str, event_date: str = "2026-11-22"):
    return {
        "source_kind": "atomic_memory", "entity_id": atom_id,
        "atomic_memory_id": atom_id, "revision_id": revision_id,
        "title": "[work] 2026-11-22", "body": content,
        "body_sha256": _sha(content), "event_date": event_date,
    }


# ─────────────────────────────────────────────────────────────
# 三路提名
# ─────────────────────────────────────────────────────────────


def test_fts_hits_returns_current_content_and_skips_stale_revision(client, settings):
    pid, domains = _persona(client, settings, "四路 FTS")
    atom, revision = _insert_atomic(
        settings, pid, domain_id=domains["work"], content="首尔服务器上的召回索引联调。")
    _index_atomic(settings, pid, atom, revision, "首尔服务器上的召回索引联调。")

    conn = connect(settings.db_path)
    try:
        hits = dret.fts_hits(conn, pid, [_source(atom, revision, "首尔服务器上的召回索引联调。")],
                             "首尔 联调")
        assert hits, "FTS 应当命中已索引的原子记忆"
        assert hits[0]["paragraph_no"] == 1
        assert "首尔服务器" in hits[0]["content"], "正文取当前权威内容"
        # 旧修订（快照 revision 不一致）不得提名。
        stale = dret.fts_hits(conn, pid, [_source(atom, "rev_other", "首尔服务器上的召回索引联调。")],
                              "首尔 联调")
        assert stale == []
    finally:
        conn.close()


def test_cue_hits_uses_raw_cosine_and_maps_to_memory(client, settings):
    pid, domains = _persona(client, settings, "四路 Cue")
    atom, revision = _insert_atomic(
        settings, pid, domain_id=domains["work"],
        content="第一段背景。\n\n首尔联调那天下了雨。", cues=("首尔联调",))
    _add_cue(settings, pid, atom, revision, [1.0, 0.0])
    src = _source(atom, revision, "第一段背景。\n\n首尔联调那天下了雨。")

    conn = connect(settings.db_path)
    try:
        hits = dret.cue_hits(conn, pid, [src], [1.0, 0.0], "test-embed")
        assert len(hits) == 1 and hits[0]["source"]["entity_id"] == atom
        assert hits[0]["score"] == 1.0
        # 线索对应第 2 段（词面更近），不是永远落第 1 段。
        assert hits[0]["paragraph_no"] == 2
        # 正交向量原始余弦 0.0 < 0.55：不得提名（旧映射尺度会是 0.5，仍不够，
        # 但 0.55 门槛在映射尺度上会误放行 0.1 的余弦）。
        assert dret.cue_hits(conn, pid, [src], [0.0, 1.0], "test-embed") == []
        assert dret.cue_hits(conn, pid, [src], [1.0, 0.0], "other-model") == []
    finally:
        conn.close()


def test_entity_hits_matches_entity_and_month(client, settings):
    pid, domains = _persona(client, settings, "四路实体")
    atom, revision = _insert_atomic(
        settings, pid, domain_id=domains["work"], content="和文华苑物业谈定金。",
        event_date="2026-11-03", entities=("文华苑",))
    conn = connect(settings.db_path)
    try:
        src = dret.load_snapshot(conn, settings, persona_id=pid)["sources"][0]
        by_entity = dret.entity_hits(conn, pid, [src], "文华苑的定金怎么说的？")
        assert [h["source"]["entity_id"] for h in by_entity] == [atom]
        by_date = dret.entity_hits(conn, pid, [src], "2026年11月那件事")
        assert [h["source"]["entity_id"] for h in by_date] == [atom]
        assert dret.entity_hits(conn, pid, [src], "完全不相关的问题") == []
        assert dret.entity_hits(conn, pid, [src], "2026年12月那件事") == []
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────
# 四路融合与保底席位
# ─────────────────────────────────────────────────────────────


def _hit(kind: str, entity: str, para: int, *, score: float = 0.5, rev: str = "rev1"):
    body = "正文内容。"
    return {
        "source": {"source_kind": kind, "entity_id": entity, "revision_id": rev,
                   "title": "标题", "body": body},
        "paragraph_no": para, "content": body, "score": score,
    }


def test_rrf_merge_paths_accumulates_across_four_paths():
    keyword = [_hit("atomic_memory", "m1", 1), _hit("atomic_memory", "m2", 1)]
    cue = [_hit("atomic_memory", "m1", 1)]
    fused = drk.rrf_merge_paths({"keyword": keyword, "vector": [], "cue": cue, "entity": []})
    top = fused[0]
    assert top["key"][1] == "m1"
    assert top["paths"] == {"keyword", "cue"}
    assert top["rrf_score"] > fused[1]["rrf_score"]
    assert top["keyword_rank"] == 1 and top["cue_rank"] == 1
    # 兼容入口与两路融合等价。
    assert drk.rrf_merge_paths({"keyword": keyword, "vector": []})[0]["key"][1] == "m1"


def test_rerank_pool_protects_seats_from_cue_path():
    keyword = [_hit("batch", f"m{index}", 1) for index in range(30)]
    cue = [_hit("atomic_memory", "cue_only", 1)]
    retrieval = {"keyword": keyword, "vector": [], "cue": cue, "entity": [], "sources": []}
    fused = drk.rrf_merge_paths({path: retrieval[path] for path in drk.MERGE_PATHS})
    pool, _dropped = drk._rerank_pool(fused, retrieval)
    assert any(cand["key"][1] == "cue_only" for cand in pool), \
        "Cue 单路命中也要有保底席位，否则四路提名形同虚设"
    assert len(pool) <= drk.MAX_RERANK_CANDIDATES


def test_conservative_fallback_needs_two_paths_or_calibrated_gate():
    keyword = [_hit("atomic_memory", "m1", 1, score=0.9)]
    cue = [_hit("atomic_memory", "m1", 1, score=0.8)]
    fused = drk.rrf_merge_paths({"keyword": keyword, "cue": cue})
    settings = SimpleNamespace(recall_fallback_min_keyword_score=None,
                               recall_fallback_min_vector_score=None)
    # 两路共同命中：保守放行（不受未校准门槛影响）。
    picked = drk.conservative_fallback(settings, fused, {"keyword": keyword, "cue": cue})
    assert [c["selection"] for c in picked] == ["conservative_rrf"]

    # 单路 cue：没有任何校准过的门槛 → 不注入。
    cue_only = drk.rrf_merge_paths({"cue": cue})
    assert drk.conservative_fallback(settings, cue_only, {"cue": cue}) == []


# ─────────────────────────────────────────────────────────────
# 精排后冷却与 require_detail
# ─────────────────────────────────────────────────────────────


def _candidate(atom: str, revision: str, content: str, paragraph_no: int = 1):
    return {
        "key": ("atomic_memory", atom, revision, paragraph_no),
        "source": _source(atom, revision, content),
        "paragraph_no": paragraph_no,
        "content": content,
        "score": 0.9,
        "rrf_score": 0.03,
    }


def test_cooldown_drops_recent_turn_and_require_detail_bypasses(client, settings):
    pid, domains = _persona(client, settings, "冷却")
    content = "第一段内容。"
    atom, revision = _insert_atomic(
        settings, pid, domain_id=domains["work"], content=content)
    candidates = [_candidate(atom, revision, content)]

    cooled = drc.build_injection(
        settings, pid, candidates, max_chars=20000, threshold=0.65,
        cooldown_keys={("atomic_memory", atom, revision, 1)},
    )
    assert cooled["injected"] == []
    assert any(d["reason"] == "cooldown" for d in cooled["dropped"])

    # 追问原话：冷却不生效，仍注入。
    bypassed = drc.build_injection(
        settings, pid, candidates, max_chars=20000, threshold=0.65,
        cooldown_keys={("atomic_memory", atom, revision, 1)}, require_detail=True,
    )
    assert [u["source"]["entity_id"] for u in bypassed["injected"]] == [atom]


def test_recent_injected_keys_reads_last_five_turns(client, settings):
    pid, domains = _persona(client, settings, "冷却查询")
    content = "第一段内容。"
    atom, revision = _insert_atomic(settings, pid, domain_id=domains["work"], content=content)
    conv = client.post("/api/daily/conversations", json={"persona_id": pid, "title": "冷却"}).json()
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            for seq in range(1, 8):
                turn_id = f"turn_{seq}"
                msg_id = f"msg_{seq}"
                attempt_id = f"att_{seq}"
                # user_message_id 是 DEFERRABLE INITIALLY DEFERRED：先插回合、
                # 事务内后插源消息即可（反过来会被 turn_id 的即时外键挡住）。
                conn.execute(
                    "INSERT INTO daily_turns (id,conversation_id,idempotency_key,request_digest,"
                    "status,seq,user_message_id,created_at,updated_at) "
                    "VALUES (?,?,?,?,'completed',?,?,?,?)",
                    (turn_id, conv["id"], f"k{seq}", f"d{seq}", seq, msg_id, now, now))
                conn.execute(
                    "INSERT INTO daily_source_messages (id,conversation_id,turn_id,content,created_at) "
                    "VALUES (?,?,?,'u',?)", (msg_id, conv["id"], turn_id, now))
                conn.execute(
                    "INSERT INTO daily_turn_attempts (id,turn_id,attempt_no,status,"
                    "context_schema_version,created_at) VALUES (?,?,1,'completed','1',?)",
                    (attempt_id, turn_id, now))
                conn.execute(
                    "INSERT INTO daily_turn_context_items "
                    "(id,turn_id,attempt_id,ordinal,kind,payload_json,payload_sha256,"
                    "trust_class,material_role,source_kind,entity_id,revision_id,"
                    "paragraph_no,created_at,sent_at) "
                    "VALUES (?,?,?,0,'recalled_memory','{}','x','recalled_background',"
                    "'memory_background','atomic_memory',?,?,1,?,?)",
                    (f"ctx_{seq}", turn_id, attempt_id, atom, revision, now, now))
    finally:
        conn.close()

    keys = drc.recent_injected_keys(settings, conv["id"], "turn_8", turns=5)
    # 最近 5 个成功回合 = turn_7..turn_3，都注入了同一条；turn_1/turn_2 在窗口外。
    assert keys == {("atomic_memory", atom, revision, 1)}
    assert drc.recent_injected_keys(settings, conv["id"], "turn_8", turns=2) == keys
    # 本轮自己不算"最近回合"，但同一批历史仍在窗口里。
    assert drc.recent_injected_keys(settings, conv["id"], "turn_7", turns=5) == keys


def test_require_detail_markers():
    assert engine.require_detail("上次他原话是怎么说的？")
    assert engine.require_detail("当时说的具体内容给我看看")
    assert not engine.require_detail("2026年11月那件事")
    assert not engine.require_detail("今天天气不错")
    assert not engine.require_detail("")
