"""月度认知整理（批次任务）：对全部活跃 T3 做 合并/连线/升格/保留/沉淀。

三条硬约束（都是设计时定死的，不是实现细节）：

* **批次封口**：规划输入按字符预算装箱，连线组不拆；装不下的留到下一批。
  上一批 ``done`` 之前不开下一批——"当前批没有新动作"是开新批的前提。
* **计数只在这里推进**：整理到（合并/连线/升格/沉淀）→ ``review_miss_count``
  清零；保留不动 → +1；到 2 自动 inactive。用户发起的心语卡整理不推计数。
* **连线组共享**：组内任一条被整理到 = 全组清零；否则组内本批条目一起 +1。

处理权沿用主题更新那一套：``token`` + 租约，所有写操作在同一事务里核 token
与状态；未执行的过期批作废。已发布的 applied 批次必须恢复收尾，不能作废。
"""

from __future__ import annotations

from ..model_profiles import character_capacity

import json
import re
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from ..clock import local_day, utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, InvalidRequest, NotFound, ServiceUnavailable
from ..ids import canonical_digest, new_id
from .. import model_profiles
from . import daily_core_memories, daily_self_awareness

ACTIONS = ("merge", "link", "promote", "keep", "sink")

_LEASE_SECONDS = 900
_BATCHES_PER_MONTH_LIMIT = 50
_ENTRY_OVERHEAD_CHARS = 60
_ENTRY_BODY_CHARS = 800
_MIN_ENTRY_BODY_CHARS = 120
_PLAN_RESERVE_CHARS = 4000


# ── 时间 ──────────────────────────────────────────────────────────


def _month_of(now: str, tz_name: str) -> str:
    return local_day(now, tz_name).strftime("%Y-%m")


def _month_start_utc(month: str, tz_name: str) -> str:
    dt = datetime.fromisoformat(f"{month}-01T00:00:00").replace(tzinfo=ZoneInfo(tz_name))
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _next_month(month: str) -> str:
    year, mon = int(month[:4]), int(month[5:7])
    return f"{year + 1:04d}-01" if mon == 12 else f"{year:04d}-{mon + 1:02d}"


def _plus_seconds(now: str, seconds: int) -> str:
    dt = datetime.fromisoformat(now.replace("Z", "+00:00"))
    return (dt + timedelta(seconds=seconds)).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _month_bounds(month: str, tz_name: str) -> tuple[str, str]:
    return _month_start_utc(month, tz_name), _month_start_utc(_next_month(month), tz_name)


def _as_dt(value: Any) -> datetime:
    """时间戳统一成 aware datetime：库里有的带微秒、有的不带，字符串比不了。"""
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


# ── 状态 ──────────────────────────────────────────────────────────


def review_state(settings: Settings, persona_id: str) -> dict[str, Any] | None:
    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            "SELECT * FROM daily_cognition_review_state WHERE persona_id=?", (persona_id,)
        ).fetchone()
        return dict(row) if row is not None else None
    finally:
        conn.close()


def _advance_state(conn, persona_id: str, month: str, tz_name: str, now: str) -> None:
    next_due = _month_start_utc(_next_month(month), tz_name)
    conn.execute(
        "INSERT INTO daily_cognition_review_state (persona_id,last_month,next_due_at,updated_at) "
        "VALUES (?,?,?,?) ON CONFLICT(persona_id) DO UPDATE SET "
        "last_month=excluded.last_month,next_due_at=excluded.next_due_at,updated_at=excluded.updated_at",
        (persona_id, month, next_due, now),
    )


def _ensure_state(conn, persona_id: str, month: str, tz_name: str, now: str) -> str:
    row = conn.execute(
        "SELECT next_due_at FROM daily_cognition_review_state WHERE persona_id=?", (persona_id,)
    ).fetchone()
    if row is not None:
        return str(row["next_due_at"])
    next_due = _month_start_utc(month, tz_name)
    conn.execute(
        "INSERT INTO daily_cognition_review_state (persona_id,last_month,next_due_at,updated_at) "
        "VALUES (?,?,?,?)",
        (persona_id, None, next_due, now),
    )
    return next_due


# ── 收集与装箱 ────────────────────────────────────────────────────


def _entry_rows(conn, persona_id: str, include_ids: set[str] | None = None) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT sa.id AS t3_id, sa.title, sa.created_at, sa.updated_at, "
        "revision.relative_path, revision.sha256, sa.current_revision_id "
        "FROM daily_self_awareness sa "
        "JOIN daily_self_awareness_revisions revision ON revision.id=sa.current_revision_id "
        "WHERE sa.persona_id=? AND sa.status='active' ORDER BY sa.updated_at, sa.id",
        (persona_id,),
    ).fetchall()
    seen = {str(row["t3_id"]) for row in rows}
    if include_ids:
        # 收尾时本批已 sunk/merged 的条目已不是 active，但它们的组关系仍要参与
        # 计数判定（"组内任一条被整理到 = 全组清零"），所以按批内 ID 补回来。
        missing = sorted(set(include_ids) - seen)
        if missing:
            rows = list(rows) + conn.execute(
                "SELECT sa.id AS t3_id, sa.title, sa.created_at, sa.updated_at, "
                "revision.relative_path, revision.sha256 FROM daily_self_awareness sa "
                "JOIN daily_self_awareness_revisions revision ON revision.id=sa.current_revision_id "
                f"WHERE sa.persona_id=? AND sa.id IN ({','.join('?' * len(missing))})",
                (persona_id, *missing),
            ).fetchall()
    return [dict(row) for row in rows]


