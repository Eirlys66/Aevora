"""人工恢复入口：重开一轮 / 人工接受逾期产物。

为什么要有这个模块：到期受阻的候选在自动流程里是**死路**。``resume_blocked``
只清掉 blocked 标记，``claim_candidate`` 里 ``round_expires_at <= now`` 直接
``continue``——清了也领不到，下一 tick 的到期扫描还会把 blocked 写回来。所以恢复
不能靠"解除标记"，只能靠**明确地开新一轮**。

四个动作，两个只读、两个写入：

* ``preview_reopen``              —— 看这一轮能不能重开、能选哪些材料、够不够阈值
* ``reopen_round``                —— 开新一轮（一次提交：结束旧任务、推进轮次、登记材料、留痕）
* ``preview_accept``              —— 看逾期产物长什么样、会过哪些核验
* ``accept_expired_artifact``     —— 人工接受逾期产物（零模型调用）

六条口径（对着代码读也要能看懂为什么这样写）：

1. **新轮的 14 天只能由人开出来。** 自动流程只在自己开的轮次上跑；到期、受阻、
   DECLINE 都不会自己续一轮。重开是"人的明确授权"，不是"系统又给了次机会"。
2. **新轮不搬材料。** 默认零成员，必须点名。理由和轮次隔离同一条：上一轮释放过
   的材料自动回流，轮次就只是个标签。已 ``released_expired`` 的材料允许回来，
   但要额外显式 ``include_released``；旧的释放记录不改、不删。
3. **沿用 3 次失败上限。** 不新增额度字段：``_last_runs`` 按
   ``(topic_id, round_no, input_digest)`` 计数，轮号一变历史失败自然不计入，新轮
   拿满 ``topic_digest_attempts`` 次。成功建出摘要（转 active）或本轮已明确
   DECLINE 之后，重开入口直接拒绝——"停止"是这两种情况，不是"再给一次"。
4. **人工接受只豁免期限一条。** 处理权（token/状态）、轮次（仍是本轮候选）、
   冻结输入（材料版本、判定、段落集合）、幂等（已发布不再发）一条不放过。
5. **有有效租约就拒绝。** 重开与接受都不能打断一个正在执行的任务；旧轮遗留的
   任务（租约已过期的 running / artifact_ready / expired_pending）在重开时一并
   收成 ``discarded``，产物正文与路径留在 run 行里，不删文件。
6. **幂等靠人工给的 key。** 同一个 ``idempotency_key`` 重复提交不会连续开轮、
   不会重复发布；重开是整笔事务，材料校验失败连操作记录一起回滚。

这里**不做界面**，脚本是唯一入口（``scripts/manual_round.py``）。
"""

from __future__ import annotations

import json
from typing import Any

from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, InvalidRequest, NotFound
from ..ids import new_id
from . import daily_materials, daily_topic_digests as digests

KIND_REOPEN = "reopen_round"
KIND_ACCEPT = "accept_expired_artifact"
# 旧轮在自己这边被关掉的原因（与自动流程的 published / released_expired 区分）。
CLOSE_REOPENED = "reopened_manually"
REOPEN_TRIGGER_STATES = ("running", "artifact_ready", "expired_pending")
ACCEPTABLE_RUN_STATES = ("expired_pending",)


class _Duplicate(Exception):
    """事务内发现同一个幂等键已经在做了：回滚，按重复提交处理。"""


# ─────────────────────────────────────────────────────────────
# 小工具
# ─────────────────────────────────────────────────────────────
def _now(value: str | None) -> str:
    return digests._now(value)


def _topic(conn, persona_id: str, topic_id: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM daily_topics WHERE id=? AND persona_id=?", (topic_id, persona_id),
    ).fetchone()
    if row is None:
        raise NotFound("主题不存在或不属于该人格")
    return dict(row)


def _op(conn, topic_id: str, kind: str, key: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM daily_topic_manual_ops "
        "WHERE topic_id=? AND kind=? AND idempotency_key=?",
        (topic_id, kind, key),
    ).fetchone()
    return dict(row) if row is not None else None


def _op_result(op: dict[str, Any]) -> dict[str, Any] | None:
    try:
        parsed = json.loads(str(op.get("result") or ""))
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _active_lease(conn, topic_id: str, stamp: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT id,status,token,lease_until FROM daily_topic_synthesis_runs "
        "WHERE topic_id=? AND status IN ('running','artifact_ready') AND lease_until>? "
        "ORDER BY lease_until DESC LIMIT 1",
        (topic_id, stamp),
    ).fetchone()
    return dict(row) if row is not None else None


def _rounds(conn, topic_id: str) -> list[dict[str, Any]]:
    """轮次账本：起止、结束原因、人数、每轮跑过几次、有没有产物。"""
    rows = conn.execute(
        "SELECT r.*, "
        " (SELECT COUNT(*) FROM daily_topic_synthesis_runs s"
        "   WHERE s.topic_id=r.topic_id AND s.round_no=r.round_no) AS runs_total,"
        " (SELECT COUNT(*) FROM daily_topic_synthesis_runs s"
        "   WHERE s.topic_id=r.topic_id AND s.round_no=r.round_no"
        "     AND s.status='published') AS runs_published"
        " FROM daily_topic_rounds r WHERE r.topic_id=? ORDER BY r.round_no",
        (topic_id,),
    ).fetchall()
    return [dict(row) for row in rows]


