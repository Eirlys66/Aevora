"""主题回顾的版本、来源、索引和可见性必须同事务切换。"""
from __future__ import annotations

from contextlib import closing
import hashlib
import json

from ..clock import utcnow_iso
from ..db import connect, tx
from ..errors import Conflict
from ..ids import new_id
from . import daily_digest_store as store, daily_recall_fts, daily_recall_index as index
from .daily_nightly_execution import _write_atomic_source
from .daily_topic_review_selection import heads


def _prepare(settings, persona, tid, body):
    prepared = index.prepare_digest_index(settings, body)
    rev = new_id("dgrev")
    path = store._digest_path(persona, tid, rev)
    sha = store._write_digest_file(settings, path, body)
    if store._read_digest_file(settings, path, sha) != body:
        raise Conflict("新版摘要校验失败")
    return rev, path, sha, len(body), prepared


def _sources(conn, persona, domain, originals):
    carried = {}
    for tid, rev in originals.items():
        rows = conn.execute("""
            SELECT s.*,m.status,m.domain_id,m.current_revision_id,r.state
            FROM daily_topic_digest_atomic_sources s
            LEFT JOIN daily_atomic_memories m ON m.id=s.atomic_memory_id AND m.persona_id=s.persona_id
            LEFT JOIN daily_atomic_memory_revisions r ON r.id=s.atomic_revision_id
              AND r.atomic_memory_id=m.id AND r.persona_id=m.persona_id
            WHERE s.digest_revision_id=?
        """, (rev,)).fetchall()
        if not rows:
            raise Conflict("摘要缺少来源")
        for s in rows:
            if (s["persona_id"] != persona or s["topic_id"] != tid or s["domain_id"] != domain
                    or s["status"] != "active" or s["state"] != "current"
                    or s["current_revision_id"] != s["atomic_revision_id"]):
                raise Conflict("摘要来源已变化或超出当前域")
            key = (s["atomic_memory_id"], s["atomic_revision_id"])
            if key not in carried or s["disposition"] == "cited":
                carried[key] = s
    return carried


def _install(conn, settings, persona, head, artifact, sources, prompt, now):
    rev, path, sha, size, prepared = artifact
    tid = head["id"]
    conn.execute("UPDATE daily_topic_digest_revisions SET state='superseded' WHERE id=?", (head["rev"],))
    conn.execute("""
        INSERT INTO daily_topic_digest_revisions
        (id,digest_id,persona_id,topic_id,revision_no,title,relative_path,sha256,body_chars,
         state,model_role,prompt_version,edit_actor,created_at)
        VALUES(?,?,?,?,?,?,?,?,?,'current','nightly_processing',?,'nightly',?)
    """, (rev, head["digest"], persona, tid, head["revision_no"]+1, head["name"], path, sha, size, prompt, now))
    conn.execute("UPDATE daily_topic_digests SET current_revision_id=?,updated_at=? WHERE id=?",
                 (rev, now, head["digest"]))
    conn.execute("UPDATE daily_topics SET status='active',updated_at=? WHERE id=?", (now, tid))
    for (mid, rid), src in sources.items():
        _write_atomic_source(conn, rev, persona, tid, mid, rid, src["disposition"],
                             src["digest_revision_id"], src["coverage_basis"], now)
    index.publish_digest_index_tx(conn, settings, prepared, persona_id=persona, topic_id=tid,
                                  digest_id=head["digest"], revision_id=rev, sha=sha)


def _aliases(conn, tid):
    raw = conn.execute("SELECT aliases_json FROM daily_topics WHERE id=?", (tid,)).fetchone()[0]
    return json.loads(raw or "[]")


def _alias_hash(names):
    return hashlib.sha256(json.dumps(names).encode()).hexdigest()


def _merge(conn, settings, persona, topics, artifact, receipt, now):
    primary, *others = topics
    tid = primary["id"]
    originals = {t["id"]: t["rev"] for t in topics}
    sources = _sources(conn, persona, primary["domain_id"], originals)
    _install(conn, settings, persona, primary, artifact, sources, "weekly-review-v1", now)
    names = _aliases(conn, tid)
    receipt.update(output=artifact[0], inputs=originals, alias_count=len(names), moved=[])
    for other in others:
        oid = other["id"]
        for name in [other["name"], *_aliases(conn, oid)]:
            if name not in names:
                names.append(name)
        for a in conn.execute("SELECT id,current_revision_id,absorbed_in_revision FROM daily_atomic_memories "
                              "WHERE persona_id=? AND topic_id=? AND status='active'", (persona, oid)).fetchall():
            if (a["id"], a["current_revision_id"]) not in sources:
                raise Conflict("不能归档仍有未承接材料的主题")
            receipt["moved"].append([a["id"], a["current_revision_id"], oid, a["absorbed_in_revision"]])
            conn.execute("UPDATE daily_atomic_memories SET topic_id=?,absorbed_in_revision=?,updated_at=? WHERE id=?",
                         (tid, artifact[0], now, a["id"]))
        conn.execute("UPDATE daily_topics SET status='archived',updated_at=? WHERE id=?", (now, oid))
        conn.execute("UPDATE daily_recall_passages SET state='superseded' WHERE source_kind='topic_digest' "
                     "AND entity_id=?", (other["digest"],))
        daily_recall_fts.delete_entity(conn, source_kind="topic_digest", entity_id=other["digest"])
    receipt["aliases_hash"] = _alias_hash(names)
    if others:
        conn.execute("UPDATE daily_topics SET aliases_json=? WHERE id=?", (json.dumps(names, ensure_ascii=False), tid))