def _group_entries(
    settings: Settings, conn, persona_id: str, include_ids: set[str] | None = None,
) -> tuple[list[list[dict[str, Any]]], list[str]]:
    """按连线组切块。返回 (groups, unreadable_ids)。"""
    rows = _entry_rows(conn, persona_id, include_ids)
    active = {row["t3_id"]: row for row in rows}
    parent = {t3_id: t3_id for t3_id in active}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for edge in conn.execute(
        "SELECT entry_id, related_entry_id FROM daily_cognition_links "
        "WHERE persona_id=? AND kind='connected'", (persona_id,),
    ).fetchall():
        a, b = str(edge[0]), str(edge[1])
        if a in active and b in active:
            union(a, b)

    buckets: dict[str, list[dict[str, Any]]] = {}
    for t3_id, row in active.items():
        buckets.setdefault(find(t3_id), []).append(row)

    groups: list[list[dict[str, Any]]] = []
    unreadable: list[str] = []
    for members in buckets.values():
        enriched: list[dict[str, Any]] = []
        for row in sorted(members, key=lambda item: (item["updated_at"], item["t3_id"])):
            try:
                body = daily_self_awareness._read_body(settings, row)
            except ServiceUnavailable:
                unreadable.append(str(row["t3_id"]))
                continue
            enriched.append({**row, "body": body})
        if enriched:
            groups.append(enriched)
    groups.sort(key=lambda group: (min(item["updated_at"] for item in group), group[0]["t3_id"]))
    return groups, unreadable


def _cost(entry: dict[str, Any]) -> int:
    return len(entry["title"]) + min(len(entry["body"]), _ENTRY_BODY_CHARS) + _ENTRY_OVERHEAD_CHARS


def _effective_budget(settings: Settings, batch_chars: int | None) -> int:
    wanted = int(batch_chars or settings.cognition_review_batch_chars)
    try:
        profile = model_profiles.get_chat_profile(settings, "memory_processing")
        ceiling = character_capacity(profile)
    except Exception:  # noqa: BLE001 — 档案缺失不阻塞，退配置值
        ceiling = 0
    if ceiling > _PLAN_RESERVE_CHARS:
        wanted = min(wanted, ceiling - _PLAN_RESERVE_CHARS)
    return max(wanted, _MIN_ENTRY_BODY_CHARS + _ENTRY_OVERHEAD_CHARS)


def _pack(groups: list[list[dict[str, Any]]], budget: int) -> tuple[list[dict[str, Any]], int, int]:
    """按组装箱：组不拆。返回 (included, remaining_count, used_chars)。"""
    included: list[dict[str, Any]] = []
    remaining = 0
    used = 0
    for group in groups:
        group_cost = sum(_cost(entry) for entry in group)
        if used + group_cost <= budget:
            included.extend({"t3_id": entry["t3_id"], "title": entry["title"],
                             "body": entry["body"][:_ENTRY_BODY_CHARS],
                             "revision_id": entry["current_revision_id"]} for entry in group)
            used += group_cost
            continue
        if not included and len(group) <= budget // (_MIN_ENTRY_BODY_CHARS + _ENTRY_OVERHEAD_CHARS):
            # 单组就超预算：把正文压到最长（不拆组），至少让一批能推进
            share = max(budget - _ENTRY_OVERHEAD_CHARS * len(group), _MIN_ENTRY_BODY_CHARS) // len(group)
            for entry in group:
                included.append({"t3_id": entry["t3_id"], "title": entry["title"],
                                 "body": entry["body"][:share],
                                 "revision_id": entry["current_revision_id"]})
            used = budget
            continue
        remaining += len(group)
    return included, remaining, used


# ── 开批 / 计划 / 执行 / 收尾 ─────────────────────────────────────


def _month_covered(conn, persona_id: str, month: str, tz_name: str) -> tuple[set[str], set[str]]:
    """本月已整理过的条目与本月整理产物。

    覆盖判定只认没有作废的批次：aborted 的批没有真正整理，条目回到待办池，
    否则一次模型不听话就把整月待办蒸发掉。产物（合并/升格的新条目）本月
    不再重入——刚提炼出来的条目下个月再审，同月再审只会给它平白记一次保留。
    """
    covered = {str(row[0]) for row in conn.execute(
        "SELECT DISTINCT item.t3_id FROM daily_cognition_review_items item "
        "JOIN daily_cognition_review_runs run ON run.id=item.run_id "
        "WHERE item.persona_id=? AND run.month=? "
        "AND run.status IN ('running','planned','applied','done')",
        (persona_id, month),
    ).fetchall()}
    start, end = _month_bounds(month, tz_name)
    products = {str(row[0]) for row in conn.execute(
        "SELECT DISTINCT sa2.id FROM daily_self_awareness sa "
        "JOIN daily_self_awareness sa2 ON sa2.id=sa.resolved_into "
        "WHERE sa.persona_id=? AND sa.resolved_kind IN ('merged','promoted') "
        "AND sa.resolved_into IS NOT NULL AND sa2.created_at>=? AND sa2.created_at<?",
        (persona_id, start, end),
    ).fetchall()}
    return covered, products


def _roster_ids(conn, persona_id: str, month: str) -> set[str]:
    """本轮名单。第一批开批时落库，之后只认它，不再看时间戳。"""
    return {str(row[0]) for row in conn.execute(
        "SELECT t3_id FROM daily_cognition_review_roster WHERE persona_id=? AND month=?",
        (persona_id, month),
    ).fetchall()}


def _save_roster(conn, persona_id: str, month: str, t3_ids: set[str], now: str) -> None:
    for t3_id in sorted(t3_ids):
        conn.execute(
            "INSERT OR IGNORE INTO daily_cognition_review_roster "
            "(persona_id,month,t3_id,added_at) VALUES (?,?,?,?)",
            (persona_id, month, t3_id, now),
        )