# ─────────────────────────────────────────────────────────────
# 可选材料
# ─────────────────────────────────────────────────────────────
# 与 ``_round_members`` 的筛选同源（T1 仍有效、判定仍当前且是 assign/propose），
# 差别只在"不看本轮成员、不看本轮处理结果"——新材料本来就没这两样。它问的是
# "这份材料现在还能不能被这个主题用"，不是"它在这轮处理过没有"。
_SELECTABLE_SQL = (
    "SELECT p.id AS material_id, p.memory_id, p.revision_id, p.paragraph_count,"
    " m.title AS memory_title,"
    " j.id AS judgement_id, j.judgement, j.paragraph_refs,"
    " (SELECT d.topic_round_no FROM daily_material_dispositions d"
    "   WHERE d.material_id=p.id AND d.topic_id=? AND d.outcome='released_expired'"
    "   ORDER BY d.closed_at DESC LIMIT 1) AS released_round,"
    " (SELECT COUNT(*) FROM daily_material_dispositions d"
    "   WHERE d.material_id=p.id AND d.topic_id=?) AS disposition_count"
    " FROM daily_material_pool p"
    " JOIN daily_memories m ON m.id=p.memory_id AND m.persona_id=p.persona_id"
    " JOIN daily_memory_revisions r ON r.id=p.revision_id AND r.memory_id=p.memory_id"
    " JOIN daily_material_judgements j ON j.material_id=p.id AND j.topic_id=?"
    "      AND j.is_current=1"
    " WHERE p.persona_id=? AND m.status='active'"
    "   AND m.current_revision_id=p.revision_id AND r.state='current'"
    "   AND j.judgement IN ('assign','propose')"
    " ORDER BY m.title, p.id"
)


def _selectable(conn, persona_id: str, topic_id: str) -> dict[str, dict[str, Any]]:
    rows = conn.execute(
        _SELECTABLE_SQL, (topic_id, topic_id, topic_id, persona_id),
    ).fetchall()
    result: dict[str, dict[str, Any]] = {}
    for row in rows:
        result[str(row["material_id"])] = {
            "material_id": str(row["material_id"]),
            "memory_id": str(row["memory_id"]),
            "revision_id": str(row["revision_id"]),
            "memory_title": str(row["memory_title"]),
            "paragraph_count": int(row["paragraph_count"]),
            "judgement_id": str(row["judgement_id"]),
            "judgement": str(row["judgement"]),
            "judgement_paragraphs": sorted(
                int(ref) for ref in json.loads(row["paragraph_refs"])
            ),
            "released_round": (
                int(row["released_round"]) if row["released_round"] is not None else None
            ),
            "disposition_count": int(row["disposition_count"]),
        }
    return result


def _why_not_selectable(conn, persona_id: str, topic_id: str, material_id: str) -> str:
    """选不中的具体原因。宁可说得准，也不要一句"不满足条件"。"""
    row = conn.execute(
        "SELECT p.id, p.memory_id, p.revision_id, p.persona_id,"
        " m.status AS memory_status, m.current_revision_id, r.state AS revision_state"
        " FROM daily_material_pool p"
        " LEFT JOIN daily_memories m ON m.id=p.memory_id AND m.persona_id=p.persona_id"
        " LEFT JOIN daily_memory_revisions r ON r.id=p.revision_id AND r.memory_id=p.memory_id"
        " WHERE p.id=?",
        (material_id,),
    ).fetchone()
    if row is None or str(row["persona_id"]) != persona_id:
        return "材料不存在或不属于该人格"
    if row["memory_status"] != "active":
        return f"T1 已不在使用（status={row['memory_status']}）"
    if str(row["current_revision_id"] or "") != str(row["revision_id"]):
        return "材料指向的 T1 版本已被替换"
    if row["revision_state"] != "current":
        return f"T1 版本已不是当前版本（state={row['revision_state']}）"
    judgement = conn.execute(
        "SELECT judgement FROM daily_material_judgements "
        "WHERE material_id=? AND topic_id=? AND is_current=1",
        (material_id, topic_id),
    ).fetchone()
    if judgement is None:
        return "没有指向该主题的当前判定"
    return f"判定是 {judgement['judgement']}，不能纳入"


def _resolve_selection(
    conn, persona_id: str, topic_id: str, material_ids: list[str],
    include_released: bool,
) -> tuple[list[dict[str, Any]], list[str]]:
    """选定材料 → （可纳入的，问题清单）。**不写库**，由调用方决定怎么处理。

    已释放的材料：默认拒收。``include_released`` 只是"我知道它是被释放过的，
    仍要纳入"，不删旧记录、不改旧轮——释放是历史事实，不是可以擦掉的错误。
    """
    available = _selectable(conn, persona_id, topic_id)
    chosen: list[dict[str, Any]] = []
    problems: list[str] = []
    seen: set[str] = set()
    for material_id in material_ids:
        if material_id in seen:
            continue
        seen.add(material_id)
        item = available.get(material_id)
        if item is None:
            problems.append(f"{material_id}：{_why_not_selectable(conn, persona_id, topic_id, material_id)}")
            continue
        if item["released_round"] is not None and not include_released:
            problems.append(
                f"{material_id}（{item['memory_title']}）：第 {item['released_round']} 轮"
                "已按到期释放，重新纳入需显式确认（include_released）"
            )
            continue
        chosen.append(item)
    return chosen, problems


