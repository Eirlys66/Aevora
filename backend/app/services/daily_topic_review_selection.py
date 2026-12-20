"""Weekly shortlist. Scores nominate peers only, never authorize merging."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from itertools import combinations
import json
import math

from . import daily_digest_store, daily_recall_index as index
from .daily_nightly_candidates import _terms
from ..errors import ServiceUnavailable

DUPLICATE = 0.80
IDLE_RELATED = 0.78
LONG_RELATED = 0.85
RELATED = IDLE_RELATED
MAX_GROUPS = 3
MAX_PEERS = 3
MAX_LONG_ONLY_GROUPS = 1
LONG_CHARS = 3200
IDLE_DAYS = 60
COOLDOWN_DAYS = 30


def heads(conn, persona, *, topic=None, status="active"):
    sql = """
        SELECT t.id,t.name,t.domain_id,t.updated_at,d.id AS digest,d.updated_at AS digest_updated,
               r.id AS rev,r.sha256,r.relative_path,r.revision_no,r.created_at,r.prompt_version,
               s.last_recalled_at
        FROM daily_topics t
        JOIN daily_personas p ON p.id=t.persona_id AND p.status='active'
        JOIN daily_domains dom ON dom.id=t.domain_id AND dom.persona_id=t.persona_id
        JOIN daily_topic_digests d ON d.topic_id=t.id AND d.persona_id=t.persona_id
        JOIN daily_topic_digest_revisions r ON r.id=d.current_revision_id AND r.digest_id=d.id
             AND r.persona_id=t.persona_id AND r.topic_id=t.id
        LEFT JOIN daily_recall_state s ON s.source_kind='topic_digest' AND s.entity_id=d.id
             AND s.persona_id=t.persona_id
        WHERE t.persona_id=? AND t.status=? AND t.nightly_locked=0 AND t.origin='model'
          AND dom.status='active' AND COALESCE(dom.system_key,'')!='private'
          AND d.status='ok' AND r.state='current' AND COALESCE(r.edit_actor,'nightly')='nightly'
          AND NOT EXISTS (SELECT 1 FROM daily_topic_digest_revisions h
                          WHERE h.topic_id=t.id AND h.edit_actor='owner')
          AND NOT EXISTS (SELECT 1 FROM daily_topic_digest_file_sources f WHERE f.digest_revision_id=r.id)
          AND EXISTS (SELECT 1 FROM daily_topic_digest_atomic_sources a
                      WHERE a.digest_revision_id=r.id AND a.topic_id=t.id AND a.persona_id=t.persona_id)
    """
    if topic is not None:
        return conn.execute(sql + " AND t.id=?", (persona, status, topic))
    return conn.execute(sql + " ORDER BY t.id", (persona, status))


def _time(value):
    dt = datetime.fromisoformat(value)
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _vectors(conn, persona, model):
    vectors = defaultdict(list)
    if not model:
        return vectors
    for row in conn.execute("""
        SELECT p.revision_id,p.entity_id,p.body_sha256,e.dimensions,e.vector_json
        FROM daily_recall_passages p JOIN daily_recall_passage_embeddings e
          ON e.passage_id=p.id AND e.passage_sha256=p.passage_sha256
        JOIN daily_topic_digests d ON d.id=p.entity_id AND d.current_revision_id=p.revision_id
          AND d.persona_id=p.persona_id AND d.topic_id=p.topic_id
        WHERE p.persona_id=? AND p.source_kind='topic_digest' AND p.state='active'
          AND p.parser_version=? AND e.recipe_version=? AND e.model=?
        """, (persona, index.PARSER_VERSION, index.EMBED_RECIPE_VERSION, model)):
        try:
            vector = [float(x) for x in json.loads(row["vector_json"])]
            norm = math.hypot(*vector)
            if len(vector) == row["dimensions"] and norm and math.isfinite(norm):
                vectors[row["entity_id"], row["revision_id"], row["body_sha256"]].append(
                    tuple(x / norm for x in vector))
        except (TypeError, ValueError, OverflowError):
            continue
    return vectors


def similarity(left, right):
    if left["sha256"] == right["sha256"]:
        return 1.0
    scores = (math.sumprod(a, b) for a in left["vectors"] for b in right["vectors"] if len(a) == len(b))
    score = max(scores, default=None)
    if score is not None:
        return score
    # 无可比较的当前向量时，仅用正文词项的二元余弦，不混用不同模型或旧版索引。
    a, b = left["terms"], right["terms"]
    return len(a & b) / math.sqrt(len(a) * len(b)) if a and b else 0.0


def _history(conn, persona, now):
    reviewed, cooling = set(), set()
    for row in conn.execute("SELECT results_json,created_at FROM daily_topic_reviews WHERE persona_id=?", (persona,)):
        for item in json.loads(row["results_json"]):
            if item["action"] == "failed":
                continue
            reviewed.add(tuple(sorted(item["versions"].values())))
            if item.get("restored"):
                reviewed.add(tuple(sorted(item["restored"].values())))
            if item.get("output") and not item.get("undone_at"):
                if _time(row["created_at"]) > now - timedelta(days=COOLDOWN_DAYS):
                    cooling.add(item["primary"])
                # 已沉淀的同一版不能因为仍超长而被每月重复改写。
                if item["action"] == "distill":
                    reviewed.add((item["output"],))
    return reviewed, cooling


def _thresholds(settings) -> tuple[float, float, float]:
    dup_thr = float(getattr(settings, "topic_review_duplicate_min_cosine", DUPLICATE))
    idle_rel_thr = float(getattr(settings, "topic_review_idle_related_min_cosine", IDLE_RELATED))
    long_thr = float(getattr(settings, "topic_review_long_min_cosine", LONG_RELATED))
    return dup_thr, idle_rel_thr, long_thr


def _is_long(item) -> bool:
    return len(item["body"]) > LONG_CHARS


def _pair_dup_threshold(left, right, dup_thr: float, long_thr: float) -> float:
    """只要涉及超长主题，重复提名门槛取更高一档，防止将泛相关短篇误拉进大长篇。"""
    if _is_long(left) or _is_long(right):
        return max(dup_thr, long_thr)
    return dup_thr


def _pair_related_threshold(primary, other, idle_rel_thr: float, long_thr: float) -> float:
    """超长主题附带拉关联使用更高的 long_thr；长期沉寂主题使用 idle_rel_thr。"""
    if _is_long(primary) or _is_long(other):
        return long_thr
    return idle_rel_thr


def select_groups(conn, settings, persona, now):
    reviewed, cooling = _history(conn, persona, now)
    dup_thr, idle_rel_thr, long_thr = _thresholds(settings)
    min_edge = min(dup_thr, idle_rel_thr, long_thr)
    vectors = _vectors(conn, persona, index._embedding_model_id(settings))
    domains = defaultdict(list)
    for row in heads(conn, persona):
        try:
            body = daily_digest_store._read_digest_file(settings, row["relative_path"], row["sha256"])
            if not body.strip() or len(body) > settings.topic_digest_body_chars:
                continue
        except ServiceUnavailable:
            continue
        times = [row[k] for k in ("updated_at", "digest_updated", "created_at", "last_recalled_at") if row[k]]
        try:
            idle = max(map(_time, times)) <= now - timedelta(days=IDLE_DAYS)
        except ValueError:
            idle = False
        domains[row["domain_id"]].append(dict(row, body=body, terms=_terms(body), idle=idle,
            vectors=vectors.get((row["digest"], row["rev"], row["sha256"]), ())))
    candidates = []
    for rows in domains.values():
        neighbors = defaultdict(list)
        for a, b in combinations(rows, 2):
            score = similarity(a, b)
            if score >= min_edge:
                neighbors[a["id"]].append((score, b))
                neighbors[b["id"]].append((score, a))
        for primary in rows:
            tid = primary["id"]
            matches = sorted(neighbors[tid], key=lambda x: (-x[0], x[1]["id"]))
            dup_scores = [s for s, other in matches if s >= _pair_dup_threshold(primary, other, dup_thr, long_thr)]
            duplicate = bool(dup_scores)
            top_dup = dup_scores[0] if dup_scores else -1.0
            reasons = []
            if duplicate:
                reasons.append("duplicate")
            if tid not in cooling:
                if primary["idle"]:
                    reasons.append("idle")
                if _is_long(primary):
                    reasons.append("long")
            if not reasons:
                continue
            # 优先级：重复组永远排在最前（按最高重复分降序），其次多原因/沉寂，最后纯超长单篇。
            candidates.append((not duplicate, -top_dup, -len(reasons), tid, reasons, primary, matches))
    seen_revisions = {rev for versions in reviewed for rev in versions}
    used, reserved, result = set(), set(), []
    long_only_count = 0
    for _, _, _, tid, reasons, primary, matches in sorted(candidates):
        if tid in used or tid in reserved:
            continue
        available = []
        for score, other in matches:
            if other["id"] in used or other["id"] in reserved:
                continue
            is_dup_peer = score >= _pair_dup_threshold(primary, other, dup_thr, long_thr)
            is_rel_peer = (
                score >= _pair_related_threshold(primary, other, idle_rel_thr, long_thr)
                and tid not in cooling
                and other["id"] not in cooling
            )
            if is_dup_peer or is_rel_peer:
                available.append((score, other))
        has_dup_peer = any(
            score >= _pair_dup_threshold(primary, other, dup_thr, long_thr)
            for score, other in available
        )
        # 旧组不拆开重审，但新版本缺少重复对象时可借用尚未送审的旧成员。
        if primary["rev"] not in seen_revisions and not has_dup_peer:
            peer = next(
                (
                    (score, other) for score, other in matches
                    if score >= _pair_dup_threshold(primary, other, dup_thr, long_thr)
                    and other["id"] in reserved and other["id"] not in used
                ),
                None,
            )
            if peer:
                available.insert(0, peer)
                has_dup_peer = True
        if not has_dup_peer:
            reasons = [reason for reason in reasons if reason != "duplicate"]
        if not reasons:
            continue
        is_long_only = reasons == ["long"]
        if is_long_only and long_only_count >= MAX_LONG_ONLY_GROUPS:
            continue
        group = [primary, *(other for _, other in available[:MAX_PEERS])]
        if tuple(sorted(t["rev"] for t in group)) in reviewed:
            # 已看过的组合仍占用成员，避免拆开或调换主次后重复送审。
            reserved.update(t["id"] for t in group)
            continue
        used.update(t["id"] for t in group)
        if is_long_only:
            long_only_count += 1
        result.append((reasons, group))
        if len(result) >= MAX_GROUPS:
            break
    return result