def _covered_ids(conn, persona_id: str, month: str) -> set[str]:
    """本月进过批（未作废）的条目。v112 之前的库用它近似"名单"。"""
    return {str(row[0]) for row in conn.execute(
        "SELECT DISTINCT item.t3_id FROM daily_cognition_review_items item "
        "JOIN daily_cognition_review_runs run ON run.id=item.run_id "
        "WHERE item.persona_id=? AND run.month=? "
        "AND run.status IN ('running','planned','applied','done')",
        (persona_id, month),
    ).fetchall()}


def _round_start(conn, persona_id: str, month: str) -> str | None:
    """本轮整理开始的时间：本月第一个没作废的批的 started_at。

    名单在这一刻固定——之后新建的认知、本轮产生的合并产物，都不进后续批次。
    作废的批不算：它没有真正开始过一轮，重开时名单应当重新固定。
    """
    row = conn.execute(
        "SELECT MIN(started_at) FROM daily_cognition_review_runs "
        "WHERE persona_id=? AND month=? AND status!='aborted'",
        (persona_id, month),
    ).fetchone()
    return str(row[0]) if row is not None and row[0] else None


def _merge_key(members: list[str] | tuple[str, ...]) -> str:
    """合并正文的内容键：成员按 id 排序后以 | 连接。两两合并时与旧键完全一致。"""
    return "merge:" + "|".join(sorted(str(member) for member in members))


def _merge_groups(items: list[dict[str, Any]]) -> list[list[str]]:
    """把「谁并进谁」还原成合并组（无向图连通分量，组内按 id 排序）。

    只认 ``action='merge'`` 的声明。模型写 A→B、A→[B,C]、A→B 且 B→C 都是同一
    件事：这几条讲的是同一件事，该合成一条。旧实现只支持两两成对，链式一律
    当作"歧义"作废——合并不限数量之后，链式就是三条一组，没有别的解释。
    """
    parent: dict[str, str] = {}

    def find(node: str) -> str:
        parent.setdefault(node, node)
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    involved: set[str] = set()
    for item in items:
        if str(item.get("action") or "") != "merge":
            continue
        first = str(item.get("t3_id") or "")
        second = str(item.get("target_t3_id") or "")
        if not first or not second or first == second:
            continue
        involved.update((first, second))
        left, right = find(first), find(second)
        if left != right:
            parent[right] = left
    if not involved:
        return []
    buckets: dict[str, list[str]] = {}
    for node in involved:
        buckets.setdefault(find(node), []).append(node)
    return [sorted(members) for members in buckets.values() if len(members) > 1]


def _month_has_new(
    conn, persona_id: str, month: str, tz_name: str, now: str,
) -> tuple[bool, int, str | None]:
    """上一轮名单之外，还有没有活跃认知没被审过。

    判据是名单，不是时间戳：上一轮开始那一刻固定下来的名单落在 items 里，本轮
    之外新建的条目天然不在名单上——整理期间新增的那批也一样，不会被漏掉。没有
    时间窗口就不会有"边界那一秒"的误差。

    从来没有成功整理过（没有 done 批）时名单为空，全部存量都算新增——否则第一
    次启用整理会永久空转，老条目永远进不了名单。
    """
    last = conn.execute(
        "SELECT month FROM daily_cognition_review_runs WHERE persona_id=? AND status='done' "
        "ORDER BY finished_at DESC, started_at DESC LIMIT 1", (persona_id,),
    ).fetchone()
    if last is None:
        count = int(conn.execute(
            "SELECT COUNT(*) FROM daily_self_awareness WHERE persona_id=? AND status='active' "
            "AND current_revision_id IS NOT NULL", (persona_id,),
        ).fetchone()[0])
        return count > 0, count, None

    roster_month = str(last["month"])
    # 老库（v112 及以前）没有名单表，只能拿那轮进过批的条目近似。
    roster = _roster_ids(conn, persona_id, roster_month) or _covered_ids(
        conn, persona_id, roster_month)
    active_ids = {str(row[0]) for row in conn.execute(
        "SELECT id FROM daily_self_awareness WHERE persona_id=? AND status='active' "
        "AND current_revision_id IS NOT NULL", (persona_id,),
    ).fetchall()}
    count = len(active_ids - roster) if roster else len(active_ids)
    return count > 0, count, _round_start(conn, persona_id, roster_month)