def _threshold(settings: Settings, chosen: list[dict[str, Any]]) -> dict[str, Any]:
    pseudo = [{"judgement_paragraphs": item["judgement_paragraphs"]} for item in chosen]
    paragraphs = sum(len(item["judgement_paragraphs"]) for item in chosen)
    return {
        "met": digests._threshold_met(pseudo, settings),
        "materials": len(chosen),
        "paragraphs": paragraphs,
        # 单份最宽的段数：阈值是"份数够 或 单份段数够"，只报份数会看不懂为什么 1/2 也达标。
        "widest": max((len(item["judgement_paragraphs"]) for item in chosen), default=0),
        "min_materials": int(settings.topic_digest_min_materials),
        "min_paragraphs": int(settings.topic_digest_min_paragraphs),
    }


# ─────────────────────────────────────────────────────────────
# 重开一轮：预览
# ─────────────────────────────────────────────────────────────
def _last_closed_round(conn, topic_id: str, round_no: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM daily_topic_rounds WHERE topic_id=? AND round_no=? AND closed_at IS NOT NULL",
        (topic_id, int(round_no)),
    ).fetchone()
    return dict(row) if row is not None else None


def _reopen_blockers(
    conn, topic: dict[str, Any], stamp: str,
) -> list[str]:
    """重开前必须成立/必须不成立的事。返回拒绝理由（空 = 可以开）。

    顺序是有意的：先说"根本不需要"，再说"被别的东西挡住"，最后说"这一轮已经
    有明确结论，不该再问一遍"。
    """
    topic_id = str(topic["id"])
    blocked = topic.get("synthesis_blocked_at") is not None
    expired = str(topic["round_expires_at"]) <= stamp
    reasons: list[str] = []
    if str(topic["status"]) == "active":
        reasons.append("这个主题已经有摘要（active），重开轮次不适用于它")
    lease = _active_lease(conn, topic_id, stamp)
    if lease is not None:
        reasons.append(
            f"还有任务在执行（run {lease['id']}，租约到 {lease['lease_until']}）；"
            "等它收尾或租约过期后再重开"
        )
    if not expired and not blocked:
        reasons.append("本轮既没到期也没受阻，不需要重开")
    round_no = int(topic["current_round_no"])
    declined = conn.execute(
        "SELECT 1 FROM daily_topic_synthesis_runs WHERE topic_id=? AND round_no=? "
        "AND status='declined' LIMIT 1",
        (topic_id, round_no),
    ).fetchone()
    if declined is not None:
        reasons.append("本轮模型已明确 DECLINE，按口径不再重开这一轮")
    closed = _last_closed_round(conn, topic_id, round_no)
    if closed is not None and str(closed.get("close_reason") or "") == "declined":
        reasons.append("本轮以「明确 DECLINE」结束，按口径不再重开")
    return reasons


