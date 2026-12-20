"""夜间规划限定本次模型对话的主题正文证据，不写召回记录或原子查看快照。"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from itertools import chain

from ..errors import Conflict, InvalidRequest, ServiceUnavailable
from . import daily_digest_store

PREVIEW = 600
MAX_CANDIDATES = 3
_WORD = re.compile(r"(?=([\u3400-\u9fff]{2}))|[a-z0-9_]{2,}")
_STOP = {"我们", "他们", "这个", "那个", "已经", "还是", "没有", "可以", "一个", "后来", "之前", "现在"}


def _terms(text):
    return {m[1] or m[0] for m in _WORD.finditer(text.casefold())} - _STOP


def _rows(conn, persona, domain, topic=None):
    sql = """
        SELECT t.id,t.name,t.aliases_json,t.scope_desc,g.current_revision_id AS rev,
               r.sha256,r.relative_path
        FROM daily_topics t
        JOIN daily_domains d ON d.id=t.domain_id AND d.persona_id=t.persona_id
        JOIN daily_topic_digests g ON g.topic_id=t.id AND g.persona_id=t.persona_id
        LEFT JOIN daily_topic_digest_revisions r ON r.id=g.current_revision_id
            AND r.digest_id=g.id AND r.persona_id=t.persona_id AND r.topic_id=t.id
            AND r.state='current' AND g.status='ok'
        WHERE t.persona_id=? AND t.domain_id=? AND t.status='active' AND t.nightly_locked=0
            AND d.status='active' AND COALESCE(d.system_key,'')!='private'
    """
    if topic is not None:
        return conn.execute(sql + " AND t.id=?", (persona, domain, topic))
    return conn.execute(sql + " ORDER BY t.updated_at DESC,t.id", (persona, domain))


def _body(settings, row):
    if not row["relative_path"] or not row["sha256"]:
        return None
    try:
        return daily_digest_store._read_digest_file(settings, row["relative_path"], row["sha256"])
    except ServiceUnavailable:
        return None


def _excerpt(body, terms):
    """定位相关段，尽量保留下一段更正。长段以命中点附近为中心。"""
    if len(body) <= PREVIEW:
        return body
    paragraphs = re.finditer(r"[^\n]+", body)
    best = max(paragraphs, key=lambda p: len(terms & _terms(p[0])))
    start = best.start()
    if len(best[0]) > PREVIEW:
        positions = [m.start() for m in _WORD.finditer(best[0].casefold()) if (m[1] or m[0]) in terms]
        if positions:
            start += max(0, positions[0] - PREVIEW // 3)
    start = min(start, len(body) - PREVIEW)
    return body[start:start + PREVIEW]


def _version(row):
    return row["rev"], row["sha256"]


class TopicReview:
    """只记本轮展示过的版本与追加核读次数；重启规划时需重新查看。"""

    def __init__(self):
        self.seen = defaultdict(dict)
        self.expanded = set()

    def candidates(self, conn, settings, persona, domain, materials, *,
                   targets=(), groups=None, refresh=False, require_targets=False):
        if refresh:
            self.seen[domain].clear()
        queries = {mid: _terms(text) for mid, text in materials.items()}
        by_term = defaultdict(set)
        for mid, terms in queries.items():
            for term in terms:
                by_term[term].add(mid)
        best = defaultdict(list)
        incomplete = False
        rows = (_rows(conn, persona, domain) if queries else chain.from_iterable(
            _rows(conn, persona, domain, tid) for tid in sorted(targets)))
        for row in rows:
            tid = row["id"]
            body = _body(settings, row)
            if not body or not body.strip():
                if require_targets and tid in targets:
                    raise Conflict("目标摘要不可核验，请暂时保留材料")
                incomplete = True
                continue
            aliases = json.loads(row["aliases_json"] or "[]")
            labels = _terms(" ".join([row["name"], row["scope_desc"] or "", *map(str, aliases)]))
            scores = defaultdict(int)
            for term in labels | _terms(body):
                for mid in by_term.get(term, ()):
                    scores[mid] += 3 if term in labels else 1
            # inspect 按整批排名，保存前按提案分组，避免大组淹没小组。
            winners = {}
            for mid, score in scores.items():
                group = groups[mid] if groups else None
                winners[group] = max(winners.get(group, (0, "")), (score, mid))
            if tid in targets:
                winners[None] = (0, None)
            for group, (score, mid) in winners.items():
                entries = best[group]
                entries.append((score, row, body, mid))
                entries.sort(key=lambda entry: entry[0], reverse=True)
                del entries[MAX_CANDIDATES:]
        cards = []
        for _, row, body, mid in chain.from_iterable(best.values()):
            if len(cards) >= MAX_CANDIDATES:
                break
            tid = row["id"]
            if self.seen[domain].get(tid) == _version(row):
                continue
            self.seen[domain][tid] = _version(row)
            cards.append({"topic_id": tid, "name": row["name"], "revision_id": row["rev"],
                          "atomic_memory_id": mid, "excerpt": _excerpt(body, queries.get(mid, set())),
                          "truncated": len(body) > PREVIEW})
        return {"topic_candidates": cards, "incomplete": incomplete}

    def before_save(self, conn, settings, persona, domain, plans):
        self.check(conn, persona, domain)
        targets = {p["topic_id"] for p in plans if p["action"] == "assign_existing"}
        targets.difference_update(self.seen[domain])
        materials, groups = {}, {}
        for plan in plans:
            if plan["action"] != "create_topic":
                continue
            for ref in plan["atomic_refs"]:
                mid = ref["atomic_memory_id"]
                content = conn.execute(
                    "SELECT content FROM daily_atomic_memory_revisions WHERE id=? AND persona_id=? "
                    "AND atomic_memory_id=?", (ref["revision_id"], persona, mid)).fetchone()
                if not content or not content[0]:
                    raise Conflict("原子记忆版本不可读取")
                materials[mid] = " ".join((plan["title"], plan["scope_desc"], content[0]))
                groups[mid] = plan["topic_id"]
        if not materials and not targets:
            return None
        result = self.candidates(conn, settings, persona, domain, materials,
                                 targets=targets, groups=groups, require_targets=True)
        if result["topic_candidates"]:
            return {**result, "domain_id": domain, "saved_plan_items": [],
                    "review_required": "本次尚未保存。先核读补充候选，再完整提交本次计划。"}
        return None

    def expand(self, conn, settings, persona, domain, tid):
        if not isinstance(tid, str) or tid not in self.seen[domain]:
            raise InvalidRequest("只能追加核读本域已展示的候选主题")
        row = _rows(conn, persona, domain, tid).fetchone()
        if not row or _version(row) != self.seen[domain][tid]:
            raise Conflict("候选主题已变化，请重新 inspect_domain")
        key = (domain, tid, row["rev"])
        if key in self.expanded:
            raise InvalidRequest("此版本已追加核读过一次")
        body = _body(settings, row)
        if not body or not body.strip():
            raise Conflict("候选正文无法核验，请暂时保留材料")
        self.expanded.add(key)
        limit = int(settings.topic_digest_body_chars)
        return {"topic_id": tid, "revision_id": row["rev"], "body": body[:limit],
                "truncated": len(body) > limit}

    def check(self, conn, persona, domain):
        for tid, version in self.seen[domain].items():
            row = _rows(conn, persona, domain, tid).fetchone()
            if not row or _version(row) != version:
                raise Conflict("候选主题已变化，请重新 inspect_domain 核读后提交")