def open_batch(
    settings: Settings, persona_id: str, *, now: str | None = None,
    batch_chars: int | None = None, force: bool = False,
) -> dict[str, Any]:
    """开一批整理。返回 opened / not_due / batch_pending / empty / batch_limit。

    ``force`` 只跳过"是否到期"与"本月有没有新增"这两道闸门（验收/手工补跑
    用）；封批预算、租约、token 校验一律照旧。
    """
    now = now or utcnow_iso()
    month = _month_of(now, settings.owner_timezone)
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            if conn.execute("SELECT 1 FROM daily_personas WHERE id=?", (persona_id,)).fetchone() is None:
                raise NotFound("人格不存在")
            # 已发布的动作只能完成收尾，不能作废重做；包括跨月重启。
            for pending in conn.execute(
                "SELECT id,token FROM daily_cognition_review_runs WHERE persona_id=? AND status='applied' "
                "ORDER BY month,batch_no", (persona_id,),
            ).fetchall():
                close_batch(settings, str(pending["id"]), str(pending["token"]), now=now, _conn=conn)
            next_due = _ensure_state(conn, persona_id, month, settings.owner_timezone, now)
            if not force and now < next_due:
                return {"status": "not_due", "month": month, "next_due_at": next_due}

            # 过期租约：直接作废，不接手未完成的现场
            conn.execute(
                "UPDATE daily_cognition_review_runs SET status='aborted',finished_at=?,"
                "summary=? WHERE persona_id=? AND status IN ('running','planned') "
                "AND lease_expires_at<?",
                (now, json.dumps({"reason": "lease_expired"}, ensure_ascii=False),
                 persona_id, now),
            )
            last = conn.execute(
                "SELECT id,status,batch_no FROM daily_cognition_review_runs "
                "WHERE persona_id=? AND month=? ORDER BY batch_no DESC LIMIT 1",
                (persona_id, month),
            ).fetchone()
            # 只有真正在手里的批才拦下一批；aborted（含租约过期作废）已经放下，
            # 拦住它等于这个月再也不会整理。
            if last is not None and str(last["status"]) in {"running", "planned", "applied"}:
                return {"status": "batch_pending", "month": month,
                        "run_id": last["id"], "state": last["status"]}

            # 本月还没整理过时先看有没有新东西：没有新增就不开这一轮，也不推进
            # next_due_at——月中冒出新条目时还能在本月被抓到。本月已经跑过一轮的，
            # 走下面的覆盖判定与 empty 封月，不然封不了月、轮询会一直空转。
            if not force:
                done_this_month = conn.execute(
                    "SELECT 1 FROM daily_cognition_review_runs "
                    "WHERE persona_id=? AND month=? AND status='done' LIMIT 1",
                    (persona_id, month),
                ).fetchone()
                if done_this_month is None:
                    has_new, new_count, since = _month_has_new(
                        conn, persona_id, month, settings.owner_timezone, now,
                    )
                    if not has_new:
                        # 本月判定完毕：没有新增就不审，到期直接推到下月 1 号。
                        # 月中后来冒出的条目不会因此漏掉——下一轮的窗口从上次
                        # 整理结束算起，跟它落在哪个月无关。
                        _advance_state(conn, persona_id, month,
                                       settings.owner_timezone, now)
                        return {"status": "no_new", "month": month,
                                "next_due_at": _month_start_utc(
                                    _next_month(month), settings.owner_timezone),
                                "since": since, "new_count": new_count}

            batch_no = int(conn.execute(
                "SELECT COALESCE(MAX(batch_no),0) FROM daily_cognition_review_runs "
                "WHERE persona_id=? AND month=?", (persona_id, month),
            ).fetchone()[0]) + 1
            if batch_no > _BATCHES_PER_MONTH_LIMIT:
                _advance_state(conn, persona_id, month, settings.owner_timezone, now)
                return {"status": "batch_limit", "month": month}

            groups, unreadable = _group_entries(settings, conn, persona_id)
            covered, products = _month_covered(conn, persona_id, month, settings.owner_timezone)
            if covered or products:
                groups = [
                    [entry for entry in group
                     if entry["t3_id"] not in covered and entry["t3_id"] not in products]
                    for group in groups
                ]
                groups = [group for group in groups if group]
            # 本轮名单：第一批开批时把当时全部活跃认知一次性落库，之后的分批只
            # 认这份名单。整理期间新增的条目、本轮产生的合并产物都不在名单上，
            # 留到下月——它们既不会混进本批，也不会被漏掉（下月名单差集会抓到）。
            round_start = _round_start(conn, persona_id, month)
            roster = _roster_ids(conn, persona_id, month)
            deferred = 0
            if roster:
                before_count = sum(len(group) for group in groups)
                groups = [
                    [entry for entry in group if entry["t3_id"] in roster]
                    for group in groups
                ]
                groups = [group for group in groups if group]
                deferred = before_count - sum(len(group) for group in groups)
            elif round_start is None:
                # 本轮从这里开始：名单就是此刻的活跃认知（这一步之后才有边界）
                _save_roster(conn, persona_id, month,
                             {entry["t3_id"] for group in groups for entry in group}, now)
            else:
                # v112 之前的库没有名单，只能按本轮开始时间兜底
                before_count = sum(len(group) for group in groups)
                groups = [
                    [entry for entry in group
                     if _as_dt(entry["created_at"]) <= _as_dt(round_start)]
                    for group in groups
                ]
                groups = [group for group in groups if group]
                deferred = before_count - sum(len(group) for group in groups)

            if not groups:
                # 本月待办已全部覆盖（或本来就没有）→ 封月，推进到下月。
                # 没有这一步，每小时轮询会把同一批"保留不动"反复送审，
                # 直到 miss 攒满 2 被误沉淀。
                _advance_state(conn, persona_id, month, settings.owner_timezone, now)
                return {"status": "empty", "month": month, "unreadable": unreadable,
                        "covered": len(covered), "products": len(products),
                        "deferred": deferred}

            budget = _effective_budget(settings, batch_chars)
            included, remaining, used = _pack(groups, budget)
            if not included:
                return {"status": "budget_too_small", "month": month, "budget": budget}

            run_id = new_id("cogr")
            token = new_id("cogrtok")
            conn.execute(
                "INSERT INTO daily_cognition_review_runs (id,persona_id,month,batch_no,status,"
                "token,lease_expires_at,batch_chars,summary,started_at,created_at) "
                "VALUES (?,?,?,?,'running',?,?,?,?,?,?)",
                (run_id, persona_id, month, batch_no, token,
                 _plus_seconds(now, _LEASE_SECONDS), budget,
                 json.dumps({"included": len(included), "remaining": remaining,
                             "used_chars": used, "unreadable": unreadable,
                             "input_revisions": {entry["t3_id"]: entry["revision_id"] for entry in included}}, ensure_ascii=False),
                 now, now),
            )
            for entry in included:
                conn.execute(
                    "INSERT INTO daily_cognition_review_items (run_id,persona_id,t3_id,created_at) "
                    "VALUES (?,?,?,?)", (run_id, persona_id, entry["t3_id"], now),
                )
    finally:
        conn.close()
    return {"status": "opened", "month": month, "run_id": run_id, "token": token,
            "batch_no": batch_no, "budget": budget, "used_chars": used,
            "round_started_at": round_start or now, "deferred": deferred,
            "entries": included, "remaining": remaining, "unreadable": unreadable}