def preview_reopen(
    settings: Settings, *, persona_id: str, topic_id: str,
    material_ids: list[str] | None = None, include_released: bool = False,
    now: str | None = None,
) -> dict[str, Any]:
    """只读：能不能重开、有哪些材料可选、选中的够不够阈值。**不写库。**"""
    stamp = _now(now)
    requested = [str(item) for item in (material_ids or [])]
    conn = connect(settings.db_path)
    try:
        topic = _topic(conn, persona_id, topic_id)
        round_no = int(topic["current_round_no"])
        available: list[dict[str, Any]] = []
        for item in _selectable(conn, persona_id, topic_id).values():
            available.append({
                "material_id": item["material_id"],
                "memory_title": item["memory_title"],
                "judgement": item["judgement"],
                "paragraphs": item["judgement_paragraphs"],
                "released_round": item["released_round"],
                "selectable": item["released_round"] is None or include_released,
                "note": (
                    "" if item["released_round"] is None
                    else f"第 {item['released_round']} 轮已按到期释放"
                ),
            })
        chosen, problems = _resolve_selection(
            conn, persona_id, topic_id, requested, include_released,
        )
        blockers = _reopen_blockers(conn, topic, stamp)
        leased = _active_lease(conn, topic_id, stamp)
        unfinished = [
            dict(row) for row in conn.execute(
                "SELECT id,round_no,attempt_no,status,artifact_decision,artifact_path,"
                "lease_until,error FROM daily_topic_synthesis_runs "
                "WHERE topic_id=? AND round_no=? AND status IN (?,?,?) "
                "ORDER BY attempt_no",
                (topic_id, round_no, *REOPEN_TRIGGER_STATES),
            ).fetchall()
        ]
        ttl_days = int(settings.material_candidate_ttl_days)
        return {
            "topic": {
                "id": topic_id, "name": str(topic["name"]), "status": str(topic["status"]),
                "round_no": round_no,
                "round_started_at": str(topic["round_started_at"]),
                "round_expires_at": str(topic["round_expires_at"]),
                "blocked_reason": topic.get("synthesis_blocked_reason"),
                "blocked_at": topic.get("synthesis_blocked_at"),
                "expired": str(topic["round_expires_at"]) <= stamp,
            },
            "can_reopen": not blockers,
            "blockers": blockers,
            "next_round_no": round_no + 1,
            "next_round_expires_at": digests._iso_after(stamp, ttl_days * 86400),
            "ttl_days": ttl_days,
            "active_lease": leased,
            "unfinished_runs": unfinished,
            "available_materials": available,
            "requested": requested,
            "selected": [
                {
                    "material_id": item["material_id"], "memory_title": item["memory_title"],
                    "paragraphs": item["judgement_paragraphs"],
                    "released_round": item["released_round"],
                }
                for item in chosen
            ],
            "problems": problems,
            "threshold": _threshold(settings, chosen),
            "include_released": include_released,
            "rounds": _rounds(conn, topic_id),
            "now": stamp,
        }
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────
# 重开一轮：写入
# ─────────────────────────────────────────────────────────────
def reopen_round(
    settings: Settings, *, persona_id: str, topic_id: str, material_ids: list[str],
    idempotency_key: str, include_released: bool = False, note: str = "",
    operator: str = "", now: str | None = None,
) -> dict[str, Any]:
    """开新一轮。**一次提交**：结束旧任务、关旧轮、推进轮次、登记材料、写操作记录。

    事务内重做全部校验（不复用事务外的结论）：材料在被选中的那一刻与写下去的那
    一刻，判定可能已经被补判改过。任何一条不成立就整笔回滚——包括那条操作记录，
    所以同一个 key 在失败后还能重试，不会被一次失败烧掉。
    """
    key = str(idempotency_key or "").strip()
    if not key:
        raise InvalidRequest("人工操作必须带幂等键（idempotency_key）")
    requested = [str(item) for item in material_ids]
    stamp = _now(now)
    conn = connect(settings.db_path)
    try:
        prior = _op(conn, topic_id, KIND_REOPEN, key)
        if prior is not None:
            return {"status": "duplicate", "op_id": str(prior["id"]),
                    "result": _op_result(prior), "state": str(prior["state"])}
        try:
            with tx(conn):
                topic = _topic(conn, persona_id, topic_id)
                if _op(conn, topic_id, KIND_REOPEN, key) is not None:
                    raise _Duplicate()
                blockers = _reopen_blockers(conn, topic, stamp)
                if blockers:
                    raise Conflict("；".join(blockers))
                chosen, problems = _resolve_selection(
                    conn, persona_id, topic_id, requested, include_released,
                )
                if problems:
                    raise InvalidRequest("材料校验未通过：" + "；".join(problems))

                old_round = int(topic["current_round_no"])
                new_round = old_round + 1
                ttl_days = int(settings.material_candidate_ttl_days)
                expires = digests._iso_after(stamp, ttl_days * 86400)
                op_id = new_id("manualop")

                # 先落操作记录：它是这次动作的身份，之后每一步写的东西都能挂到它上面。
                conn.execute(
                    "INSERT INTO daily_topic_manual_ops "
                    "(id,persona_id,topic_id,kind,idempotency_key,state,request,result,note,"
                    "created_at,finished_at) VALUES (?,?,?,?,?,'done',?,'',?,?,?)",
                    (op_id, persona_id, topic_id, KIND_REOPEN, key,
                     json.dumps({"material_ids": requested,
                                 "include_released": include_released,
                                 "operator": operator}, ensure_ascii=False),
                     note[:300], stamp, stamp),
                )

                # 旧轮未完成任务：一律收成 discarded。租约还有效的上面已经拒过，
                # 到这里的都是没人管的遗留（running 但租约过期 / artifact_ready /
                # expired_pending）。不收的话，那行 running 会一直占着
                # uq_daily_topic_synthesis_active，新轮领不到执行位置。
                discarded: list[dict[str, Any]] = []
                for row in conn.execute(
                    "SELECT id,status,artifact_decision,artifact_body,artifact_path,"
                    "artifact_sha256 FROM daily_topic_synthesis_runs "
                    "WHERE topic_id=? AND round_no=? AND status IN (?,?,?) "
                    "ORDER BY attempt_no",
                    (topic_id, old_round, *REOPEN_TRIGGER_STATES),
                ).fetchall():
                    updated = conn.execute(
                        "UPDATE daily_topic_synthesis_runs SET status='discarded', "
                        "error='round_reopened', finished_at=? WHERE id=? "
                        "AND status IN (?,?,?)",
                        (stamp, str(row["id"]), *REOPEN_TRIGGER_STATES),
                    ).rowcount
                    if updated:
                        discarded.append({
                            "run_id": str(row["id"]), "previous_status": str(row["status"]),
                            "artifact_decision": row["artifact_decision"],
                            # 产物正文留在库、文件不删：它是"当时模型说了什么"的证据。
                            "artifact_path": row["artifact_path"],
                            "artifact_kept": bool(row["artifact_body"]),
                        })

                daily_materials.close_round_row(
                    conn, persona_id=persona_id, topic_id=topic_id, round_no=old_round,
                    started_at=str(topic["round_started_at"]),
                    expires_at=str(topic["round_expires_at"]),
                    reason=CLOSE_REOPENED,
                    detail=(note or "人工重开新一轮")[:300], now=stamp, op_id=op_id,
                )

                if conn.execute(
                    "UPDATE daily_topics SET status='candidate', "
                    "current_round_no=?, round_started_at=?, round_expires_at=?, "
                    "synthesis_blocked_at=NULL, synthesis_blocked_reason=NULL, "
                    "synthesis_resumed_at=?, updated_at=? WHERE id=? AND current_round_no=?",
                    (new_round, stamp, expires, stamp, stamp, topic_id, old_round),
                ).rowcount == 0:
                    raise Conflict("轮次已被别处推进，请重新预览")

                daily_materials.ensure_round_row(
                    conn, persona_id=persona_id, topic_id=topic_id, round_no=new_round,
                    started_at=stamp, expires_at=expires, op_id=op_id,
                )

                included: list[str] = []
                released_back: list[str] = []
                for item in chosen:
                    conn.execute(
                        "INSERT OR IGNORE INTO daily_topic_round_materials "
                        "(id,persona_id,topic_id,round_no,material_id,judgement_id,added_at) "
                        "VALUES (?,?,?,?,?,?,?)",
                        (new_id("roundmat"), persona_id, topic_id, new_round,
                         item["material_id"], item["judgement_id"], stamp),
                    )
                    included.append(item["material_id"])
                    if item["released_round"] is not None:
                        released_back.append(item["material_id"])

                threshold = _threshold(settings, chosen)
                result = {
                    "topic_id": topic_id, "name": str(topic["name"]),
                    "previous_round": old_round, "round_no": new_round,
                    "round_started_at": stamp, "round_expires_at": expires,
                    "ttl_days": ttl_days,
                    "included": included, "released_reincluded": released_back,
                    "discarded_runs": discarded, "threshold": threshold,
                    "note": note[:300], "operator": operator,
                }
                conn.execute(
                    "UPDATE daily_topic_manual_ops SET result=?, finished_at=? WHERE id=?",
                    (json.dumps(result, ensure_ascii=False), stamp, op_id),
                )
                daily_materials._event(
                    conn, persona_id=persona_id, event_type="daily.topic.round.reopened",
                    payload={
                        "topic_id": topic_id, "previous_round": old_round,
                        "round_no": new_round, "reason": "manual",
                        "op_id": op_id, "operator": operator,
                        "material_ids": included, "released_reincluded": released_back,
                        "discarded_runs": [row["run_id"] for row in discarded],
                        "threshold_met": threshold["met"],
                    },
                )
        except _Duplicate:
            prior = _op(conn, topic_id, KIND_REOPEN, key)
            if prior is None:
                raise
            return {"status": "duplicate", "op_id": str(prior["id"]),
                    "result": _op_result(prior), "state": str(prior["state"])}
        return {"status": "reopened", "op_id": op_id, **result}
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────
# 人工接受逾期产物
# ─────────────────────────────────────────────────────────────
def _load_run(conn, persona_id: str, topic_id: str, run_id: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM daily_topic_synthesis_runs WHERE id=?", (run_id,),
    ).fetchone()
    if row is None or str(row["persona_id"]) != persona_id or str(
        row["topic_id"]
    ) != topic_id:
        raise NotFound("综合任务不存在，或不属于该主题")
    return dict(row)


