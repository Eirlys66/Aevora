"""核实记录：``needs_verification`` 的唯一出口。

为什么单独一个模块，而不是往 ``services.jobs`` 里加一个函数：

- ``finish_job`` 的 P0-5 守卫正是"拒绝任何改写"，核实走它必然被自己拒掉。
  硬要复用就得在守卫里开一个后门，那个后门迟早会被别处误用；
- 核实的约束（note 长度、证据必填、入口状态、改判次数）是一整套，
  和"收尾"是两件事，混在一个函数里会让守卫条件变得没人能读明白。

三条约束在服务层、模型层、数据库 CHECK 里各写一遍，这是有意的重复：
入口在路由、调用方也可能来自脚本，任何一层单独把关都不牢。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Iterable

from ..clock import utcnow_iso
from ..config import Settings
from ..db import tx
from ..errors import Conflict, InvalidRequest
from ..events import EventType, append_event
from ..ids import new_id
from .common import db, load_job, row_to_dict

#: verdict → 落到 jobs.status 上的终态。三档之外没有别的语义，不要扩展成自由文本。
VERDICT_STATUS = {"ok": "succeeded", "not_ok": "failed", "void": "cancelled"}

#: 首版恒记这个，**不记 owner**。理由见 docs/06 §8.1：
#: 没有身份校验时写 owner，就是把想要的结论提前写进事实字段。
VERIFIER_LOCAL_UNVERIFIED = "local-unverified"

MIN_NOTE_CHARS = 4
MAX_NOTE_CHARS = 4000
MAX_EVIDENCE_ITEMS = 50
MAX_EVIDENCE_JSON = 8000


def _normalize_note(note: str | None) -> str:
    text = (note or "").strip()
    if len(text) < MIN_NOTE_CHARS:
        raise InvalidRequest(
            f"核实备注去掉首尾空白后至少 {MIN_NOTE_CHARS} 个字符；"
            "空备注的核实记录等于没有记录"
        )
    if len(text) > MAX_NOTE_CHARS:
        raise InvalidRequest(f"核实备注不得超过 {MAX_NOTE_CHARS} 个字符")
    return text


def _normalize_evidence(evidence: Iterable[dict[str, str]] | None) -> list[dict[str, str]]:
    """证据必须是**至少一项**的具体指向：产物 id、rel_path、或命令输出摘要。

    不收自由文本：一条"我看了，没问题"不是证据，而它会让人误以为已经核对过。
    """
    items: list[dict[str, str]] = []
    for raw in evidence or []:
        if not isinstance(raw, dict):
            raise InvalidRequest("evidence 的每一项都必须是对象，如 {\"kind\": \"artifact\", \"ref\": \"art_xxx\"}")
        item = {str(k): str(v) for k, v in raw.items() if str(v).strip()}
        if not item:
            continue
        items.append(item)

    if not items:
        raise InvalidRequest(
            "核实必须至少附一项证据（产物 id / rel_path / 命令输出摘要）；"
            "没有证据的核实无法事后复盘"
        )
    if len(items) > MAX_EVIDENCE_ITEMS:
        raise InvalidRequest(f"证据最多 {MAX_EVIDENCE_ITEMS} 项")
    if len(json.dumps(items, ensure_ascii=False)) > MAX_EVIDENCE_JSON:
        raise InvalidRequest(f"证据序列化后不得超过 {MAX_EVIDENCE_JSON} 字节")
    return items


def _rows(conn: sqlite3.Connection, job_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM job_verifications WHERE job_id = ? ORDER BY created_at ASC, rowid ASC",
        (job_id,),
    ).fetchall()


def _to_dict(row: sqlite3.Row) -> dict[str, Any]:
    data = row_to_dict(row) or {}
    data["evidence"] = json.loads(data.get("evidence") or "[]")
    return data


def record_verification(
    settings: Settings,
    job_id: str,
    *,
    verdict: str,
    note: str,
    evidence: list[dict[str, str]] | None,
    task_id: str | None = None,
) -> dict[str, Any]:
    """记一条核实并按结论结案。记录、状态、事件在**同一事务**里提交。

    入口状态只有两种（docs/06 §8.3）：

    - ``needs_verification``——正常入口；
    - **已有核实记录**——也就是当前终态是上一轮核实产生的，这次是改判。

    其余终态一律 409。最典型的是 ``run.py`` 返回 125 的那次零执行 ``failed``：
    它压根没跑过，把它核实成 ``succeeded`` 会造出一条"成功"的假记录，
    而它背后什么都没发生。
    """
    if verdict not in VERDICT_STATUS:
        raise InvalidRequest(f"verdict 只能是 {', '.join(VERDICT_STATUS)}，收到 {verdict!r}")

    clean_note = _normalize_note(note)
    clean_evidence = _normalize_evidence(evidence)
    to_status = VERDICT_STATUS[verdict]

    with db(settings) as conn, tx(conn):
        job = load_job(conn, job_id)
        if task_id is not None and job["task_id"] != task_id:
            raise Conflict("作业不属于该任务")

        previous = _rows(conn, job_id)
        count_before = len(previous)
        from_status = job["status"]

        if from_status != "needs_verification" and count_before == 0:
            raise Conflict(
                f"作业当前状态是 {from_status}，且没有任何核实记录："
                "只有 needs_verification 或被核实过的终态才能核实。"
                "没跑过的作业不能核实成任何结论"
            )

        now = utcnow_iso()
        verification_id = new_id("ver")
        conn.execute(
            "INSERT INTO job_verifications "
            "(id, job_id, from_status, to_status, verdict, verifier, note, evidence, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                verification_id,
                job_id,
                from_status,
                to_status,
                verdict,
                VERIFIER_LOCAL_UNVERIFIED,
                clean_note,
                json.dumps(clean_evidence, ensure_ascii=False, sort_keys=True),
                now,
            ),
        )
        # 只改状态与租约。**不动 result_summary**：那是执行器/回收流程对"发生了什么"的
        # 原始陈述，核实者的结论不该覆盖它——否则事后分不清哪句是跑出来的、哪句是人写的。
        conn.execute(
            "UPDATE jobs SET status = ?, lease_owner = NULL, lease_until = NULL, updated_at = ? "
            "WHERE id = ?",
            (to_status, now, job_id),
        )
        append_event(
            conn,
            type_=(
                EventType.JOB_VERIFICATION_RECORDED
                if count_before == 0
                else EventType.JOB_VERIFICATION_REVISED
            ),
            task_id=job["task_id"],
            payload={
                "job_id": job_id,
                "verification_id": verification_id,
                "verdict": verdict,
                "from_status": from_status,
                "to_status": to_status,
                "verifier": VERIFIER_LOCAL_UNVERIFIED,
                # 事件是给人扫的，不是归档正文：备注截到 500 字，全文在 job_verifications 里。
                "note": clean_note[:500],
                "note_truncated": len(clean_note) > 500,
                "evidence_count": len(clean_evidence),
                "verifications": count_before + 1,
                "revisions": count_before,
            },
            actor="owner",
        )

        fresh = load_job(conn, job_id)
        row = conn.execute(
            "SELECT * FROM job_verifications WHERE id = ?", (verification_id,)
        ).fetchone()
        return {
            "job": row_to_dict(fresh) or {},
            "verification": _to_dict(row),
            "verifications": count_before + 1,
            "revisions": count_before,
        }


def list_verifications(
    settings: Settings, job_id: str, *, task_id: str | None = None
) -> dict[str, Any]:
    """按时间正序列出全部核实记录。记录不可改、不可删，只追加。"""
    with db(settings) as conn:
        job = load_job(conn, job_id)
        if task_id is not None and job["task_id"] != task_id:
            raise Conflict("作业不属于该任务")
        rows = _rows(conn, job_id)
        return {
            "job_id": job_id,
            "status": job["status"],
            "verifications": [_to_dict(r) for r in rows],
            "count": len(rows),
            # 改判次数 = 记录数 − 1。首条核实是"结案"，不是"改判"。
            "revisions": max(0, len(rows) - 1),
        }