def _load_run(conn, run_id: str) -> Any:
    run = conn.execute("SELECT * FROM daily_cognition_review_runs WHERE id=?", (run_id,)).fetchone()
    if run is None:
        raise NotFound("整理批次不存在")
    return run


def _check_token(run, token: str, now: str, expected: tuple[str, ...]) -> None:
    if str(run["status"]) not in expected:
        raise Conflict(f"整理批次当前状态不可写：{run['status']}")
    if str(run["token"]) != str(token):
        raise Conflict("整理批次处理权已转移")
    if str(run["lease_expires_at"]) < now:
        raise Conflict("整理批次租约已过期")


def _check_input_revisions(conn, run) -> None:
    snapshots = json.loads(run["summary"] or "{}").get("input_revisions")
    ids = {str(row[0]) for row in conn.execute(
        "SELECT t3_id FROM daily_cognition_review_items WHERE run_id=?", (run["id"],))}
    if not isinstance(snapshots, dict) or set(snapshots) != ids:
        raise Conflict("整理批次缺少输入版本快照，请作废后重新规划")
    for entity_id, revision_id in snapshots.items():
        row = conn.execute(
            "SELECT status,current_revision_id FROM daily_self_awareness WHERE id=? AND persona_id=?",
            (entity_id, run["persona_id"]),
        ).fetchone()
        pending = conn.execute(
            "SELECT 1 FROM daily_self_awareness_revisions WHERE self_awareness_id=? AND state='pending'",
            (entity_id,),
        ).fetchone()
        if row is None or row["status"] != "active" or row["current_revision_id"] != revision_id or pending:
            raise Conflict("认知条目在整理期间已变化，请重新规划")


def record_plan(
    settings: Settings, run_id: str, token: str, decisions: list[dict[str, Any]],
    *, now: str | None = None,
) -> dict[str, Any]:
    """写动作表。执行层不接受"未判断"的行，必须覆盖本批每条认知。

    模型漏掉的条目由规划层补成「保留不动」（遗漏与显式保留一样 +1）；调用方
    自己漏行就是调用方的错，不在这里替它猜。
    """
    now = now or utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            run = _load_run(conn, run_id)
            _check_token(run, token, now, ("running",))
            _check_input_revisions(conn, run)
            rows = {str(row["t3_id"]): row for row in conn.execute(
                "SELECT t3_id,action FROM daily_cognition_review_items WHERE run_id=?", (run_id,),
            ).fetchall()}
            plan: dict[str, dict[str, Any]] = {}
            for item in decisions or []:
                if not isinstance(item, dict):
                    raise InvalidRequest("动作表格式无效")
                t3_id = str(item.get("t3_id") or "")
                action = str(item.get("action") or "")
                if t3_id not in rows:
                    raise InvalidRequest(f"条目 {t3_id} 不在本批范围内")
                if action not in ACTIONS:
                    raise InvalidRequest(f"未知动作：{action}")
                target = item.get("target_t3_id")
                target = str(target) if target else None
                if action in {"merge", "link"}:
                    if not target or target not in rows or target == t3_id:
                        raise InvalidRequest(f"{action} 需要一个本批内的另一条 T3 作为对象")
                elif target is not None:
                    raise InvalidRequest(f"{action} 不接受对象条目")
                if t3_id in plan:
                    raise InvalidRequest(f"条目 {t3_id} 出现多条动作")
                plan[t3_id] = {"action": action, "target": target,
                               "reason": str(item.get("reason") or "")[:500]}
            # 合并组内每个成员都要声明 merge：组由无向边连通分量决定，A→B、B→C
            # 就是三条一组，不再要求两两互指（那样 N 条合并根本写不出来）。
            declared = [{"t3_id": key, "action": entry["action"],
                         "target_t3_id": entry["target"]} for key, entry in plan.items()]
            for group in _merge_groups(declared):
                missing = [member for member in group
                           if plan.get(member, {}).get("action") != "merge"]
                if missing:
                    raise InvalidRequest("合并组内所有条目都要声明 merge：" + ",".join(missing))
            if set(plan) != set(rows):
                raise InvalidRequest("动作表遗漏条目，不能将未判断条目计作保留")
            for t3_id in plan:
                entry = plan[t3_id]
                conn.execute(
                    "UPDATE daily_cognition_review_items SET action=?,target_t3_id=?,reason=? "
                    "WHERE run_id=? AND t3_id=?",
                    (entry["action"], entry["target"], entry["reason"], run_id, t3_id),
                )
            digest = canonical_digest({"run_id": run_id, "plan": plan})
            conn.execute(
                "UPDATE daily_cognition_review_runs SET status='planned',plan_digest=? WHERE id=?",
                (digest, run_id),
            )
            counts: dict[str, int] = {}
            for entry in plan.values():
                counts[entry["action"]] = counts.get(entry["action"], 0) + 1
    finally:
        conn.close()
    return {"status": "planned", "run_id": run_id, "planned": len(plan), "by_action": counts}


def _set_status(conn, persona_id: str, t3_id: str, *, now: str,
                resolved_kind: str | None = None, resolved_into: str | None = None) -> None:
    """置 inactive。在调用方的事务里执行，不自行开连接。"""
    conn.execute(
        "UPDATE daily_self_awareness SET status='inactive',resolved_kind=?,resolved_into=?,"
        "updated_at=? WHERE id=? AND persona_id=?",
        (resolved_kind, resolved_into, now, t3_id, persona_id),
    )