def _accept_blockers(
    conn, run: dict[str, Any], topic: dict[str, Any], stamp: str,
) -> list[str]:
    status = str(run["status"])
    if status == "published":
        return ["这个产物已经发布过了（幂等，不会重复发布）"]
    if status == "declined":
        return ["这个产物是 DECLINE，已经记录过了"]
    if status not in ACCEPTABLE_RUN_STATES:
        if status in ("running", "artifact_ready"):
            return [f"任务还在执行（{status}），不是逾期产物；等它自己收尾"]
        return [f"任务状态是 {status}，没有可接受的逾期产物"]
    if str(run["artifact_decision"] or "") != "CREATE":
        return ["这是 DECLINE 结论，没有可接受的正文"]
    reasons: list[str] = []
    if not run.get("artifact_body"):
        reasons.append("库里没有产物正文，接受也发不出去")
    lease = _active_lease(conn, str(run["topic_id"]), stamp)
    if lease is not None and str(lease["id"]) != str(run["id"]):
        reasons.append(
            f"还有任务在执行（run {lease['id']}，租约到 {lease['lease_until']}）；"
            "先让它收尾，别抢执行位置"
        )
    if str(topic["status"]) != "candidate" or int(topic["current_round_no"]) != int(
        run["round_no"]
    ):
        reasons.append(
            f"轮次已经变了（当前第 {int(topic['current_round_no'])} 轮，产物属于第 "
            f"{int(run['round_no'])} 轮）；逾期产物不能跨轮接受"
        )
    return reasons


def _snapshot_materials(run: dict[str, Any]) -> dict[str, dict[str, Any]]:
    try:
        snapshot = json.loads(str(run["input_snapshot"]))
    except (TypeError, ValueError):
        return {}
    return {
        str(item.get("material_id")): item
        for item in (snapshot.get("materials") or [])
        if isinstance(item, dict)
    }


