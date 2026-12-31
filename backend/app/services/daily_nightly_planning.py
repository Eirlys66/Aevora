"""夜间主题巩固 · 第 1 步规划（Phase 2 / P2-C）：主对话模型自主翻抽屉制定计划。

唤醒主对话模型，注入极简总览卡片（跨夜公平轮转排序），开放夜间专用工具：
``inspect_domain`` / ``save_domain_plan`` / ``link_topics`` / ``finish_nightly_planning``，用受限工具循环
跑出当日计划，落库为 ``daily_nightly_plan_items``（``planned``）。

与 ``daily_nightly``（调度骨架）分离：本模块只做"规划层"的模型循环与工具实现，
不碰第 2 步执行（P2-D）与主题正文发布。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from typing import Any

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, InvalidRequest, NotFound, ServiceUnavailable
from ..ids import new_id
from ..model_profiles import get_chat_profile
from . import memory_prompts
from . import token_count
from .daily_nightly_candidates import TopicReview

log = logging.getLogger(__name__)

ROLE = "nightly_processing"

# 同域向量查重阈值（原始余弦，实验初值，待校准）。
RAW_COSINE_DUP_THRESHOLD = 0.72
# 14 天窗口：仅限制作为补充凑线材料的旧 standalone。
STANDALONE_WINDOW_DAYS = 14
# inspect_domain 单次取数上限（条）。
INSPECT_DEFAULT_LIMIT = 80
# inspect_domain 材料正文 Token 预算（字符近似，双限之二）。
TOKEN_BUDGET_CHARS = 24000
# 每域最多返回的已有主题卡片数（受 Token 预算约束）。
MAX_EXISTING_TOPIC_CARDS = 40
# Matches daily_nightly_plan_items.proposed_scope_desc and daily_topics.scope_desc.
MAX_TOPIC_SCOPE_CHARS = 40

_JSON_FENCE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)


def _raw_cosine(left: list[float], right: list[float]) -> float:
    """原始余弦相似度 [-1, 1]。区别于旧召回映射 `(cos+1)/2`。"""
    if len(left) != len(right) or not left:
        return 0.0
    dot = sum(a * b for a, b in zip(left, right))
    left_norm = math.sqrt(sum(v * v for v in left))
    right_norm = math.sqrt(sum(v * v for v in right))
    if left_norm == 0 or right_norm == 0:
        return 0.0
    return dot / (left_norm * right_norm)


# ── 总览卡片与跨夜公平轮转 ────────────────────────────────────────


def _last_rotated_domain_id(settings: Settings, persona_id: str) -> str | None:
    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            "SELECT last_rotated_domain_id FROM daily_nightly_runs "
            "WHERE persona_id=? ORDER BY run_date DESC LIMIT 1",
            (persona_id,),
        ).fetchone()
        return None if row is None or row["last_rotated_domain_id"] is None \
            else str(row["last_rotated_domain_id"])
    finally:
        conn.close()


def overview_card(settings: Settings, persona_id: str) -> dict[str, Any]:
    """生成极简总览卡片：按跨夜公平轮转顺序排列所有活跃非 private 域。"""
    conn = connect(settings.db_path)
    try:
        domains = conn.execute(
            "SELECT id, system_key, name FROM daily_domains "
            "WHERE persona_id=? AND status='active' "
            "AND (system_key IS NULL OR system_key != 'private') "
            "ORDER BY (system_key IS NULL), system_key, name, id",
            (persona_id,),
        ).fetchall()
        last = _last_rotated_domain_id(settings, persona_id)
        ordered: list[dict[str, Any]] = []
        for d in domains:
            did = str(d["id"])
            pending = int(conn.execute(
                "SELECT COUNT(*) FROM daily_atomic_memories "
                "WHERE persona_id=? AND domain_id=? AND status='active' AND triage_status='pending'",
                (persona_id, did),
            ).fetchone()[0])
            cutoff = (datetime.utcnow() - timedelta(days=STANDALONE_WINDOW_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
            standalone = int(conn.execute(
                "SELECT COUNT(*) FROM daily_atomic_memories "
                "WHERE persona_id=? AND domain_id=? AND status='active' AND triage_status='standalone' "
                "AND spoken_at >= ?",
                (persona_id, did, cutoff),
            ).fetchone()[0])
            topics = int(conn.execute(
                "SELECT COUNT(*) FROM daily_topics "
                "WHERE persona_id=? AND domain_id=? AND status='active' AND nightly_locked=0",
                (persona_id, did),
            ).fetchone()[0])
            active_atomics = int(conn.execute(
                "SELECT COUNT(*) FROM daily_atomic_memories "
                "WHERE persona_id=? AND domain_id=? AND status='active'",
                (persona_id, did),
            ).fetchone()[0])
            eligible = bool(topics > 0 or (pending > 0 and active_atomics >= 6))
            ordered.append({"id": did, "system_key": d["system_key"], "name": d["name"],
                            "pending": pending, "standalone": standalone, "topics": topics,
                            "active_atomics": active_atomics, "min_initial_atomics": 6,
                            "eligible_for_consolidation": eligible})
        # 跨夜轮转：把 last_rotated 之后的域提到前面（上次轮到它之后的域先来）。
        if last:
            idx = next((i for i, d in enumerate(ordered) if d["id"] == last), None)
            if idx is not None:
                ordered = ordered[idx + 1:] + ordered[:idx + 1]
        return {"persona_id": persona_id, "domains": ordered}
    finally:
        conn.close()


# ── inspect_domain：防饿死分页 + 容量双限 ──────────────────────────


def _domain_by_ref(conn, persona_id: str, domain: str) -> dict[str, Any] | None:
    """按 system_key / id / 名称 / 别名解析活跃非私密域。"""
    row = conn.execute(
        "SELECT id, system_key, name, normalized_name, aliases_json FROM daily_domains "
        "WHERE persona_id=? AND status='active' AND (system_key IS NULL OR system_key != 'private') "
        "AND (id=? OR system_key=? OR normalized_name=? OR name=?)",
        (persona_id, domain, domain, domain, domain),
    ).fetchone()
    if row is None:
        return None
    return dict(row)


def inspect_domain(
    settings: Settings, persona_id: str, run_id: str, domain: str, *,
    exclude_planned: set[tuple[str, str]] | None = None,
    limit: int = INSPECT_DEFAULT_LIMIT,
    topic_id: str | None = None, review: TopicReview | None = None,
) -> dict[str, Any]:
    """返回某域待分配材料（pending 优先 + 近 14 天 standalone 补充）+ 已有主题卡片。

    排除规则（规格书 5.2.1）：
    - 已进入本轮有效 ``daily_nightly_plan_items`` 的 ``(atomic_memory_id, revision_id)`` 立即排除；
    - 已归入主题且当前修订已处理过的原子记忆不再作为待分配材料返回。
    """
    conn = connect(settings.db_path)
    try:
        if not isinstance(domain, str) or not domain.strip():
            raise InvalidRequest("domain 必须是非空域 ID 或 system_key 字符串")
        d = _domain_by_ref(conn, persona_id, domain)
        if d is None:
            raise InvalidRequest(f"域不存在或不是活跃非私密域：{domain}")
        did = str(d["id"])
        if topic_id is not None:
            if review is None:
                raise InvalidRequest("追加核读需要本轮的候选记录")
            return review.expand(conn, settings, persona_id, did, topic_id)
        exclude = exclude_planned or set()

        # 先查已进入本轮计划单的本域 (atomic_memory_id, revision_id)，避免"先取再排除"
        # 导致后面材料取不到。pending 优先、standalone 补充，合并后总量受 limit 双限。
        planned_keys: set[tuple[str, str]] = set()
        for row in conn.execute(
            "SELECT atomic_refs_json FROM daily_nightly_plan_items "
            "WHERE persona_id=? AND run_id=? AND domain_id=? "
            "AND status IN ('planned','running','artifact_ready')",
            (persona_id, run_id, did),
        ).fetchall():
            try:
                for ref in json.loads(row["atomic_refs_json"] or "[]"):
                    mid = str(ref.get("atomic_memory_id", ""))
                    rev = str(ref.get("revision_id", ""))
                    if mid and rev:
                        planned_keys.add((mid, rev))
            except json.JSONDecodeError:
                continue

        # 调用方传入的 exclude 只保留属于本域的键（跨域键不应扩大本域取数窗口）。
        for mid, rev in exclude:
            mid, rev = str(mid), str(rev)
            if (mid, rev) in planned_keys:
                continue
            dom = conn.execute(
                "SELECT 1 FROM daily_atomic_memories WHERE id=? AND persona_id=? AND domain_id=?",
                (mid, persona_id, did),
            ).fetchone()
            if dom is not None:
                planned_keys.add((mid, rev))

        # 统一按 spoken_at ASC, id ASC 取数（pending 优先），总量受 limit 约束。
        # 取数窗口 = limit + 本域已排除量，避免"先取满 limit 再排除"导致后续材料取不到。
        cutoff = (datetime.utcnow() - timedelta(days=STANDALONE_WINDOW_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
        fetch_limit = max(1, min(limit, 200)) + len(planned_keys)
        rows = conn.execute(
            "SELECT m.id, m.current_revision_id, m.spoken_at, m.topic_id, m.triage_status "
            "FROM daily_atomic_memories m "
            "WHERE m.persona_id=? AND m.domain_id=? AND m.status='active' "
            "AND (m.triage_status='pending' OR "
            "     (m.triage_status='standalone' AND m.spoken_at >= ?)) "
            "ORDER BY (m.triage_status='pending') DESC, m.spoken_at ASC, m.id ASC "
            "LIMIT ?",
            (persona_id, did, cutoff, fetch_limit),
        ).fetchall()

        materials: list[dict[str, Any]] = []
        seen: set[str] = set()
        token_budget = TOKEN_BUDGET_CHARS
        for r in rows:
            mid = str(r["id"])
            rev = str(r["current_revision_id"]) if r["current_revision_id"] else None
            if rev is None:
                continue
            if (mid, rev) in planned_keys:
                continue
            if mid in seen:
                continue
            if len(materials) >= min(limit, 200):
                break  # 硬上限：排除后不超过 limit 条。
            seen.add(mid)
            content = _revision_content(conn, rev)
            token_budget -= len(content)
            if token_budget < 0:
                break  # 容量双限：超出 Token 预算停止补充。
            materials.append({
                "atomic_memory_id": mid, "revision_id": rev,
                "spoken_at": r["spoken_at"], "kind": str(r["triage_status"]),
                "content": content, "topic_id": r["topic_id"],
            })

        topics = conn.execute(
            "SELECT id, name, normalized_name, scope_desc, aliases_json FROM daily_topics "
            "WHERE persona_id=? AND domain_id=? AND status='active' AND nightly_locked=0 ORDER BY updated_at DESC LIMIT ?",
            (persona_id, did, MAX_EXISTING_TOPIC_CARDS),
        ).fetchall()
        topic_cards = [{
            "topic_id": str(t["id"]), "name": t["name"],
            "aliases": json.loads(t["aliases_json"] or "[]"),
            "scope_desc": t["scope_desc"],
        } for t in topics]

        # 持久化展示快照：记录本次展示给模型的 (atomic_memory_id → revision_id)，
        # 供 save_domain_plan 在提交事务里核对"模型实际看过的版本"，防止冻结到
        # 展示之后又被修改的新修订。
        _record_inspected_snapshot(conn, persona_id, run_id, did,
                                   [(m["atomic_memory_id"], m["revision_id"]) for m in materials])

        evidence = (review or TopicReview()).candidates(
            conn, settings, persona_id, did,
            {m["atomic_memory_id"]: m["content"] for m in materials}, refresh=True,
        ) if materials else {}
        return {"domain_id": did, "domain_name": d["name"], **evidence,
                "materials": materials, "existing_topics": topic_cards}
    finally:
        conn.close()


def _record_inspected_snapshot(
    conn, persona_id: str, run_id: str, domain_id: str,
    pairs: list[tuple[str, str]],
) -> None:
    """把 inspect 展示的材料修订快照合并写入 run 记录（{atomic_id: revision_id}）。"""
    if not pairs:
        return
    row = conn.execute(
        "SELECT inspected_snapshot_json FROM daily_nightly_runs WHERE id=? AND persona_id=?",
        (run_id, persona_id),
    ).fetchone()
    if row is None:
        return
    snapshot: dict[str, str] = {}
    try:
        snapshot = json.loads(row["inspected_snapshot_json"] or "{}")
    except json.JSONDecodeError:
        snapshot = {}
    if not isinstance(snapshot, dict):
        snapshot = {}
    for mid, rev in pairs:
        snapshot[str(mid)] = str(rev)
    conn.execute(
        "UPDATE daily_nightly_runs SET inspected_snapshot_json=?, updated_at=? "
        "WHERE id=? AND persona_id=?",
        (json.dumps(snapshot, ensure_ascii=False), utcnow_iso(), run_id, persona_id),
    )
    conn.commit()


def _read_inspected_snapshot(conn, persona_id: str, run_id: str) -> dict[str, str]:
    """读取 run 的 inspect 展示快照（{atomic_id: revision_id}），无则返回空字典。"""
    row = conn.execute(
        "SELECT inspected_snapshot_json FROM daily_nightly_runs WHERE id=? AND persona_id=?",
        (run_id, persona_id),
    ).fetchone()
    if row is None:
        return {}
    try:
        snapshot = json.loads(row["inspected_snapshot_json"] or "{}")
    except json.JSONDecodeError:
        return {}
    return snapshot if isinstance(snapshot, dict) else {}


def _revision_content(conn, revision_id: str) -> str:
    row = conn.execute(
        "SELECT content FROM daily_atomic_memory_revisions WHERE id=?", (revision_id,)
    ).fetchone()
    return str(row["content"]) if row else ""


# ── save_domain_plan：校验 + 名称占用全集检查 + 向量查重 + 落库 ────


def _normalize_name(name: str) -> str:
    import unicodedata
    text = unicodedata.normalize("NFKC", str(name or ""))
    return " ".join(text.split()).casefold()


def _name_occupants(conn, persona_id: str, run_id: str, domain_id: str) -> dict[str, list[dict[str, Any]]]:
    """同人格下全部唯一名占用者（活跃主题 + 归档 + 本轮已存 create_topic 计划单）。

    返回 ``{normalized_name: [占用者, ...]}``（列表形式，支持同名多处占用的歧义检测）。
    每个占用者含 ``topic_id / domain_id / status / name / scope_desc / topic_embedding``。
    """
    occupants: dict[str, list[dict[str, Any]]] = {}
    rows = conn.execute(
        "SELECT id, name, normalized_name, domain_id, status, aliases_json, "
        "scope_desc, topic_embedding, nightly_locked "
        "FROM daily_topics WHERE persona_id=?",
        (persona_id,),
    ).fetchall()
    for r in rows:
        tid = str(r["id"])
        for name in [r["name"]] + json.loads(r["aliases_json"] or "[]"):
            key = _normalize_name(name)
            if not key:
                continue
            occupants.setdefault(key, []).append({
                "topic_id": tid, "domain_id": str(r["domain_id"]),
                "status": str(r["status"]), "name": name, "nightly_locked": bool(r["nightly_locked"]),
                "scope_desc": r["scope_desc"],
                "topic_embedding": r["topic_embedding"],
            })
    # 本轮已保存未发布的 create_topic 计划单。
    plan_rows = conn.execute(
        "SELECT target_topic_id, proposed_title, domain_id FROM daily_nightly_plan_items "
        "WHERE persona_id=? AND run_id=? AND action='create_topic' AND status='planned'",
        (persona_id, run_id),
    ).fetchall()
    for r in plan_rows:
        if not r["proposed_title"]:
            continue
        key = _normalize_name(str(r["proposed_title"]))
        if not key:
            continue
        occupants.setdefault(key, []).append({
            "topic_id": str(r["target_topic_id"]), "domain_id": str(r["domain_id"]),
            "status": "planned", "name": str(r["proposed_title"]),
            "scope_desc": None, "topic_embedding": None,
        })
    return occupants


def _embed_text(settings: Settings, texts: list[str]) -> list[list[float]] | None:
    """事务外对标题/范围请求 embedding（原始向量）。档案缺失/失败返回 None。"""
    from .daily_recall_shared import _request_embeddings
    try:
        profile = get_chat_profile(settings, "embedding")
        if not profile.get("model"):
            return None
        return _request_embeddings(profile, texts)
    except Exception:  # noqa: BLE001 — 向量缺失只影响查重，不阻断规划
        log.warning("夜间规划向量请求失败，跳过同域向量查重", exc_info=True)
        return None


def _existing_topic_vectors(conn, persona_id: str, domain_id: str) -> list[tuple[str, list[float]]]:
    """同域已有主题的向量（仅返回能解析的）。"""
    out: list[tuple[str, list[float]]] = []
    rows = conn.execute(
        "SELECT id, topic_embedding FROM daily_topics "
        "WHERE persona_id=? AND domain_id=? AND status='active' AND nightly_locked=0 AND topic_embedding IS NOT NULL",
        (persona_id, domain_id),
    ).fetchall()
    for r in rows:
        try:
            vec = [float(v) for v in json.loads(r["topic_embedding"])]
            if vec:
                out.append((str(r["id"]), vec))
        except (ValueError, TypeError):
            continue
    return out


def _planned_topic_vectors(
    conn, persona_id: str, run_id: str, domain_id: str,
) -> list[tuple[str, list[float]]]:
    """本轮已保存（含本次请求尚未落库）的 create_topic 计划单向量（数值）。

    用于同域向量查重：此前保存的新提案也进入候选池，避免同夜重复建相似主题。
    """
    out: list[tuple[str, list[float]]] = []
    rows = conn.execute(
        "SELECT target_topic_id, topic_embedding FROM daily_nightly_plan_items "
        "WHERE persona_id=? AND run_id=? AND domain_id=? AND action='create_topic' "
        "AND topic_embedding IS NOT NULL",
        (persona_id, run_id, domain_id),
    ).fetchall()
    for r in rows:
        try:
            vec = [float(v) for v in json.loads(r["topic_embedding"])]
            if vec:
                out.append((str(r["target_topic_id"]), vec))
        except (ValueError, TypeError):
            continue
    return out


def _freeze_refs(
    conn, persona_id: str, domain_id: str, atomic_ids: list[str],
    snapshot: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """按数据库实际状态冻结引用：真实 current_revision_id + content_sha256。

    同时校验每条记忆确实属于该人格、该域、active、且 triage_status 为 pending 或 standalone
    （不信任模型提交的 ID，全部以数据库为准）。返回冻结引用列表。

    若传入 ``snapshot``（inspect 时展示给模型的 ``{atomic_id: revision_id}``），
    则不仅核对当前修订仍等于展示时的修订，还拒绝任何**不在展示快照里**的原子记忆
    （模型没看过的材料不能绑定进计划），防止"未展示给模型的材料"进入计划。
    """
    refs: list[dict[str, Any]] = []
    seen: set[str] = set()
    for aid in atomic_ids:
        aid = str(aid)
        if aid in seen:
            continue
        seen.add(aid)
        # 展示快照约束：snapshot 非 None 即启用。空快照（从未 inspect）时 aid 一定
        # 不在其中 → 一律拒绝，堵住"模型跳过查看直接保存计划"的漏洞。
        if snapshot is not None and aid not in snapshot:
            raise Conflict(f"原子记忆 {aid} 不在本次查看范围内，不能纳入计划")
        row = conn.execute(
            "SELECT m.id, m.current_revision_id, m.domain_id, m.status, m.triage_status, "
            "       r.content_sha256 "
            "FROM daily_atomic_memories m "
            "LEFT JOIN daily_atomic_memory_revisions r ON r.id = m.current_revision_id "
            "WHERE m.id=? AND m.persona_id=?",
            (aid, persona_id),
        ).fetchone()
        if row is None:
            raise InvalidRequest(f"原子记忆 {aid} 不存在或不属于当前人格")
        if str(row["domain_id"]) != domain_id:
            raise InvalidRequest(f"原子记忆 {aid} 不属于域 {domain_id}")
        if str(row["status"]) != "active":
            raise InvalidRequest(f"原子记忆 {aid} 已非 active，不能纳入计划")
        if str(row["triage_status"]) not in ("pending", "standalone"):
            raise InvalidRequest(f"原子记忆 {aid} 已处置（{row['triage_status']}），不能重复纳入")
        rev = str(row["current_revision_id"]) if row["current_revision_id"] else None
        if rev is None:
            raise InvalidRequest(f"原子记忆 {aid} 没有当前修订，无法冻结")
        # 核对展示快照：inspect 之后又被修改的新修订不能冻结。
        if snapshot and aid in snapshot and snapshot[aid] != rev:
            raise Conflict(
                f"原子记忆 {aid} 在查看后已被修改（{snapshot[aid]} → {rev}），"
                f"请重新查看后再提交"
            )
        sha = str(row["content_sha256"]) if row["content_sha256"] else ""
        refs.append({"atomic_memory_id": aid, "revision_id": rev, "content_sha256": sha})
    return refs


def _check_domain_initial_eligibility(conn, persona_id: str, domain_id: str) -> None:
    """无主题域需至少累计 6 条活跃原子记忆，才允许进入首次整理（建主题或 keep_standalone）。"""
    topic_cnt = int(conn.execute(
        "SELECT COUNT(*) FROM daily_topics WHERE persona_id=? AND domain_id=? AND status='active' AND nightly_locked=0",
        (persona_id, domain_id),
    ).fetchone()[0])
    if topic_cnt > 0:
        return
    atom_cnt = int(conn.execute(
        "SELECT COUNT(*) FROM daily_atomic_memories "
        "WHERE persona_id=? AND domain_id=? AND status='active'",
        (persona_id, domain_id),
    ).fetchone()[0])
    if atom_cnt < 6:
        raise InvalidRequest(
            f"当前域尚无主题，需至少累计 6 条原子记忆后才可整理（当前 {atom_cnt} 条）"
        )


def _validate_topic_target(conn, persona_id: str, topic_id: str) -> dict[str, Any]:
    """校验 assign_to_existing 的目标主题：必须属于本人格、非 private 域。"""
    row = conn.execute(
        "SELECT t.id, t.domain_id, d.system_key FROM daily_topics t "
        "JOIN daily_domains d ON d.id = t.domain_id "
        "WHERE t.id=? AND t.persona_id=? AND t.status='active' AND t.nightly_locked=0",
        (topic_id, persona_id),
    ).fetchone()
    if row is None:
        raise InvalidRequest(f"目标主题 {topic_id} 不存在、非活跃或不属于当前人格")
    if row["system_key"] == "private":
        raise InvalidRequest(f"不能把普通域记忆归入私密主题 {topic_id}")
    return {"topic_id": str(row["id"]), "domain_id": str(row["domain_id"])}


class PlanContractError(InvalidRequest):
    """Only fixed field paths and shape descriptions, safe for diagnostic logs."""


def _plan_arguments(assign, new_topics, keep):
    """Validate the nested tool contract before any DB or embedding work."""
    groups = []
    for name, value in (("assign_to_existing", assign), ("new_topics", new_topics)):
        value = [] if value is None else value
        if not isinstance(value, list):
            raise PlanContractError(f"{name} 必须是数组")
        for index, item in enumerate(value):
            path = f"{name}[{index}]"
            if not isinstance(item, dict):
                raise PlanContractError(f"{path} 必须是对象")
            ids = item.get("atomic_ids")
            if not isinstance(ids, list) or not ids:
                raise PlanContractError(f"{path}.atomic_ids 必须是非空 ID 数组；请使用 inspect_domain 返回的 atomic_memory_id")
            if any(not isinstance(aid, str) or not aid.strip() for aid in ids):
                raise PlanContractError(f"{path}.atomic_ids 每项必须是非空字符串 ID")
            field = "topic_id" if name == "assign_to_existing" else "title"
            if not isinstance(item.get(field), str) or not item[field].strip():
                raise PlanContractError(f"{path}.{field} 必须是非空字符串")
            if name == "new_topics":
                scope = item.get("scope_desc")
                if scope is not None and not isinstance(scope, str):
                    raise PlanContractError(f"{path}.scope_desc 必须是字符串或省略")
                length = len((scope or "").strip())
                if length > MAX_TOPIC_SCOPE_CHARS:
                    raise PlanContractError(
                        f"{path}.scope_desc 不得超过 {MAX_TOPIC_SCOPE_CHARS} 字（当前 {length} 字）；"
                        "请将范围说明压缩后重新提交，摘要正文留到执行阶段生成"
                    )
        groups.append(value)
    keep = [] if keep is None else keep
    if not isinstance(keep, list) or any(not isinstance(aid, str) or not aid.strip() for aid in keep):
        raise PlanContractError("keep_standalone 必须是字符串 ID 数组")
    if not any(groups) and not keep:
        raise PlanContractError("assign_to_existing、new_topics、keep_standalone 不能同时为空；有材料请填写明确去向，无材料请查看其他域或 finish_nightly_planning")
    return groups[0], groups[1], keep


def save_domain_plan(
    settings: Settings, persona_id: str, run_id: str, domain: str, *,
    assign_to_existing: list[dict[str, Any]] | None = None,
    new_topics: list[dict[str, Any]] | None = None,
    keep_standalone: list[str] | None = None,
    review: TopicReview | None = None,
) -> dict[str, Any]:
    """校验并落库一个域的处置计划（短事务 + 请求幂等 + 冻结真实版本）。

    ``assign_to_existing``: ``[{"topic_id": str, "atomic_ids": [str, ...]}]``
    ``new_topics``: ``[{"title": str, "scope_desc": str, "atomic_ids": [str, ...], "confirm_new": bool, "proposal_sha256": str}]``
    ``keep_standalone``: 保持 standalone 的 atomic_memory_id 列表。

    安全保证：
    - 全部 atomic_id / topic_id 以数据库为准校验（人格、域、状态、私密边界）；
    - 冻结真实 revision_id + content_sha256；
    - 整次提交包进短事务，任一失败全回滚；
    - 按 proposal_sha256 幂等：重复提交不产生重复计划单。
    """
    assign, new_tp, keep = _plan_arguments(assign_to_existing, new_topics, keep_standalone)
    if not isinstance(domain, str) or not domain.strip():
        raise PlanContractError("domain 必须是非空域 ID 或 system_key 字符串")

    conn = connect(settings.db_path)
    try:
        d = _domain_by_ref(conn, persona_id, domain)
        if d is None:
            raise InvalidRequest(f"域不存在或不是活跃非私密域：{domain}")
        did = str(d["id"])
        if new_tp or keep:
            _check_domain_initial_eligibility(conn, persona_id, did)

        # 1. 收集全部涉及的 atomic_id 并查重（跨目标互斥）。
        used: dict[str, str] = {}
        for item in assign:
            for aid in item.get("atomic_ids", []):
                if aid in used:
                    raise InvalidRequest(f"原子记忆 {aid} 同时出现在多个目标")
                used[str(aid)] = "assign"
        for item in new_tp:
            for aid in item.get("atomic_ids", []):
                if aid in used:
                    raise InvalidRequest(f"原子记忆 {aid} 同时出现在多个目标")
                used[str(aid)] = "new"
        for aid in keep:
            if aid in used:
                raise InvalidRequest(f"原子记忆 {aid} 同时出现在 keep_standalone 与主题计划中")
            used[str(aid)] = "standalone"

        # 2. 冻结真实引用（同时校验人格/域/状态 + 核对 inspect 展示快照）。
        snapshot = _read_inspected_snapshot(conn, persona_id, run_id)
        assign_refs: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
        for item in assign:
            tid = str(item.get("topic_id", ""))
            if not tid:
                raise InvalidRequest("assign_to_existing 缺少 topic_id")
            target = _validate_topic_target(conn, persona_id, tid)
            # 跨域限制：普通域记忆不能归入另一域的主题。
            if target["domain_id"] != did:
                raise InvalidRequest(
                    f"目标主题 {tid} 属于域 {target['domain_id']}，不能归入域 {did} 的记忆"
                )
            refs = _freeze_refs(conn, persona_id, did, item.get("atomic_ids", []), snapshot)
            assign_refs.append(({**item, "topic_id": tid, "target_domain_id": target["domain_id"]}, refs))

        new_refs: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
        for item in new_tp:
            refs = _freeze_refs(conn, persona_id, did, item.get("atomic_ids", []), snapshot)
            new_refs.append((item, refs))

        keep_refs: list[dict[str, Any]] = _freeze_refs(conn, persona_id, did, keep, snapshot)

        # 3. 名称占用全集检查 + 向量查重（事务外做向量请求）。
        occupants = _name_occupants(conn, persona_id, run_id, did)
        existing_vectors = _existing_topic_vectors(conn, persona_id, did)

        # 事务外预分配 stable topic id + 向量，供事务内落库。
        plan_items: list[dict[str, Any]] = []
        dup_candidates: list[dict[str, Any]] = []

        # 先处理 new_topics：名称消歧 + 向量查重 + confirm_new 绑定。
        # 请求内同名去重：先按标题归并。
        title_to_items: dict[str, list[tuple[dict[str, Any], list[dict[str, Any]]]]] = {}
        for item, refs in new_refs:
            norm = _normalize_name(str(item.get("title", "")))
            title_to_items.setdefault(norm, []).append((item, refs))

        for norm, group in title_to_items.items():
            first_item, first_refs = group[0]
            raw_title = str(first_item.get("title", "")).strip()
            if not raw_title:
                raise InvalidRequest("新建主题缺少标题")
            merged_refs = _merge_refs_list([refs for _, refs in group])
            merged_atomic_ids = [r["atomic_memory_id"] for r in merged_refs]
            # 提前确定确认态与稳定提案标识：confirm 阶段带回的 target_topic_id 使两次
            # 提交的 create_topic 指纹保持一致。
            confirm_new = bool(first_item.get("confirm_new"))
            raw_tid = str(first_item.get("target_topic_id") or "").strip()
            if raw_tid:
                if conn.execute("SELECT 1 FROM daily_topics WHERE id=?", (raw_tid,)).fetchone() is not None:
                    raise InvalidRequest(
                        f"新建主题不能复用已有主题 ID：{raw_tid}；如需归入已有主题请使用 assign_to_existing"
                    )
            target_id = raw_tid if (confirm_new and raw_tid) else new_id("topic")

            hit = occupants.get(norm, [])
            active_same_domain = [o for o in hit if o["domain_id"] == did and o["status"] in ("active", "planned")]
            # 跨域同名：含已发布 active 与本轮 planned（未发布），否则会争用全局唯一名。
            active_cross_domain = [o for o in hit if o["domain_id"] != did and o["status"] in ("active", "planned")]

            # 同名消歧（跨域）：跨域同名始终追加域名后缀，无论是否 confirm，避免确认
            # 阶段后缀被去掉后重新产生跨域名称冲突。
            if active_cross_domain:
                raw_title = f"{raw_title}（{d['name']}）"
                norm = _normalize_name(raw_title)

            if any(o.get('nightly_locked') for o in active_same_domain):
                raise InvalidRequest('同名主题为锁定的外部导入主题，不能自动转归或覆盖，请为新主题选择不同名称')

            # 同域同名：仅在非 confirm 时转 assign / 产生候选；confirm_new 表示模型已
            # 确认要强行新建，应跳过同域转归与歧义分支，直接走 create_topic。
            if active_same_domain and not confirm_new:
                # 唯一同域命中 → 转 assign；歧义（多个同域命中）→ 不自动归并，留给 dup_candidates。
                if len(active_same_domain) == 1:
                    plan_items.append({
                        "action": "assign_existing",
                        "topic_id": active_same_domain[0]["topic_id"],
                        "atomic_refs": merged_refs,
                        "converted_from_new": True,
                        "proposal_sha256": _item_fingerprint(
                            "assign_existing", active_same_domain[0]["topic_id"], merged_refs),
                    })
                    continue
                # 歧义：同域多个占用者 → 生成候选，不自动选。
                # 附带稳定 target_topic_id + 提案指纹，供模型 confirm_new 强行新建。
                _ambig_fp = _item_fingerprint(
                    "create_topic", target_id, merged_refs,
                    title=raw_title,
                    scope_desc=str(first_item.get("scope_desc", "") or "").strip(),
                )
                dup_candidates.append({
                    "proposed_title": raw_title,
                    "candidates": [{"topic_id": o["topic_id"], "raw_cosine": 1.0,
                                    "reason": "同名歧义"} for o in active_same_domain],
                    "atomic_ids": merged_atomic_ids,
                    "proposal_sha256": _ambig_fp,
                    "target_topic_id": target_id,
                })
                continue

            # 向量查重（原始余弦，含本轮已产生的新提案向量，均以数值向量参与比较）。
            vec_pool: list[tuple[str, list[float]]] = list(existing_vectors)
            vec_pool += _planned_topic_vectors(conn, persona_id, run_id, did)
            for pi in plan_items:
                if pi["action"] == "create_topic" and pi.get("topic_embedding"):
                    try:
                        v = [float(x) for x in json.loads(pi["topic_embedding"])]
                        if v:
                            vec_pool.append((pi["topic_id"], v))
                    except (ValueError, TypeError):
                        continue
            dup = _vector_dup_check(settings, conn, raw_title, norm, vec_pool, did)

            proposal_sha = first_item.get("proposal_sha256")
            # 指纹用最终确定的标题（含跨域后缀）/范围，保证初次提交与 confirm 阶段一致，
            # 且落库标题（同样含后缀）与指纹口径统一。
            raw_scope = str(first_item.get("scope_desc", "") or "").strip()
            true_fingerprint = _item_fingerprint(
                "create_topic", target_id, merged_refs,
                title=raw_title, scope_desc=raw_scope,
            )
            if confirm_new and proposal_sha != true_fingerprint:
                # 提案哈希不匹配 → 视为不可信确认，仍走查重候选（不落库）。
                dup_candidates.append({
                    "proposed_title": raw_title,
                    "candidates": dup,
                    "atomic_ids": merged_atomic_ids,
                    "proposal_sha256": true_fingerprint,
                    "target_topic_id": target_id,
                })
                continue

            if dup and not confirm_new:
                dup_candidates.append({
                    "proposed_title": raw_title,
                    "candidates": dup,
                    "atomic_ids": merged_atomic_ids,
                    "proposal_sha256": true_fingerprint,
                    "target_topic_id": target_id,
                })
                continue

            scope_desc = str(first_item.get("scope_desc", "") or "").strip()
            topic_embedding = None
            vecs = _embed_text(settings, [raw_title])
            if vecs and vecs[0]:
                topic_embedding = json.dumps(vecs[0])
            plan_items.append({
                "action": "create_topic", "topic_id": target_id,
                "title": raw_title,
                "scope_desc": scope_desc,
                "atomic_refs": merged_refs,
                "confirm_new": confirm_new,
                "proposal_sha256": true_fingerprint,
                "topic_embedding": topic_embedding,
            })

        # assign_existing 原样进入计划单（冻结基准摘要版本）。
        for item, refs in assign_refs:
            base_rev = _current_digest_revision(conn, item["topic_id"])
            plan_items.append({
                "action": "assign_existing", "topic_id": item["topic_id"],
                "atomic_refs": refs,
                "base_digest_revision_id": base_rev,
                "proposal_sha256": _item_fingerprint("assign_existing", item["topic_id"], refs),
            })

        if review is not None and plan_items:
            supplemental = review.before_save(conn, settings, persona_id, did, plan_items)
            if supplemental:
                return supplemental

        duplicate_evidence = {}
        # 4. 短事务落库（含 keep_standalone 更新 + 域完成核算），幂等。
        now = utcnow_iso()
        saved: list[str] = []
        with tx(conn):
            if review is not None and plan_items:
                review.check(conn, persona_id, did)
            if plan_items or keep_refs:
                _check_domain_initial_eligibility(conn, persona_id, did)
            for item in plan_items:
                if item["action"] == "create_topic":
                    if conn.execute("SELECT 1 FROM daily_topics WHERE id=?", (item["topic_id"],)).fetchone() is not None:
                        raise InvalidRequest(
                            f"新建主题不能复用已有主题 ID：{item['topic_id']}；如需归入已有主题请使用 assign_to_existing"
                        )
                if item["action"] == "assign_existing":
                    target = _validate_topic_target(conn, persona_id, item["topic_id"])
                    if target["domain_id"] != did:
                        raise Conflict("目标主题已变更所属域，请重新查看")
                # assign_existing（含转归）冻结基准摘要版本。
                base_rev = item.get("base_digest_revision_id")
                if item["action"] == "assign_existing" and "base_digest_revision_id" not in item:
                    base_rev = _current_digest_revision(conn, item["topic_id"])
                if review is not None and item["action"] == "assign_existing" and base_rev:
                    if item["topic_id"] not in review.seen[did]:
                        raise Conflict("目标摘要已变化，请重新 inspect_domain 核读")
                # 幂等：同 run 内相同 proposal_sha256 的计划单只写一次。
                dup_row = conn.execute(
                    "SELECT id FROM daily_nightly_plan_items "
                    "WHERE run_id=? AND persona_id=? AND proposal_sha256=?",
                    (run_id, persona_id, item["proposal_sha256"]),
                ).fetchone()
                if dup_row is not None:
                    saved.append(str(dup_row["id"]))
                    continue
                pid = new_id("nitem")
                conn.execute(
                    "INSERT INTO daily_nightly_plan_items "
                    "(id,run_id,persona_id,domain_id,action,target_topic_id,proposed_title,"
                    "proposed_scope_desc,proposal_sha256,topic_embedding,atomic_refs_json,"
                    "base_digest_revision_id,status,created_at,updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'planned',?,?)",
                    (pid, run_id, persona_id, did, item["action"], item["topic_id"],
                     item.get("title"), item.get("scope_desc"), item["proposal_sha256"],
                     item.get("topic_embedding"),
                     json.dumps(item["atomic_refs"], ensure_ascii=False), base_rev, now, now),
                )
                saved.append(pid)

            for ref in keep_refs:
                # 核对冻结修订仍是当前修订：并发编辑后 current_revision_id 已变，
                # 此时不能把新版待审记忆改成 standalone（保持 pending）。
                conn.execute(
                    "UPDATE daily_atomic_memories SET triage_status='standalone', "
                    "nightly_reviewed_revision_id=?, nightly_reviewed_at=? "
                    "WHERE id=? AND persona_id=? AND current_revision_id=?",
                    (ref["revision_id"], now, ref["atomic_memory_id"], persona_id,
                     ref["revision_id"]),
                )

            remaining = int(conn.execute(
                "SELECT COUNT(*) FROM daily_atomic_memories "
                "WHERE persona_id=? AND domain_id=? AND status='active' AND triage_status='pending'",
                (persona_id, did),
            ).fetchone()[0])

        # 纯向量命中可能与原子正文没有词面交集。保留原查重回执，附上可核验的候选。
        if review is not None and dup_candidates:
            hits = {hit["topic_id"] for proposal in dup_candidates for hit in proposal["candidates"]}
            duplicate_evidence = review.candidates(
                conn, settings, persona_id, did, {}, targets=hits - review.seen[did].keys(),
            )

        log.info("nightly_plan_saved run=%s domain=%s items=%d refs=%d standalone=%d pending=%d duplicates=%d",
                 run_id, did, len(saved), sum(len(p["atomic_refs"]) for p in plan_items),
                 len(keep_refs), remaining, len(dup_candidates))
        return {"domain_id": did, "saved_plan_items": saved, "remaining_pending": remaining,
                "dup_candidates": dup_candidates, **duplicate_evidence}
    finally:
        conn.close()


def _merge_refs_list(groups: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for refs in groups:
        for ref in refs:
            key = f"{ref.get('atomic_memory_id')}@{ref.get('revision_id')}"
            if key in seen:
                continue
            seen.add(key)
            out.append(ref)
    return out


def _current_digest_revision(conn, topic_id: str) -> str | None:
    """返回主题当前摘要版本 id（无则 None）。"""
    row = conn.execute(
        "SELECT current_revision_id FROM daily_topic_digests WHERE topic_id=?",
        (topic_id,),
    ).fetchone()
    return str(row["current_revision_id"]) if row and row["current_revision_id"] else None


def _item_fingerprint(
    action: str, topic_id: str, refs: list[dict[str, Any]], *,
    title: str = "", scope_desc: str = "",
) -> str:
    """单个计划单的幂等指纹（稳定提案标识）。

    ``action`` + ``topic_id`` + 冻结引用（稳定排序）为骨架；对 ``create_topic`` 额外
    纳入标题与范围，使指纹能区分"同名但不同对象"的提案，作为 confirm_new 精确绑定的
    稳定提案标识。标题/范围用**原始提交值**（不随跨域改名/别名改写而变化），保证同一
    提案在初次提交与 confirm 阶段算出的指纹一致。
    """
    canonical = json.dumps({
        "action": action,
        "topic_id": topic_id,
        "title": title,
        "scope_desc": scope_desc,
        "refs": sorted(refs, key=lambda r: (r.get("atomic_memory_id", ""), r.get("revision_id", ""))),
    }, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _vector_dup_check(
    settings: Settings, conn, title: str, norm: str,
    existing_vectors: list[tuple[str, list[float]]], domain_id: str,
) -> list[dict[str, Any]]:
    """同域向量查重：raw_cosine >= 阈值返回 Top3 候选。"""
    vecs = _embed_text(settings, [title])
    if not vecs or not vecs[0]:
        return []
    q = vecs[0]
    scored = sorted(
        ((tid, _raw_cosine(q, v)) for tid, v in existing_vectors),
        key=lambda x: x[1], reverse=True,
    )
    hits = [(tid, s) for tid, s in scored if s >= RAW_COSINE_DUP_THRESHOLD][:3]
    return [{"topic_id": tid, "raw_cosine": round(s, 4)} for tid, s in hits]


# ── finish_nightly_planning ────────────────────────────────────────


def finish_nightly_planning(
    settings: Settings, persona_id: str, run_id: str, note: str = "",
) -> dict[str, Any]:
    """模型自主收口进入第 2 步。推进 run 状态为 executing 并登记轮转域。"""
    conn = connect(settings.db_path)
    try:
        now = utcnow_iso()
        snapshot = _read_inspected_snapshot(conn, persona_id, run_id)
        planned = {
            (ref["atomic_memory_id"], ref["revision_id"])
            for row in conn.execute(
                "SELECT atomic_refs_json FROM daily_nightly_plan_items WHERE run_id=? "
                "AND persona_id=? AND status NOT IN ('failed','invalidated')", (run_id, persona_id))
            for ref in json.loads(row["atomic_refs_json"] or "[]")
        }
        deferred = sum(
            1 for row in conn.execute(
                "SELECT id,current_revision_id FROM daily_atomic_memories WHERE persona_id=? "
                "AND status='active' AND triage_status='pending'", (persona_id,))
            if snapshot.get(str(row["id"])) == str(row["current_revision_id"])
            and (row["id"], row["current_revision_id"]) not in planned
        )
        if deferred:
            log.warning("nightly_planning_deferred run=%s inspected_pending_without_plan=%d", run_id, deferred)
        # 记录最后一个被审阅的域，保障次夜公平轮转。
        last = conn.execute(
            "SELECT domain_id FROM daily_nightly_plan_items "
            "WHERE run_id=? ORDER BY created_at DESC, id DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        last_domain = str(last["domain_id"]) if last else None
        conn.execute(
            "UPDATE daily_nightly_runs SET status='executing', last_rotated_domain_id=?, "
            "note=?, updated_at=? WHERE id=? AND persona_id=?",
            (last_domain, note, now, run_id, persona_id),
        )
        conn.commit()
        return {"run_id": run_id, "status": "executing", "last_rotated_domain_id": last_domain,
                "deferred_inspected_pending": deferred}
    finally:
        conn.close()


# ── 主模型工具循环（受限 agent loop）──────────────────────────────


def _request(profile: dict[str, Any], messages: list[dict[str, Any]], *, timeout: int = 120) -> str:
    base = str(profile["base_url"]).rstrip("/")
    endpoint = base if base.endswith("/chat/completions") else base + "/chat/completions"
    from .model_reasoning import request_options
    from . import model_sampling
    payload = json.dumps({"model": profile["model"], "messages": messages, "stream": False, **request_options(profile, background=True),
                          **model_sampling.request_options(profile, background=True)},
                         ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if profile.get("api_key"):
        headers["Authorization"] = f"Bearer {profile['api_key']}"
    req = urllib.request.Request(endpoint, data=payload, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            try:
                token_count.calibrate(messages, None, (data.get("usage") or {}).get("prompt_tokens"))
            except OSError:
                pass
    except urllib.error.HTTPError as exc:
        if exc.code in {400, 422} and profile.get("temperature") is not None and "temperature" in exc.read(8192).decode(errors="replace").lower():
            raise ServiceUnavailable(model_sampling.TEMPERATURE_REJECTED) from None
        raise ServiceUnavailable(f"夜间规划模型返回 HTTP {exc.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ServiceUnavailable("无法连接夜间规划模型或请求超时") from None
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ServiceUnavailable("夜间规划模型返回无效响应") from None
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ServiceUnavailable("夜间规划模型响应没有可读文本") from None
    if not isinstance(content, str) or not content.strip():
        raise ServiceUnavailable("夜间规划模型返回空正文")
    return content.strip()


def plan_step1(
    settings: Settings, persona_id: str, run_id: str, token: str, *,
    max_steps: int | None = None,
) -> dict[str, Any]:
    """第 1 步主入口：调用独立夜间整理模型，跑夜间工具受限循环，落库当日计划。

    ``max_steps`` 缺省按 ``max(14, 活跃域数 * 2 + 2)`` 计算。
    """
    full_card = overview_card(settings, persona_id)
    eligible_domains = [d for d in full_card["domains"] if d.get("eligible_for_consolidation", True)]
    card = {
        **full_card,
        "domains": eligible_domains,
        "deferred_domains": [
            {"id": d["id"], "name": d["name"], "active_atomics": d.get("active_atomics", 0),
             "min_initial_atomics": d.get("min_initial_atomics", 6), "reason": "below_initial_threshold"}
            for d in full_card["domains"] if not d.get("eligible_for_consolidation", True)
        ],
    }
    domains = eligible_domains
    active = len(domains)
    if max_steps is None:
        max_steps = max(14, active * 2 + 2)

    from . import daily_worldbook

    profile = get_chat_profile(settings, ROLE)

    system = memory_prompts.load(settings, "nightly_plan").render()
    identity_block = daily_worldbook.render_background_identity(settings, persona_id)
    if identity_block:
        system = identity_block + "\n\n" + system
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system},
        {"role": "user", "content": json.dumps(card, ensure_ascii=False)},
    ]

    review = TopicReview()
    planned_exclude: set[tuple[str, str]] = set()
    steps = 0
    finish = False
    note = ""
    while steps < max_steps and not finish:
        steps += 1
        raw = _request(profile, messages)
        # 解析模型意图：这里简化为"模型输出工具调用 JSON"。实际以函数调用方式
        # 更稳，但为兼容非 function-calling 端点，采用 JSON 指令协议。
        intent = _parse_intent(raw)
        if intent is None:
            messages.append({"role": "assistant", "content": raw})
            messages.append({"role": "user", "content": "请只输出一个工具调用 JSON，或调用 finish_nightly_planning 收口。"})
            continue
        tool_name = intent.get("tool")
        args = intent.get("arguments") or {}
        result: dict[str, Any]
        try:
            if not isinstance(args, dict):
                raise PlanContractError("arguments 必须是对象")
            if tool_name == "save_domain_plan":
                unknown = set(args) - {"domain", "assign_to_existing", "new_topics", "keep_standalone"}
                if unknown:
                    raise PlanContractError("save_domain_plan 仅接受 domain、assign_to_existing、new_topics、keep_standalone；请按固定协议重试")
            if tool_name == "inspect_domain":
                result = inspect_domain(settings, persona_id, run_id, args.get("domain", ""),
                                        exclude_planned=planned_exclude, review=review,
                                        topic_id=args.get("topic_id"))
            elif tool_name == "save_domain_plan":
                result = save_domain_plan(
                    settings, persona_id, run_id, args.get("domain", ""),
                    assign_to_existing=args.get("assign_to_existing"),
                    new_topics=args.get("new_topics"),
                    keep_standalone=args.get("keep_standalone"), review=review,
                )
            elif tool_name == "link_topics":
                from . import daily_topic_links
                result = daily_topic_links.create_link(
                    settings, persona_id, str(args.get("source_topic_id", "")),
                    str(args.get("target_topic_id", "")),
                    relation_note=str(args.get("relation_note", "") or ""),
                    created_by="model",
                )
            elif tool_name == "finish_nightly_planning":
                note = args.get("note", "")
                result = finish_nightly_planning(settings, persona_id, run_id, note)
                finish = True
            else:
                result = {"error": f"未知工具：{tool_name}"}
        except (InvalidRequest, Conflict, NotFound) as exc:
            result = {"error": str(exc)}
            # Field names/counts only: never log the raw intent, prompt or memory body.
            log.warning("nightly_plan_rejected run=%s step=%d tool=%s argument_count=%d error=%s contract=%s",
                        run_id, steps, tool_name if isinstance(tool_name, str) and tool_name in {"inspect_domain", "save_domain_plan", "link_topics", "finish_nightly_planning"} else "unknown",
                        len(args) if isinstance(args, dict) else 0, type(exc).__name__,
                        str(exc) if isinstance(exc, PlanContractError) else "reference_validation")
        messages.append({"role": "assistant", "content": raw})
        messages.append({"role": "user", "content": json.dumps(result, ensure_ascii=False)})

    if not finish:
        # 到上限强制收口。
        note = note or "step_limit"
        finish_nightly_planning(settings, persona_id, run_id, note)
    return {"run_id": run_id, "steps": steps, "note": note, "max_steps": max_steps}


def _parse_intent(raw: str) -> dict[str, Any] | None:
    """解析模型的工具调用 JSON。协议：{"tool": "...", "arguments": {...}}。"""
    m = _JSON_FENCE.search(raw)
    body = m.group(1) if m else raw
    start, end = body.find("{"), body.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        value = json.loads(body[start:end + 1])
    except json.JSONDecodeError:
        return None
    if not isinstance(value, dict) or "tool" not in value:
        return None
    return value
