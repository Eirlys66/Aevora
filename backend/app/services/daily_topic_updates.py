"""已有摘要的增量更新：更新轮 + 既有积压的接入（本批不做覆盖检查、不调模型）。

**这一批只解决一件事**：active 主题里躺着的那批材料（已归入、没有处理记录、还躺在
早已关闭的候选轮里），在更新功能上线后要怎么被"认领"进一个更新轮。不接它们，
"增量更新"就只对新材料生效，旧料永远等不到下一次。

三个概念，先分清再读代码：

* **候选轮**（`kind='candidate'`）：主题还没转正时攒材料的那一轮。14 天期限、
  到期即不能发布——口径一个字不动。
* **更新轮**（`kind='update'`）：主题已有摘要，给摘要攒增量材料的那一轮。
  `expires_at` 是**最长等待触发线**（本轮最早一份材料的原归属时间 + 168 小时），
  **不是硬截止**：到点只是"不等够数量也要看一次"，等到了随时可以看；材料一天来
  两批、两批都达标就是两次更新，当前没有"每日最多一次"的限制。
* **原归属时间**（`round_materials.added_at`）：这份材料第一次被归入这个主题的时间。
  接入积压时**保留原值**，不写"今天"——等待时间是从那时候开始算的，改写等于替它
  重新排队，而这批料恰恰是已经排了很久的。

接入的边界（对着代码看要能对上）：

1. 只接 `status='active'` 的主题。候选的轮次由 `manual_round.py` 管，两条路不混。
2. 只接**仍有效**的材料：T1 仍 `active`、材料指向的仍是当前 revision、判定仍
   `is_current` 且是 `assign`/`propose`。
3. **已处理、已释放的一律不接**：对这个主题存在任何终态处理记录（`absorbed` /
   `synthesized` / `considered` / `no_change` / `released_expired` / `rejected`）就排除。
   要让已释放的材料回来，走 `manual_round.py --include-released` 那条显式路径，
   不是"等得够久就自动回流"。
4. **不写 disposition、不改判定、不碰任何 T1**：只补"它属于哪个更新轮"。
5. **同一个主题同时只有一个进行中的更新轮**：有就复用，没有才开（`round_no+1`）。
   轮次选择与成员登记在**同一个事务**里完成；成员唯一键兜住重复登记。
6. **零模型调用**：本模块不进任何模型分支，`update` 开关默认关闭，后台更新循环
   还没接上。

只读预览与显式执行分开：`preview_adoption` 一行都不写，`adopt_pending` 才落库。
入口是 `scripts/adopt_pending.py`（必须显式 `--instance`，与人工恢复同一套核验）。
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, InvalidRequest, NotFound
from ..ids import new_id
from . import daily_materials, daily_topic_digests as digests

KIND_UPDATE = "update"
# 更新轮的两种结束方式（写进 rounds.close_reason）。本批只定义、不用：关轮发生在
# "发布更新"或"明确 NO_CHANGE"那一批，但现在就把取值定下来，免得下次再改 CHECK。
CLOSE_UPDATED = "updated"
CLOSE_NO_CHANGE = "no_change"
ADOPT_EVENT = "daily.topic.update.adopted"
ATTRIBUTION_KINDS = ("assign", "propose")


def _now(value: str | None) -> str:
    return digests._now(value)


class _NothingToDo(Exception):
    """唯一键把插入全挡住了：事务回滚，按"没有新增"回报。"""


def _topic(conn, persona_id: str, topic_id: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM daily_topics WHERE id=? AND persona_id=?", (topic_id, persona_id),
    ).fetchone()
    if row is None:
        raise NotFound("主题不存在或不属于该人格")
    return dict(row)


def _open_update_round(conn, topic_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM daily_topic_rounds "
        "WHERE topic_id=? AND kind=? AND closed_at IS NULL",
        (topic_id, KIND_UPDATE),
    ).fetchone()
    return dict(row) if row is not None else None


def _rounds(conn, topic_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT r.*,"
        " (SELECT COUNT(*) FROM daily_topic_synthesis_runs s"
        "   WHERE s.topic_id=r.topic_id AND s.round_no=r.round_no) AS runs_total"
        " FROM daily_topic_rounds r WHERE r.topic_id=? ORDER BY r.round_no",
        (topic_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def _hours_between(start: str, now: str) -> float:
    try:
        left = datetime.fromisoformat(str(start).replace("Z", "+00:00"))
        right = datetime.fromisoformat(str(now).replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    return round((right - left).total_seconds() / 3600, 1)


# ─────────────────────────────────────────────────────────────
# 积压：谁是成员、还能不能用、为什么不能用
# ─────────────────────────────────────────────────────────────
# 为什么从 `round_materials` 出发而不是从 `daily_material_pool` 出发：积压的定义是
# "已经被归入这个主题、但一直没有被处理"，那是轮次成员 + 没有终态处理记录两件事
# 叠在一起。只扫材料池会把"从没归入过这个主题"的料也拉进来。
_BACKLOG_SQL = (
    "SELECT rm.material_id, MIN(rm.added_at) AS first_added_at,"
    " GROUP_CONCAT(DISTINCT rm.round_no) AS round_nos,"
    " p.memory_id, p.revision_id, p.paragraph_count,"
    " m.title AS memory_title, m.status AS memory_status,"
    " m.current_revision_id, r.state AS revision_state,"
    " j.id AS judgement_id, j.judgement, j.paragraph_refs,"
    " (SELECT COUNT(*) FROM daily_material_dispositions d"
    "   WHERE d.material_id=rm.material_id AND d.topic_id=rm.topic_id) AS disposition_count,"
    " (SELECT d.outcome FROM daily_material_dispositions d"
    "   WHERE d.material_id=rm.material_id AND d.topic_id=rm.topic_id"
    "   ORDER BY d.closed_at DESC, d.id DESC LIMIT 1) AS last_outcome"
    " FROM daily_topic_round_materials rm"
    " JOIN daily_material_pool p ON p.id=rm.material_id AND p.persona_id=rm.persona_id"
    " LEFT JOIN daily_memories m ON m.id=p.memory_id AND m.persona_id=p.persona_id"
    " LEFT JOIN daily_memory_revisions r ON r.id=p.revision_id AND r.memory_id=p.memory_id"
    " LEFT JOIN daily_material_judgements j ON j.material_id=p.id"
    "      AND j.topic_id=rm.topic_id AND j.is_current=1"
    " WHERE rm.topic_id=? AND rm.persona_id=?"
    " GROUP BY rm.material_id"
    " ORDER BY first_added_at, rm.material_id"
)


def _classify(row: Any) -> tuple[bool, str]:
    """能不能接。返回（可以，理由）。理由只在不能接时有意义，且要说准。"""
    if int(row["disposition_count"] or 0) > 0:
        return False, f"已有处理记录（{row['last_outcome'] or '未知'}）"
    if str(row["memory_status"] or "") != "active":
        return False, f"T1 不在使用（status={row['memory_status'] or '缺失'}）"
    if str(row["current_revision_id"] or "") != str(row["revision_id"]):
        return False, "材料指向的 T1 版本已被替换"
    if str(row["revision_state"] or "") != "current":
        return False, f"T1 版本不是当前版本（state={row['revision_state'] or '缺失'}）"
    if row["judgement_id"] is None:
        return False, "没有指向该主题的当前判定"
    if str(row["judgement"]) not in ATTRIBUTION_KINDS:
        return False, f"判定是 {row['judgement']}，不纳入"
    return True, ""


def _backlog(conn, persona_id: str, topic_id: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for row in conn.execute(_BACKLOG_SQL, (topic_id, persona_id)).fetchall():
        ok, reason = _classify(row)
        items.append({
            "material_id": str(row["material_id"]),
            "memory_id": str(row["memory_id"]),
            "revision_id": str(row["revision_id"]),
            "memory_title": str(row["memory_title"] or "（标题缺失）"),
            "paragraph_count": int(row["paragraph_count"] or 0),
            "judgement_id": (
                str(row["judgement_id"]) if row["judgement_id"] is not None else None
            ),
            "judgement": str(row["judgement"] or ""),
            "judgement_paragraphs": sorted(
                int(ref) for ref in json.loads(row["paragraph_refs"] or "[]")
            ),
            "first_added_at": str(row["first_added_at"]),
            "member_rounds": sorted(
                int(part) for part in str(row["round_nos"] or "").split(",") if part
            ),
            "disposition_count": int(row["disposition_count"] or 0),
            "last_outcome": row["last_outcome"],
            "adoptable": ok,
            "reason": reason,
        })
    return items


# ─────────────────────────────────────────────────────────────
# 一个主题的接入视图（预览与执行共用）
# ─────────────────────────────────────────────────────────────
def _wait_line(settings: Settings, earliest: str | None, stamp: str) -> dict[str, Any]:
    """最长等待触发线：最早一份有效待处理的**原归属时间** + 168 小时。

    不到点不是错、到点也不是截止：它只回答"就算数量不够，什么时候该看一次"。
    """
    if earliest is None:
        return {"at": None, "satisfied": False, "hours_left": None,
                "wait_hours": int(settings.topic_update_wait_days) * 24}
    wait_hours = int(settings.topic_update_wait_days) * 24
    at = digests._iso_after(earliest, wait_hours * 3600)
    left = _hours_between(stamp, at)
    return {"at": at, "satisfied": at <= stamp, "hours_left": max(left, 0.0),
            "wait_hours": wait_hours}


def _topic_view(
    settings: Settings, conn, topic: dict[str, Any], stamp: str,
) -> dict[str, Any]:
    """一个主题的完整接入视图。**只读**：预览与执行都用它，执行在事务内重算一遍。"""
    topic_id = str(topic["id"])
    persona_id = str(topic["persona_id"])
    backlog = _backlog(conn, persona_id, topic_id)
    open_round = _open_update_round(conn, topic_id)
    if open_round is not None:
        round_no = int(open_round["round_no"])
        mode = "reuse"
    else:
        round_no = int(topic["current_round_no"]) + 1
        mode = "create"

    adoptable = [item for item in backlog if item["adoptable"]]
    skipped = [item for item in backlog if not item["adoptable"]]
    already = [item for item in adoptable if round_no in item["member_rounds"]]
    to_add = [item for item in adoptable if round_no not in item["member_rounds"]]

    # 接入后的待处理：目标的轮成员中"仍有效、且这一轮还没处理完"的那批。
    # 与综合用的定义同一口径（`_round_members`），不另造一套。
    pending_now = digests._round_members(conn, persona_id, topic_id, round_no) if mode == "reuse" else []
    pseudo = list(pending_now) + [
        {"judgement_paragraphs": item["judgement_paragraphs"]} for item in to_add
    ]
    earliest = min(
        [str(row["added_at"]) for row in pending_now]
        + [item["first_added_at"] for item in to_add],
        default=None,
    )
    expires = (
        str(open_round["expires_at"]) if open_round is not None
        else (digests._iso_after(earliest, int(settings.topic_update_wait_days) * 86400)
              if earliest else None)
    )

    return {
        "topic": {
            "id": topic_id,
            "name": str(topic["name"]),
            "status": str(topic["status"]),
            "current_round_no": int(topic["current_round_no"]),
            "blocked_reason": topic.get("synthesis_blocked_reason"),
            "blocked_at": topic.get("synthesis_blocked_at"),
            "digest_revision_id": topic.get("digest_revision_id"),
        },
        "target_round": {
            "round_no": round_no,
            "mode": mode,
            "kind": KIND_UPDATE,
            "started_at": stamp if mode == "create" else str(open_round["started_at"]),
            "expires_at": expires,
            "existing_members": len(pending_now) if mode == "reuse" else 0,
        },
        "adoptable": adoptable,
        "to_add": to_add,
        "already_in_round": already,
        "skipped": skipped,
        "pending": {
            "materials": len(pseudo),
            "paragraphs": sum(len(item["judgement_paragraphs"]) for item in pseudo),
            "widest": max(
                (len(item["judgement_paragraphs"]) for item in pseudo), default=0
            ),
        },
        "threshold": {
            "met": digests._threshold_met(pseudo, settings),
            "min_materials": int(settings.topic_digest_min_materials),
            "min_paragraphs": int(settings.topic_digest_min_paragraphs),
        },
        "wait_line": _wait_line(settings, earliest, stamp),
        "rounds": _rounds(conn, topic_id),
    }


def _active_topics(conn, persona_id: str | None) -> list[dict[str, Any]]:
    sql = "SELECT * FROM daily_topics WHERE status='active'"
    params: tuple[Any, ...] = ()
    if persona_id:
        sql += " AND persona_id=?"
        params = (persona_id,)
    sql += " ORDER BY round_started_at, id"
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


def preview_adoption(
    settings: Settings, *, persona_id: str | None = None, topic_id: str | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """只读：哪些 active 主题有积压、接哪些、接到第几轮、够不够阈值。**不写库。**"""
    stamp = _now(now)
    conn = connect(settings.db_path)
    try:
        if topic_id:
            if not persona_id:
                raise InvalidRequest("指定 topic 时必须同时给 persona")
            topic = _topic(conn, persona_id, topic_id)
            views = [_topic_view(settings, conn, topic, stamp)]
        else:
            views = [
                _topic_view(settings, conn, topic, stamp)
                for topic in _active_topics(conn, persona_id)
            ]
        return {
            "now": stamp,
            "persona_id": persona_id,
            "update_enabled": bool(settings.topic_update_enabled),
            "wait_days": int(settings.topic_update_wait_days),
            "model_calls": 0,
            "topics": views,
            "totals": {
                "topics": len(views),
                "with_backlog": sum(1 for view in views if view["to_add"]),
                "to_add": sum(len(view["to_add"]) for view in views),
                "skipped": sum(len(view["skipped"]) for view in views),
            },
        }
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────
# 显式接入
# ─────────────────────────────────────────────────────────────
def adopt_pending(
    settings: Settings, *, persona_id: str, topic_id: str,
    material_ids: list[str] | None = None, key: str = "", note: str = "",
    operator: str = "", now: str | None = None,
) -> dict[str, Any]:
    """把积压材料接进更新轮。**整笔一个事务**：选轮、建轮、登记成员、推进轮次。

    事务内重算一遍（不复用事务外的预览结论）：材料在"看到"和"写下"之间可能换版、
    被处理、被释放。任何一条不成立就整笔回滚，一行都不留。

    ``material_ids`` 为空 = 接入当前全部可接的（预览已经把清单列全了）；
    给了就逐个核对，有一个不合格整笔拒绝——不做"跳过坏的、接好的"。
    """
    requested = [str(item) for item in (material_ids or [])]
    stamp = _now(now)
    conn = connect(settings.db_path)
    try:
        topic = _topic(conn, persona_id, topic_id)
        if str(topic["status"]) != "active":
            raise Conflict(
                f"主题状态是 {topic['status']}，本入口只接已有摘要（active）主题的积压；"
                "候选的轮次请用 manual_round.py"
            )
        open_round = _open_update_round(conn, topic_id)
        if open_round is not None and int(open_round["round_no"]) != int(topic["current_round_no"]):
            raise Conflict(
                f"更新轮第 {open_round['round_no']} 轮未关闭，但主题当前轮次是 "
                f"{topic['current_round_no']}；账本与主题不一致，先人工核对"
            )

        view = _topic_view(settings, conn, topic, stamp)
        if requested:
            adoptable_ids = {item["material_id"] for item in view["adoptable"]}
            unknown = [item for item in requested if item not in adoptable_ids]
            if unknown:
                by_id = {item["material_id"]: item for item in view["skipped"]}
                reasons = [
                    f"{material_id}："
                    f"{by_id[material_id]['reason'] if material_id in by_id else '不是该主题的轮次成员'}"
                    for material_id in unknown
                ]
                raise InvalidRequest("材料不能接入：" + "；".join(reasons))
            chosen = set(requested)
        else:
            # 不点名 = 这份清单全要。``chosen`` 含"已经在轮里的"，这样回报能说清
            # "哪些是这次新加的、哪些本来就在"；只把 ``to_add`` 当要写的那批。
            chosen = {item["material_id"] for item in view["adoptable"]}
        wanted = [item["material_id"] for item in view["to_add"]
                  if item["material_id"] in chosen]
        already_ids = [item["material_id"] for item in view["already_in_round"]
                       if item["material_id"] in chosen]

        if not wanted:
            return {
                "status": "noop",
                "reason": (
                    "点名/预览里的材料都已经在更新轮里了，没有新增成员"
                    if view["adoptable"] else "这个主题没有可接入的积压材料"
                ),
                "topic_id": topic_id, "name": str(topic["name"]),
                "round_no": view["target_round"]["round_no"]
                if view["target_round"]["mode"] == "reuse" else None,
                "round_created": False,
                "adopted": [], "skipped": view["skipped"],
                "already_in_round": already_ids,
                "model_calls": 0,
            }

        adopted: list[dict[str, Any]] = []
        with tx(conn):
            # 事务内重算：材料可能刚被换版/处理/释放，主题也可能刚被别的进程推进。
            fresh_topic = _topic(conn, persona_id, topic_id)
            if str(fresh_topic["status"]) != "active":
                raise Conflict("主题状态已变化，请重新预览")
            fresh = _topic_view(settings, conn, fresh_topic, stamp)
            fresh_ids = {item["material_id"] for item in fresh["to_add"]}
            stale = [material_id for material_id in wanted if material_id not in fresh_ids]
            if stale:
                raise Conflict(
                    "这些材料在预览之后已失效或被处理，整笔未落地：" + "、".join(stale)
                )

            round_no, created = _ensure_update_round(
                conn, settings, fresh_topic, fresh, stamp,
            )
            for item in fresh["to_add"]:
                if item["material_id"] not in chosen:
                    continue
                inserted = conn.execute(
                    "INSERT OR IGNORE INTO daily_topic_round_materials "
                    "(id,persona_id,topic_id,round_no,material_id,judgement_id,added_at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (new_id("roundmat"), persona_id, topic_id, round_no,
                     item["material_id"], item["judgement_id"], item["first_added_at"]),
                ).rowcount
                if inserted:
                    adopted.append({
                        "material_id": item["material_id"],
                        "memory_title": item["memory_title"],
                        "judgement": item["judgement"],
                        "paragraphs": item["judgement_paragraphs"],
                        # 原归属时间，不是"今天"：等待时间从第一次归入算起。
                        "added_at": item["first_added_at"],
                    })

            if not adopted:
                # 唯一键把它们全挡住了（并发接入/重复执行）：整笔回滚，不改任何东西。
                raise _NothingToDo()

            expires = _recompute_expires(conn, settings, topic_id, round_no)
            pending = digests._round_members(conn, persona_id, topic_id, round_no)
            result = {
                "topic_id": topic_id, "name": str(fresh_topic["name"]),
                "round_no": round_no, "round_created": created,
                "round_expires_at": expires,
                "adopted": adopted,
                "skipped": [
                    {"material_id": item["material_id"],
                     "memory_title": item["memory_title"], "reason": item["reason"]}
                    for item in fresh["skipped"]
                ],
                "already_in_round": already_ids,
                "pending": {
                    "materials": len(pending),
                    "paragraphs": sum(
                        len(item["judgement_paragraphs"]) for item in pending
                    ),
                },
                "threshold": {
                    "met": digests._threshold_met(pending, settings),
                    "min_materials": int(settings.topic_digest_min_materials),
                    "min_paragraphs": int(settings.topic_digest_min_paragraphs),
                },
                "wait_line": _wait_line(
                    settings,
                    min((str(row["added_at"]) for row in pending), default=None),
                    stamp,
                ),
                "note": note[:300], "operator": operator, "key": key[:120],
                "model_calls": 0,
            }
            daily_materials._event(
                conn, persona_id=persona_id, event_type=ADOPT_EVENT,
                payload={
                    "topic_id": topic_id, "round_no": round_no,
                    "round_created": created,
                    "material_ids": [item["material_id"] for item in adopted],
                    "skipped": len(fresh["skipped"]),
                    "operator": operator, "note": note[:300], "key": key[:120],
                },
            )
        return {"status": "adopted", **result}
    except _NothingToDo:
        still_open = _open_update_round(conn, topic_id)
        return {
            "status": "noop",
            "reason": "这些材料已经在更新轮里了（并发或重复执行），没有新增成员",
            "topic_id": topic_id, "name": str(topic["name"]),
            "round_no": int(still_open["round_no"]) if still_open else None,
            "round_created": False, "adopted": [], "model_calls": 0,
        }
    finally:
        conn.close()


def _ensure_update_round(
    conn, settings: Settings, topic: dict[str, Any], view: dict[str, Any], stamp: str,
) -> tuple[int, bool]:
    """拿到要写的更新轮：（轮号，是否新建）。

    复用与新建都在 ``daily_materials.ensure_open_update_round`` 里——新材料自动进
    更新轮走的是同一个函数，两条路不能各写一份"怎么开轮"。这里只把等待时长算出来
    传进去，**不重复实现轮次推进**。
    """
    return daily_materials.ensure_open_update_round(
        conn, persona_id=str(topic["persona_id"]), topic_id=str(topic["id"]),
        stamp=stamp, wait_hours=int(settings.topic_update_wait_days) * 24,
    )


def _recompute_expires(conn, settings: Settings, topic_id: str, round_no: int) -> str:
    """按本轮最早一份材料的**原归属时间**重算最长等待线（只对未关闭的轮）。"""
    return daily_materials.recompute_update_round_expiry(
        conn, topic_id=topic_id, round_no=round_no,
        wait_hours=int(settings.topic_update_wait_days) * 24,
    )