def _artifact_preview(settings: Settings, run: dict[str, Any]) -> dict[str, Any]:
    try:
        artifact = json.loads(str(run["artifact_json"] or "{}"))
    except ValueError:
        artifact = {}
    by_id = _snapshot_materials(run)
    sources: list[dict[str, Any]] = []
    for item in artifact.get("cited") or []:
        material_id = str(item.get("material_id"))
        member = by_id.get(material_id, {})
        refs = [int(ref) for ref in (item.get("paragraphs") or [])]
        texts: list[str] | None = []
        try:
            paragraphs, _title = daily_materials._load_paragraphs(
                settings, str(run["persona_id"]), str(member.get("revision_id") or ""),
            )
            texts = [paragraphs[ref - 1] if 0 < ref <= len(paragraphs) else "" for ref in refs]
        except Exception:  # noqa: BLE001 — 预览读不到正文不该让预览失败
            texts = None
        sources.append({
            "material_id": material_id,
            "memory_title": str(member.get("memory_title") or ""),
            "judgement": str(member.get("judgement") or ""),
            "judgement_paragraphs": [int(ref) for ref in (member.get("paragraphs") or [])],
            "cited_paragraphs": refs,
            "paragraph_texts": texts,
        })
    return {
        "decision": str(run["artifact_decision"] or ""),
        "title": str(artifact.get("title") or ""),
        "body": str(run["artifact_body"] or ""),
        "body_chars": int(run["artifact_chars"] or 0),
        "reason": str(artifact.get("reason") or ""),
        "sources": sources,
        "input_digest": str(run["input_digest"]),
        "material_count": int(run["material_count"] or 0),
    }


def preview_accept(
    settings: Settings, *, persona_id: str, topic_id: str, run_id: str,
    now: str | None = None,
) -> dict[str, Any]:
    """只读：逾期产物长什么样、会过哪几条核验、会不会被拒。**不写库。**"""
    stamp = _now(now)
    conn = connect(settings.db_path)
    try:
        topic = _topic(conn, persona_id, topic_id)
        run = _load_run(conn, persona_id, topic_id, run_id)
        blockers = _accept_blockers(conn, run, topic, stamp)
        return {
            "topic": {
                "id": topic_id, "name": str(topic["name"]), "status": str(topic["status"]),
                "round_no": int(topic["current_round_no"]),
                "round_expires_at": str(topic["round_expires_at"]),
            },
            "run": {
                "id": run_id, "status": str(run["status"]),
                "round_no": int(run["round_no"]), "attempt_no": int(run["attempt_no"]),
                "started_at": str(run["started_at"]),
                "finished_at": run["finished_at"], "error": run["error"],
                "lease_until": str(run["lease_until"]),
            },
            "expired_by_seconds": max(
                0, int((_parse(stamp) - _parse(str(topic["round_expires_at"]))).total_seconds())
            ),
            "artifact": _artifact_preview(settings, run),
            "can_accept": not blockers,
            "blockers": blockers,
            # 明写出来：人工接受豁免的只有期限这一条，其余照旧。
            "waived_checks": ["期限（round_expires_at）"],
            "kept_checks": ["处理权（token 与运行状态）", "轮次（仍为本轮候选）",
                            "冻结输入（材料版本 / 判定 / 段落集合）", "幂等（已发布不再发）"],
            "now": stamp,
        }
    finally:
        conn.close()


def _parse(value: str):
    from datetime import datetime

    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


ACCEPT_EVENT = "daily.topic.artifact.manually_accepted"


def _op_request(op: dict[str, Any]) -> dict[str, Any]:
    try:
        parsed = json.loads(str(op.get("request") or ""))
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _verify_accept_target(
    op: dict[str, Any], *, persona_id: str, topic_id: str, run_id: str,
) -> None:
    """一个幂等键只认它当初认领的那一件事。

    键是"这件事做没做过"的凭据，不是"随便哪件事"的凭据。同一个键换一份产物、
    换一个主题，等于拿旧凭据给新目标背书；这里直接拒，让人换键，而不是按当初
    的目标返回一个"已做过"——那种"成功"会让人以为新目标也办妥了。
    """
    request = _op_request(op)
    claimed_run = str(request.get("run_id") or "")
    if (
        str(op.get("persona_id") or "") != persona_id
        or str(op.get("topic_id") or "") != topic_id
        or claimed_run != run_id
    ):
        raise Conflict(
            "这个幂等键已经用在别的人工操作上（人格 "
            f"{op.get('persona_id')} / 主题 {op.get('topic_id')} / 任务 "
            f"{claimed_run or '未记录'}）；换一个键，别用旧凭据改目标"
        )