def _check(conn, persona, group):
    for t in group:
        row = heads(conn, persona, topic=t["id"]).fetchone()
        if not row or any(row[k] != t[k] for k in row.keys()):
            raise Conflict("回顾期间主题已更新或被召回")
    if conn.execute("SELECT 1 FROM daily_nightly_runs WHERE persona_id=? AND status IN ('planning','executing')",
                    (persona,)).fetchone():
        raise Conflict("夜间规划仍在运行")


def append_result(conn, run_id, receipt, now):
    changed = conn.execute("UPDATE daily_topic_reviews SET results_json=json_insert(results_json,'$[#]',json(?)),"
                           "updated_at=? WHERE id=? AND status='running' AND json_array_length(results_json)<3",
                           (json.dumps(receipt), now, run_id)).rowcount
    if not changed:
        raise Conflict("回顾轮次已失效")


def publish(settings, persona, run_id, group, receipt, selected, body):
    # 正文准备前先拒绝明显已过期的结果，最终写事务再复核一次。
    if selected:
        with closing(connect(settings.db_path)) as conn:
            _check(conn, persona, group)
            _sources(conn, persona, group[0]["domain_id"], {t["id"]: t["rev"] for t in selected})
    artifact = _prepare(settings, persona, group[0]["id"], body) if selected else None
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        _check(conn, persona, group)
        if selected:
            _merge(conn, settings, persona, selected, artifact, receipt, now)
        append_result(conn, run_id, receipt, now)


def undo(settings, persona, run_id, output):
    """整体撤销一次回顾。按原文发布恢复版，任何一方已变化则拒绝覆盖。"""
    with closing(connect(settings.db_path)) as conn:
        run = conn.execute("SELECT results_json FROM daily_topic_reviews WHERE id=? AND persona_id=? "
                           "AND status!='running'", (run_id, persona)).fetchone()
        results = json.loads(run[0]) if run else []
        entry = next((r for r in results if r.get("output") and r["output"] == output), None)
        if not entry or entry.get("undone_at"):
            raise Conflict("找不到可撤销的回顾")
        primary = entry["primary"]
        prepared = {}
        for tid, rev in entry["inputs"].items():
            old = conn.execute("SELECT relative_path,sha256 FROM daily_topic_digest_revisions "
                               "WHERE id=? AND persona_id=? AND topic_id=?", (rev, persona, tid)).fetchone()
            if not old:
                raise Conflict("缺少原始版本")
            body = store._read_digest_file(settings, old["relative_path"], old["sha256"])
            prepared[tid] = _prepare(settings, persona, tid, body)
        now = utcnow_iso()
        with tx(conn):
            latest = conn.execute("SELECT results_json FROM daily_topic_reviews WHERE id=?", (run_id,)).fetchone()
            if not latest or latest[0] != run[0]:
                raise Conflict("回顾记录已变化")
            if conn.execute("SELECT 1 FROM daily_nightly_runs WHERE persona_id=? AND status IN ('planning','executing')",
                            (persona,)).fetchone():
                raise Conflict("夜间规划仍在运行")
            names = _aliases(conn, primary)
            if _alias_hash(names) != entry["aliases_hash"]:
                raise Conflict("别名已被修改")
            for tid, rev in entry["inputs"].items():
                head = heads(conn, persona, topic=tid, status="active" if tid == primary else "archived").fetchone()
                if not head or head["rev"] != (output if tid == primary else rev):
                    raise Conflict("回顾后主题已变化")
                sources = _sources(conn, persona, head["domain_id"], {tid: rev})
                _install(conn, settings, persona, head, prepared[tid], sources, "weekly-undo-v1", now)
            for mid, rid, oid, old_pointer in entry["moved"]:
                if not conn.execute("UPDATE daily_atomic_memories SET topic_id=?,absorbed_in_revision=?,updated_at=? "
                                    "WHERE id=? AND current_revision_id=? AND topic_id=? AND absorbed_in_revision=?",
                                    (oid, old_pointer, now, mid, rid, primary, output)).rowcount:
                    raise Conflict("归属已变化")
            conn.execute("UPDATE daily_topics SET aliases_json=? WHERE id=?",
                         (json.dumps(names[:entry["alias_count"]], ensure_ascii=False), primary))
            entry.update(undone_at=now, restored={k: v[0] for k, v in prepared.items()})
            conn.execute("UPDATE daily_topic_reviews SET results_json=?,updated_at=? WHERE id=?",
                         (json.dumps(results), now, run_id))
            return entry["restored"]