def _source_ids(settings: Settings, t3_id: str) -> list[str]:
    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            "SELECT current_revision_id FROM daily_self_awareness WHERE id=?", (t3_id,)
        ).fetchone()
        if row is None or not row["current_revision_id"]:
            return []
        return [str(item[0]) for item in conn.execute(
            "SELECT memory_id FROM daily_self_awareness_t2_sources "
            "WHERE self_awareness_id=? AND revision_id=? ORDER BY source_no",
            (t3_id, row["current_revision_id"]),
        ).fetchall()]
    finally:
        conn.close()


def _repoint_links(conn, persona_id: str, old_id: str, new_id: str, *, now: str) -> None:
    """把挂在某条目上的 connected 连线整体搬到新条目上（合并时用）。

    只搬 ``kind='connected'``：merged_from 痕迹的方向是固定的（产物→前身），
    不能跟着搬。``UPDATE OR IGNORE`` 先搬；搬不动的（目标已有同样的边）随后
    按旧 id 删掉，最后清自环。少了这一步，合并就像把一本书烧了重写一本新的
    ——原来夹在里面的书签全丢。在调用方的事务里执行，不自行开连接。
    """
    for column in ("entry_id", "related_entry_id"):
        conn.execute(
            f"UPDATE OR IGNORE daily_cognition_links SET {column}=? "
            f"WHERE persona_id=? AND {column}=? AND kind='connected'",
            (new_id, persona_id, old_id),
        )
    conn.execute(
        "DELETE FROM daily_cognition_links WHERE persona_id=? "
        "AND (entry_id=? OR related_entry_id=?) AND kind='connected'",
        (persona_id, old_id, old_id),
    )
    conn.execute(
        "DELETE FROM daily_cognition_links WHERE persona_id=? AND entry_id=related_entry_id",
        (persona_id,),
    )


def _validate_merge_payload(key: str, payload: Any) -> tuple[str, str]:
    """执行前的内容预验证：T3 标题/正文规则与 _save_revision 同口径。"""
    if not isinstance(payload, dict) or not payload.get("title") or not payload.get("body"):
        raise InvalidRequest(f"缺少合并正文：{key}")
    title = " ".join(str(payload["title"]).split()).strip()
    body = str(payload["body"]).strip()
    if not title or len(title) > 200:
        raise InvalidRequest(f"合并产物标题无效：{key}")
    if not body or len(body) > 100_000:
        raise InvalidRequest(f"合并产物正文无效：{key}")
    return title, body


def _validate_promote_payload(t3_id: str, payload: Any) -> tuple[str, str]:
    """T4 规则预验证（第一人称等），在动任何条目之前就拦下。"""
    if not isinstance(payload, dict) or not payload.get("title") or not payload.get("body"):
        raise InvalidRequest(f"缺少升格正文：promote:{t3_id}")
    title = " ".join(str(payload["title"]).split()).strip()
    body = str(payload["body"]).strip()
    if not title or len(title) > 200:
        raise InvalidRequest(f"升格产物标题无效：promote:{t3_id}")
    if not body or len(body) > 100_000:
        raise InvalidRequest(f"升格产物正文无效：promote:{t3_id}")
    if not re.search(r"(?<!自)我|\b(?:I|me|my|mine)\b", body, flags=re.IGNORECASE):
        raise InvalidRequest(f"升格产物正文必须使用第一人称视角：promote:{t3_id}")
    return title, body