def _published_accept_outcome(conn, run: dict[str, Any]) -> dict[str, Any] | None:
    """发布已经提交的话，把上次的结果从持久化的行里拼回来。

    产物正文、版本号、来源都在库里（``run.result_digest_revision_id`` +
    ``daily_topic_digest_revisions`` / ``daily_topic_digest_sources``），补回执
    不需要重新算，更不需要重新发布。
    """
    if str(run["status"]) != "published":
        return None
    revision_id = str(run["result_digest_revision_id"] or "")
    if not revision_id:
        raise Conflict(
            "任务已经发布，但库里没记下摘要版本（result_digest_revision_id 为空）；"
            "这不是能自动补的状态，请人工核对"
        )
    revision = conn.execute(
        "SELECT id,persona_id,topic_id FROM daily_topic_digest_revisions WHERE id=?",
        (revision_id,),
    ).fetchone()
    if (
        revision is None
        or str(revision["topic_id"]) != str(run["topic_id"])
        or str(revision["persona_id"]) != str(run["persona_id"])
    ):
        raise Conflict(
            f"任务记着发布到版本 {revision_id}，但库里找不到属于这个主题的版本；请人工核对"
        )
    sources = int(conn.execute(
        "SELECT COUNT(*) FROM daily_topic_digest_sources WHERE revision_id=?",
        (revision_id,),
    ).fetchone()[0])
    # "送进模型但没被引用"的材料：本轮写成 considered 且不挂版本号。
    considered = int(conn.execute(
        "SELECT COUNT(*) FROM daily_material_dispositions "
        "WHERE topic_id=? AND topic_round_no=? AND outcome='considered' "
        "AND digest_revision_id IS NULL",
        (str(run["topic_id"]), int(run["round_no"])),
    ).fetchone()[0])
    return {
        "status": "published", "run_id": str(run["id"]),
        "topic_id": str(run["topic_id"]), "revision_id": revision_id,
        "sources": sources, "considered": considered,
    }


def _accept_event_written(conn, persona_id: str, op_id: str) -> bool:
    """这条操作的事件已经写过了吗。

    补账会重跑一次"回填"，事件必须按 ``op_id`` 去重——否则一次人工接受在审计里
    留下两条一模一样的记录，看起来像接受了两次。
    """
    rows = conn.execute(
        "SELECT payload FROM daily_memory_events WHERE persona_id=? AND type=?",
        (persona_id, ACCEPT_EVENT),
    ).fetchall()
    for row in rows:
        try:
            payload = json.loads(str(row["payload"]))
        except ValueError:
            continue
        if isinstance(payload, dict) and str(payload.get("op_id") or "") == op_id:
            return True
    return False


def _write_accept_receipt(
    conn, *, op: dict[str, Any], persona_id: str, topic_id: str, run: dict[str, Any],
    outcome: dict[str, Any], stamp: str, note: str, operator: str, recovered: bool,
) -> bool:
    """把"做完了"和审计记录一起写下去。返回 False 表示别人已经先补上了。

    两件事必须同一个事务：操作记录说做完了、审计里却没有这一笔，账就对不上。
    """
    op_id = str(op["id"])
    request = _op_request(op)
    final_note = (note or "")[:300] or str(op.get("note") or "")
    final_operator = operator or str(request.get("operator") or "")
    result: dict[str, Any] = {
        "run_id": str(run["id"]), "topic_id": topic_id, "outcome": outcome,
        "waived": ["round_expires_at"], "note": final_note,
        "operator": final_operator,
    }
    if recovered:
        # 结果不是这次算出来的：发布早就提交了，只差回执。写明白，免得看账的人
        # 以为又发了一份。
        result["recovered"] = True
        result["recovered_from"] = "run.result_digest_revision_id"
    with tx(conn):
        updated = conn.execute(
            "UPDATE daily_topic_manual_ops SET state='done', result=?, note=?, finished_at=? "
            "WHERE id=? AND state<>'done'",
            (json.dumps(result, ensure_ascii=False), final_note, stamp, op_id),
        ).rowcount
        if updated == 0:
            return False
        if not _accept_event_written(conn, persona_id, op_id):
            daily_materials._event(
                conn, persona_id=persona_id, event_type=ACCEPT_EVENT,
                payload={
                    "topic_id": topic_id, "run_id": str(run["id"]),
                    "revision_id": outcome.get("revision_id"),
                    "round_no": int(run["round_no"]), "op_id": op_id,
                    "operator": final_operator, "waived": ["round_expires_at"],
                    "recovered": recovered,
                },
            )
    return True


def _resume_unfinished_accept(
    conn, *, op: dict[str, Any], persona_id: str, topic_id: str,
    run: dict[str, Any], stamp: str, note: str, operator: str,
) -> dict[str, Any] | None:
    """上一次认领了但没留结果：先看发布到底提交了没有。

    * 提交了 → 从持久化的行里补回执（**不重发、不重调模型**），返回成功/幂等；
    * 没提交 → 返回 None，交给调用方按正常路径重试发布（发布本身幂等）。

    以前这里直接走到 ``_accept_blockers``，被"已经发布过了"拒掉——明明发成了，
    操作记录却永远停在 ``claimed``，这条口子就是这么漏的。
    """
    outcome = _published_accept_outcome(conn, run)
    if outcome is None:
        return None
    if not _write_accept_receipt(
        conn, op=op, persona_id=persona_id, topic_id=topic_id, run=run,
        outcome=outcome, stamp=stamp, note=note, operator=operator, recovered=True,
    ):
        current = _op(conn, topic_id, KIND_ACCEPT, str(op["idempotency_key"]))
        return {
            "status": "duplicate", "op_id": str(op["id"]), "state": "done",
            "result": _op_result(current) if current is not None else None,
        }
    # 返回值与正常路径同一个形状：结果一律从操作行读回来，别在这里另拼一份
    # （``outcome`` 里也有 status，拼错就会把"accepted"盖成"published"）。
    refreshed = _op(conn, topic_id, KIND_ACCEPT, str(op["idempotency_key"]))
    return {"status": "accepted", "op_id": str(op["id"]), "state": "done",
            "recovered": True,
            **(_op_result(refreshed) if refreshed is not None
               else {"run_id": str(run["id"]), "topic_id": topic_id, "outcome": outcome})}


def accept_expired_artifact(
    settings: Settings, *, persona_id: str, topic_id: str, run_id: str,
    idempotency_key: str, note: str = "", operator: str = "", now: str | None = None,
) -> dict[str, Any]:
    """人工接受逾期产物：**零模型调用**，只把库里那份正文按原核验发布出去。

    为什么不跟发布合成一笔事务：发布本身就是一个事务（处理权、轮次、冻结输入
    都在里面核验），外面再套一层只会把 ``_settle_abort`` 的收尾也拽进来。这里
    的做法是"先认领幂等键 → 发布 → 回填结果"。认领行停在 ``claimed`` 有两种
    可能，必须分开处理：

    * 发布没提交（进程在发布前/中退出）→ 重试发布，发布自己幂等；
    * 发布已提交、只差回执（进程在发布后退出）→ **不能**再去发布：那会被
      "已经发布过了"拒掉，回执永远补不上。这时从 run 行与摘要版本/来源表把
      结果拼回来，补齐操作记录与审计事件（按 ``op_id`` 去重）。
    """
    key = str(idempotency_key or "").strip()
    if not key:
        raise InvalidRequest("人工操作必须带幂等键（idempotency_key）")
    stamp = _now(now)
    conn = connect(settings.db_path)
    try:
        topic = _topic(conn, persona_id, topic_id)
        run = _load_run(conn, persona_id, topic_id, run_id)
        prior = _op(conn, topic_id, KIND_ACCEPT, key)
        if prior is not None:
            _verify_accept_target(
                prior, persona_id=persona_id, topic_id=topic_id, run_id=run_id,
            )
            if str(prior["state"]) == "done":
                return {"status": "duplicate", "op_id": str(prior["id"]),
                        "result": _op_result(prior), "state": "done"}
            resumed = _resume_unfinished_accept(
                conn, op=prior, persona_id=persona_id, topic_id=topic_id,
                run=run, stamp=stamp, note=note, operator=operator,
            )
            if resumed is not None:
                return resumed

        blockers = _accept_blockers(conn, run, topic, stamp)
        if blockers:
            raise Conflict("；".join(blockers))

        request = {"run_id": run_id, "operator": operator}
        if prior is None:
            op_id = new_id("manualop")
            with tx(conn):
                conn.execute(
                    "INSERT INTO daily_topic_manual_ops "
                    "(id,persona_id,topic_id,kind,idempotency_key,state,request,result,note,"
                    "created_at) VALUES (?,?,?,?,?,'claimed',?,'',?,?)",
                    (op_id, persona_id, topic_id, KIND_ACCEPT, key,
                     json.dumps(request, ensure_ascii=False), note[:300], stamp),
                )
            prior = _op(conn, topic_id, KIND_ACCEPT, key)
            if prior is None:
                raise Conflict("幂等记录写进去却读不回来，请重试")
        else:
            op_id = str(prior["id"])

        outcome = digests.publish_artifact(
            settings, run_id, token=str(run["token"]), now=stamp, allow_expired=True,
        )
        done = str(outcome.get("status")) in {
            "published", "declined", "already_published", "already_declined",
        }
        if not done:
            result = {
                "run_id": run_id, "topic_id": topic_id, "outcome": outcome,
                "waived": ["round_expires_at"], "note": note[:300], "operator": operator,
            }
            with tx(conn):
                conn.execute(
                    "UPDATE daily_topic_manual_ops SET state='failed', result=?, note=?, "
                    "finished_at=? WHERE id=?",
                    (json.dumps(result, ensure_ascii=False), note[:300], stamp, op_id),
                )
            return {"status": "rejected", "op_id": op_id, "state": "failed", **result}

        if not _write_accept_receipt(
            conn, op=prior, persona_id=persona_id, topic_id=topic_id, run=run,
            outcome=outcome, stamp=stamp, note=note, operator=operator, recovered=False,
        ):
            # 并发重试里别人先把回执写掉了：按重复处理，不覆盖它的结果。
            current = _op(conn, topic_id, KIND_ACCEPT, key)
            return {"status": "duplicate", "op_id": op_id, "state": "done",
                    "result": _op_result(current) if current is not None else None}
        refreshed = _op(conn, topic_id, KIND_ACCEPT, key)
        return {"status": "accepted", "op_id": op_id, "state": "done",
                **(_op_result(refreshed) or {})}
    finally:
        conn.close()


def rounds_history(
    settings: Settings, *, persona_id: str, topic_id: str,
) -> list[dict[str, Any]]:
    """只读：一轮一行，起止时间与结束原因。旧轮的材料/产物按 round_no 关联。"""
    conn = connect(settings.db_path)
    try:
        _topic(conn, persona_id, topic_id)
        return _rounds(conn, topic_id)
    finally:
        conn.close()