def apply_batch(
    settings: Settings, run_id: str, token: str,
    contents: dict[str, dict[str, str]] | None = None, *, now: str | None = None,
) -> dict[str, Any]:
    """执行计划。合并/升格需要正文，键约定：

    * ``merge:<a>|<b>``（a<b 排序）：合并产生的新 T3 正文
    * ``promote:<t3>``：升格产生的 T4 正文

    全部内容预验证后，在同一写事务中核对输入版本、创建产物并发布状态。
    写入期间不调用模型；失败整体回滚，未索引的文件不会成为可见记忆。
    """
    now = now or utcnow_iso()
    contents = contents or {}
    conn = connect(settings.db_path)
    try:
        run = _load_run(conn, run_id)
        _check_token(run, token, now, ("planned",))
        persona_id = str(run["persona_id"])
        items = [dict(row) for row in conn.execute(
            "SELECT t3_id,action,target_t3_id FROM daily_cognition_review_items "
            "WHERE run_id=? ORDER BY id", (run_id,),
        ).fetchall()]
    finally:
        conn.close()

    # 1) 预验证：所有会因内容被拒的动作先过一遍，避免"沉淀已生效、升格才失败"。
    merge_groups = _merge_groups(items)
    validated: dict[str, tuple[str, str]] = {}
    for group in merge_groups:
        key = _merge_key(group)
        validated[key] = _validate_merge_payload(key, contents.get(key))
    for item in items:
        if str(item["action"]) == "promote":
            key = f"promote:{item['t3_id']}"
            validated[key] = _validate_promote_payload(str(item["t3_id"]), contents.get(key))

    # 产品正文先写文件，数据库索引、来源状态与批次一起提交。
    # 写失败则整批回滚；进程硬中断可能留下无索引文件，但不会暴露半成品。
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            run = _load_run(conn, run_id)
            _check_token(run, token, now, ("planned",))
            _check_input_revisions(conn, run)
            created_products: dict[str, dict[str, Any]] = {}
            for group in merge_groups:
                key = _merge_key(group)
                title, body = validated[key]
                sources = list(dict.fromkeys(
                    source for member in group for source in _source_ids(settings, member)))
                created_products[key] = daily_self_awareness._save_revision(
                    settings, persona_id, title, body,
                    "cogrev-" + canonical_digest({"run": run_id, "merge": group}),
                    entity_id=None, expected_revision_id=None, source_memory_ids=sources,
                    _conn=conn,
                )
            promote_products: dict[str, dict[str, Any]] = {}
            for item in items:
                if item["action"] == "promote":
                    t3_id = str(item["t3_id"])
                    title, body = validated[f"promote:{t3_id}"]
                    promote_products[t3_id] = daily_core_memories._save_revision(
                        settings, persona_id, title, body,
                        "cogrev-" + canonical_digest({"run": run_id, "promote": t3_id}),
                        [t3_id], _conn=conn,
                    )
            applied: list[str] = []
            merge_map: dict[str, str] = {}
            skipped_links: list[dict[str, str]] = []

            # 合并先做：link 可能指向被合并的条目，产物出来后才能改指。
            for group in merge_groups:
                created = created_products[_merge_key(group)]
                created_id = str(created["id"])
                for member in group:
                    _set_status(conn, persona_id, member, now=now,
                                resolved_kind="merged", resolved_into=created_id)
                    _repoint_links(conn, persona_id, member, created_id, now=now)
                    merge_map[member] = created_id
                    conn.execute("UPDATE daily_cognition_review_items SET result_id=? WHERE run_id=? AND t3_id=?",
                                 (created_id, run_id, member))
                    # 前身痕迹：merged_from 方向固定为 产物→前身（schema 约定）。
                    conn.execute(
                        "INSERT OR IGNORE INTO daily_cognition_links "
                        "(persona_id,entry_id,related_entry_id,kind,created_at) "
                        "VALUES (?,?,?,'merged_from',?)",
                        (persona_id, created_id, member, now),
                    )
                    member_revision = conn.execute(
                        "SELECT current_revision_id FROM daily_self_awareness WHERE id=?",
                        (member,),
                    ).fetchone()
                    if member_revision is not None and member_revision["current_revision_id"]:
                        # 前身的对话原文出处整体过继给产物：读产物时证据链不断。
                        conn.execute(
                            "INSERT OR IGNORE INTO daily_self_awareness_chat_sources "
                            "(revision_id,self_awareness_id,persona_id,source_user_message_id,created_at) "
                            "SELECT ?,?,?,source_user_message_id,? "
                            "FROM daily_self_awareness_chat_sources "
                            "WHERE self_awareness_id=? AND revision_id=?",
                            (str(created["revision_id"]), created_id, persona_id, now,
                             member, str(member_revision["current_revision_id"])),
                        )
                applied.extend(group)

            # 其余动作。link 的对象若已被合并，改指产物；若已被沉淀，跳过——
            # 插一条指向 inactive 条目的边，等于记了一条读不出来的关系。
            sinking = {str(item["t3_id"]) for item in items if str(item["action"]) == "sink"}
            for item in items:
                t3_id, action = str(item["t3_id"]), str(item["action"])
                target = item["target_t3_id"]
                if action in {"keep", "merge"}:
                    continue
                if action == "sink":
                    _set_status(conn, persona_id, t3_id, now=now)
                elif action == "link":
                    target_id = merge_map.get(str(target), str(target)) if target else ""
                    if not target_id or target_id == t3_id or target_id in sinking:
                        skipped_links.append({"t3_id": t3_id, "target": str(target or ""),
                                              "reason": "对象已沉淀或指向自身"})
                        continue
                    a, b = sorted((t3_id, target_id))
                    conn.execute(
                        "INSERT OR IGNORE INTO daily_cognition_links "
                        "(persona_id,entry_id,related_entry_id,kind,created_at) "
                        "VALUES (?,?,?,'connected',?)", (persona_id, a, b, now),
                    )
                elif action == "promote":
                    _set_status(conn, persona_id, t3_id, now=now,
                                resolved_kind="promoted",
                                resolved_into=str(promote_products[t3_id]["id"]))
                    conn.execute("UPDATE daily_cognition_review_items SET result_id=? WHERE run_id=? AND t3_id=?",
                                 (str(promote_products[t3_id]["id"]), run_id, t3_id))
                applied.append(t3_id)

            conn.execute(
                "UPDATE daily_cognition_review_items SET applied_at=? "
                "WHERE run_id=? AND action<>'keep'",
                (now, run_id),
            )
            conn.execute(
                "UPDATE daily_cognition_review_runs SET status='applied' WHERE id=?", (run_id,),
            )
    finally:
        conn.close()
    return {"status": "applied", "run_id": run_id, "applied": len(applied),
            "skipped_links": skipped_links}


def close_batch(
    settings: Settings, run_id: str, token: str, *, now: str | None = None,
    summary: dict[str, Any] | None = None, _conn=None,
) -> dict[str, Any]:
    """推进 miss 计数并收尾：整理到 → 清零；保留不动 → +1；到 2 自动 inactive。"""
    now = now or utcnow_iso()
    conn = _conn if _conn is not None else connect(settings.db_path)
    try:
        with (nullcontext(conn) if _conn is not None else tx(conn)):
            run = _load_run(conn, run_id)
            if str(run["token"]) != str(token) or run["status"] not in {"applied", "done"}:
                raise Conflict("整理批次不可收尾或处理权不符")
            if run["status"] == "done":
                saved = json.loads(run["summary"] or "{}")
                return {"status": "done", "run_id": run_id,
                        **{key: saved.get(key, 0) for key in ("reset", "bumped", "demoted", "active_left")}}
            persona_id = str(run["persona_id"])
            month = str(run["month"])
            items = {str(row["t3_id"]): str(row["action"]) for row in conn.execute(
                "SELECT t3_id,action FROM daily_cognition_review_items WHERE run_id=?", (run_id,),
            ).fetchall()}
            # 本批合并/升格产出的新条目：产物继承了动作的"整理到"属性。
            # 不补这一步，合并会把 A 的边搬到产物 D 上，重算分组后 C 的组里
            # 只剩"谁都没被整理到"的假象，原组成员被冤枉记保留。
            member_marks = ",".join("?" * len(items))
            products = {str(row["resolved_into"]) for row in conn.execute(
                f"SELECT resolved_into FROM daily_self_awareness WHERE persona_id=? "
                f"AND resolved_into IS NOT NULL AND id IN ({member_marks})",
                (persona_id, *items),
            ).fetchall()}
            groups, _unreadable = _group_entries(settings, conn, persona_id,
                                                include_ids=set(items))
            reset: list[str] = []
            bumped: list[str] = []
            changed_after_apply: list[str] = []
            snapshots = json.loads(run["summary"] or "{}").get("input_revisions", {})
            demoted: list[str] = []
            for group in groups:
                member_ids = [str(item["t3_id"]) for item in group]
                reviewed = [t3_id for t3_id in member_ids if t3_id in items]
                if not reviewed:
                    continue
                if any(items[t3_id] != "keep" for t3_id in reviewed) or any(
                    t3_id in products for t3_id in member_ids
                ):
                    reset.extend(member_ids)
                    conn.execute(
                        f"UPDATE daily_self_awareness SET review_miss_count=0,updated_at=? "
                        f"WHERE persona_id=? AND status='active' AND id IN "
                        f"({','.join('?' * len(member_ids))})",
                        (now, persona_id, *member_ids),
                    )
                    continue
                for t3_id in reviewed:
                    row = conn.execute(
                        "SELECT review_miss_count,current_revision_id FROM daily_self_awareness "
                        "WHERE id=? AND persona_id=? AND status='active'", (t3_id, persona_id),
                    ).fetchone()
                    if row is None:
                        continue
                    # applied 与收尾之间也可能有用户修订；旧计划不能使新版本沉淀。
                    # 旧 applied 批次无快照时同样保守跳过 keep 计数。
                    if snapshots.get(t3_id) != row["current_revision_id"] or conn.execute(
                        "SELECT 1 FROM daily_self_awareness_revisions "
                        "WHERE self_awareness_id=? AND state='pending'", (t3_id,),
                    ).fetchone():
                        changed_after_apply.append(t3_id)
                        continue
                    # 同一条目每轮只推进一次：分批续跑、失败重试、历史脏数据都不能
                    # 让它在一轮里被记两次——两次就是沉淀，那是冤枉。
                    if conn.execute(
                        "SELECT 1 FROM daily_cognition_review_items item "
                        "JOIN daily_cognition_review_runs run ON run.id=item.run_id "
                        "WHERE item.persona_id=? AND item.t3_id=? AND run.month=? "
                        "AND run.status='done' LIMIT 1",
                        (persona_id, t3_id, month),
                    ).fetchone() is not None:
                        continue
                    miss = int(row["review_miss_count"]) + 1
                    conn.execute(
                        "UPDATE daily_self_awareness SET review_miss_count=?,updated_at=? "
                        "WHERE id=? AND persona_id=?", (miss, now, t3_id, persona_id),
                    )
                    if miss >= 2:
                        conn.execute(
                            "UPDATE daily_self_awareness SET status='inactive',updated_at=? "
                            "WHERE id=? AND persona_id=?", (now, t3_id, persona_id),
                        )
                        demoted.append(t3_id)
                    else:
                        bumped.append(t3_id)
            active_left = int(conn.execute(
                "SELECT COUNT(*) FROM daily_self_awareness WHERE persona_id=? AND status='active' "
                "AND current_revision_id IS NOT NULL", (persona_id,),
            ).fetchone()[0])
            merged_summary = {**json.loads(run["summary"] or "{}"), **(summary or {}),
                              "reset": len(reset), "bumped": len(bumped),
                              "demoted": len(demoted), "active_left": active_left,
                              "changed_after_apply": changed_after_apply}
            conn.execute(
                "UPDATE daily_cognition_review_runs SET status='done',finished_at=?,summary=? WHERE id=?",
                (now, json.dumps(merged_summary, ensure_ascii=False), run_id),
            )
            if active_left == 0:
                _advance_state(conn, persona_id, month, settings.owner_timezone, now)
    finally:
        if _conn is None:
            conn.close()
    return {"status": "done", "run_id": run_id, "reset": len(reset), "bumped": len(bumped),
            "demoted": len(demoted), "active_left": active_left}


def abort_batch(
    settings: Settings, run_id: str, token: str, reason: str, *, now: str | None = None,
) -> dict[str, Any]:
    now = now or utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            run = _load_run(conn, run_id)
            _check_token(run, token, now, ("running", "planned"))
            conn.execute(
                "UPDATE daily_cognition_review_runs SET status='aborted',finished_at=?,summary=? "
                "WHERE id=?",
                (now, json.dumps({"reason": reason[:500]}, ensure_ascii=False), run_id),
            )
    finally:
        conn.close()
    return {"status": "aborted", "run_id": run_id, "reason": reason}


# ── 查看 ──────────────────────────────────────────────────────────


def latest_review(settings: Settings, persona_id: str) -> dict[str, Any]:
    """给界面/日志看：最近一批的动作与结果。"""
    conn = connect(settings.db_path)
    try:
        run = conn.execute(
            "SELECT * FROM daily_cognition_review_runs WHERE persona_id=? "
            "ORDER BY month DESC, batch_no DESC LIMIT 1", (persona_id,),
        ).fetchone()
        if run is None:
            return {"run": None, "items": []}
        items = [dict(row) for row in conn.execute(
            "SELECT item.t3_id,sa.title,item.action,item.target_t3_id,item.result_id,item.reason,"
            "item.applied_at FROM daily_cognition_review_items item "
            "JOIN daily_self_awareness sa ON sa.id=item.t3_id "
            "WHERE item.run_id=? ORDER BY item.id", (run["id"],),
        ).fetchall()]
        return {"run": dict(run), "items": items}
    finally:
        conn.close()
