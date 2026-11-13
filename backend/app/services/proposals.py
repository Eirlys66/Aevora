"""提案与「确认 → 授权 → 作业」的原子链路。

这是整个首版最关键的一段代码。三个不变量必须同时成立：

1. **讨论阶段排不进执行**：创建作业的唯一入口是 ``confirm_proposal``，
   而它要求任务已有当前提案、提案未失效、且不含高风险能力。
2. **确认是原子的**：授权记录、提案状态、任务阶段、作业入队
   写在同一个事务里，任何一步失败全部回滚。
3. **换版即失效**：提交新提案时，旧提案置 superseded，旧授权全部置
   invalidated，避免"拿旧授权跑新范围"。
"""

from __future__ import annotations

import json
from typing import Any

from ..capabilities import (
    UnknownCapability,
    high_risk_subset,
    low_risk_subset,
    validate_capabilities,
)
from ..clock import utcnow_iso
from ..config import Settings
from ..db import tx
from ..errors import Conflict, Forbidden, InvalidRequest
from ..events import EventType, append_event
from ..ids import canonical_digest, new_id
from .authorizations import invalidate_all
from .authorizations import serialize as serialize_auth
from .common import db, load_project, load_proposal, load_task, row_to_dict
from .jobs import create_job
from .tasks import TERMINAL_PHASES, set_phase


def _serialize(conn, row) -> dict[str, Any]:
    data = row_to_dict(row) or {}
    data["capabilities"] = json.loads(data.get("capabilities") or "[]")
    data["command_argv"] = json.loads(data.get("command_argv") or "[]")
    job = conn.execute(
        "SELECT * FROM jobs WHERE proposal_id = ? ORDER BY created_at DESC LIMIT 1", (row["id"],)
    ).fetchone()
    data["job"] = row_to_dict(job)
    return data


def create_proposal(
    settings: Settings,
    task_id: str,
    *,
    goal: str,
    scope: str = "",
    command_argv: list[str] | None = None,
    capabilities: list[str] | None = None,
    done_criteria: str = "",
    risk_notes: str = "",
) -> dict[str, Any]:
    try:
        caps = validate_capabilities(list(capabilities or []))
    except UnknownCapability as exc:
        raise InvalidRequest(str(exc)) from exc

    argv = list(command_argv or [])
    if (len(argv) > 64 or any(not isinstance(part, str) or not part or "\x00" in part or len(part) > 4096
                              for part in argv)
            or sum(len(part.encode("utf-8")) for part in argv if isinstance(part, str)) > 16384):
        raise InvalidRequest("command_argv 必须是最多 64 项、非空且总长度不超过 16 KiB 的字符串数组")
    if argv and "run_project_command" not in caps:
        raise InvalidRequest("提案包含 command_argv 时必须明确声明 run_project_command 能力")

    with db(settings) as conn, tx(conn):
        task = load_task(conn, task_id)
        if task["phase"] in TERMINAL_PHASES:
            raise Conflict(f"任务已结束（{task['phase']}），不能再提交提案")

        # 有正在执行/排队的作业时不允许换版，否则语义混乱（旧作业按旧授权跑，新提案已生效）
        busy = conn.execute(
            "SELECT id, status FROM jobs WHERE task_id = ? AND status IN ('queued', 'leased', 'running') LIMIT 1",
            (task_id,),
        ).fetchone()
        if busy is not None:
            raise Conflict(f"该任务有进行中的作业（{busy['status']}），请先取消或等待结束再提交新提案")

        project = load_project(conn, task["project_id"])
        project_root = project["work_root"]

        prev = conn.execute(
            "SELECT COALESCE(MAX(version), 0) AS v FROM proposals WHERE task_id = ?", (task_id,)
        ).fetchone()
        version = int(prev["v"]) + 1

        digest = canonical_digest(
            {
                "task_id": task_id,
                "version": version,
                "goal": goal,
                "scope": scope,
                "command_argv": argv,
                "capabilities": sorted(caps),
                "done_criteria": done_criteria,
                "risk_notes": risk_notes,
                "project_root": project_root,
            }
        )

        proposal_id = new_id("prop")
        now = utcnow_iso()

        # 旧提案降级
        conn.execute(
            "UPDATE proposals SET status = 'superseded' WHERE task_id = ? AND status IN ('pending', 'confirmed')",
            (task_id,),
        )
        # 旧授权全部失效——包括 default_consent，因为范围可能已变
        invalidated = invalidate_all(conn, task_id, f"proposal_superseded_by_v{version}")

        conn.execute(
            "INSERT INTO proposals (id, task_id, version, goal, scope, command_argv, capabilities, done_criteria, "
            "risk_notes, project_root, digest, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)",
            (
                proposal_id,
                task_id,
                version,
                goal,
                scope,
                json.dumps(argv, ensure_ascii=False),
                json.dumps(caps, ensure_ascii=False),
                done_criteria,
                risk_notes,
                project_root,
                digest,
                now,
            ),
        )
        conn.execute(
            "UPDATE tasks SET current_proposal_id = ?, updated_at = ? WHERE id = ?",
            (proposal_id, now, task_id),
        )
        set_phase(conn, task_id, "proposal", actor="agent")

        append_event(
            conn,
            type_=EventType.PROPOSAL_CREATED,
            project_id=task["project_id"],
            task_id=task_id,
            payload={
                "proposal_id": proposal_id,
                "version": version,
                "digest": digest,
                "command_argv": argv,
                "capabilities": caps,
                "invalidated_authorizations": invalidated,
            },
            actor="agent",
        )

        return _serialize(conn, load_proposal(conn, proposal_id))


def confirm_proposal(settings: Settings, proposal_id: str, *, actor: str = "owner") -> dict[str, Any]:
    """用户点「按此方案执行」：原子地记录授权 + 创建作业。"""
    with db(settings) as conn, tx(conn):
        proposal = load_proposal(conn, proposal_id)
        task = load_task(conn, proposal["task_id"])
        project = load_project(conn, task["project_id"])

        if task["current_proposal_id"] != proposal_id:
            raise Conflict("该提案已不是当前版本，确认被拒绝")

        caps = json.loads(proposal["capabilities"] or "[]")
        try:
            validate_capabilities(caps)
        except UnknownCapability as exc:
            raise InvalidRequest(str(exc)) from exc

        high = high_risk_subset(caps)
        if high:
            raise Forbidden(f"首版不开放高风险能力，确认被拒绝：{', '.join(high)}")

        command_argv = json.loads(proposal["command_argv"] or "[]")
        if command_argv and not settings.sandbox_executor_enabled:
            raise Conflict("SandboxExecutor 尚未启用；含 command_argv 的提案暂不能确认执行")
        if settings.sandbox_executor_enabled and "run_project_command" in caps and not command_argv:
            raise Conflict("SandboxExecutor 已启用；提案声明了 run_project_command，但没有已确认的 command_argv")

        # 幂等：已确认过且作业存在 → 返回既有结果，不重复入队
        if proposal["status"] == "confirmed":
            existing_auth = conn.execute(
                "SELECT * FROM authorizations WHERE proposal_id = ? AND kind = 'proposal_confirm' "
                "ORDER BY confirmed_at DESC LIMIT 1",
                (proposal_id,),
            ).fetchone()
            existing_job = conn.execute(
                "SELECT * FROM jobs WHERE proposal_id = ? ORDER BY created_at DESC LIMIT 1", (proposal_id,)
            ).fetchone()
            if existing_auth is not None and existing_job is not None:
                return {
                    "proposal": _serialize(conn, proposal),
                    "authorization": serialize_auth(existing_auth),
                    "job": row_to_dict(existing_job),
                    "idempotent_replay": True,
                }
            raise Conflict("提案状态异常：已标记确认但缺少授权或作业记录")

        if proposal["status"] != "pending":
            raise Conflict(f"提案当前状态不可确认：{proposal['status']}")

        now = utcnow_iso()
        auth_id = new_id("auth")

        conn.execute(
            "INSERT INTO authorizations (id, task_id, proposal_id, proposal_version, proposal_digest, kind, "
            "project_root, capabilities, source, confirmed_by, confirmed_at) "
            "VALUES (?, ?, ?, ?, ?, 'proposal_confirm', ?, ?, ?, ?, ?)",
            (
                auth_id,
                task["id"],
                proposal_id,
                int(proposal["version"]),
                proposal["digest"],
                proposal["project_root"],
                json.dumps(caps, ensure_ascii=False),
                "ui_button",
                actor,
                now,
            ),
        )
        conn.execute(
            "UPDATE proposals SET status = 'confirmed' WHERE id = ?", (proposal_id,)
        )

        job = create_job(
            conn,
            task_id=task["id"],
            project_id=task["project_id"],
            authorization_id=auth_id,
            proposal_id=proposal_id,
            executor=(
                "sandbox"
                if settings.sandbox_executor_enabled and "run_project_command" in caps and command_argv
                else "null"
            ),
            idempotency_key=f"{proposal_id}:{proposal['digest']}",
            max_attempts=settings.max_attempts,
        )

        set_phase(conn, task["id"], "authorized", actor="owner")

        append_event(
            conn,
            type_=EventType.PROPOSAL_CONFIRMED,
            project_id=task["project_id"],
            task_id=task["id"],
            payload={
                "proposal_id": proposal_id,
                "version": int(proposal["version"]),
                "authorization_id": auth_id,
                "job_id": job["id"],
                "project_root": project["work_root"],
                "command_argv": command_argv,
                "capabilities": caps,
            },
            actor="owner",
        )
        append_event(
            conn,
            type_=EventType.AUTHORIZATION_GRANTED,
            project_id=task["project_id"],
            task_id=task["id"],
            payload={
                "authorization_id": auth_id,
                "kind": "proposal_confirm",
                "proposal_version": int(proposal["version"]),
                "capabilities": caps,
            },
            actor="owner",
        )

        return {
            "proposal": _serialize(conn, load_proposal(conn, proposal_id)),
            "authorization": serialize_auth(
                conn.execute("SELECT * FROM authorizations WHERE id = ?", (auth_id,)).fetchone()
            ),
            "job": row_to_dict(job),
            "idempotent_replay": False,
        }


def grant_default_consent(settings: Settings, proposal_id: str, *, actor: str = "owner") -> dict[str, Any]:
    """勾选「同范围后续操作默认同意」。

    服务端只按自己的能力注册表计算实际授予范围：
    - 只覆盖 **low 风险** 能力；
    - 绑定当前提案版本 + 项目目录；
    - 高风险能力明确排除，并回传给前端提示；
    - 前端勾选本身不授予任何权限，这条记录才是权限来源。
    """
    with db(settings) as conn, tx(conn):
        proposal = load_proposal(conn, proposal_id)
        task = load_task(conn, proposal["task_id"])

        if task["current_proposal_id"] != proposal_id:
            raise Conflict("该提案已不是当前版本，不能勾选默认同意")
        if proposal["status"] == "superseded":
            raise Conflict("提案已失效")
        if task["phase"] in TERMINAL_PHASES:
            raise Conflict(f"任务已结束（{task['phase']}）")

        caps = json.loads(proposal["capabilities"] or "[]")
        low = low_risk_subset(caps)
        high = high_risk_subset(caps)
        if not low:
            raise InvalidRequest("该提案没有可纳入默认同意的低风险能力")

        now = utcnow_iso()
        # 同一任务只保留一条生效的默认同意
        conn.execute(
            "UPDATE authorizations SET invalidated_at = ?, invalidated_reason = 'superseded_by_new_consent' "
            "WHERE task_id = ? AND kind = 'default_consent' AND invalidated_at IS NULL",
            (now, task["id"]),
        )

        auth_id = new_id("auth")
        conn.execute(
            "INSERT INTO authorizations (id, task_id, proposal_id, proposal_version, proposal_digest, kind, "
            "project_root, capabilities, source, confirmed_by, confirmed_at) "
            "VALUES (?, ?, ?, ?, ?, 'default_consent', ?, ?, 'ui_checkbox', ?, ?)",
            (
                auth_id,
                task["id"],
                proposal_id,
                int(proposal["version"]),
                proposal["digest"],
                proposal["project_root"],
                json.dumps(low, ensure_ascii=False),
                actor,
                now,
            ),
        )

        append_event(
            conn,
            type_=EventType.AUTHORIZATION_GRANTED,
            project_id=task["project_id"],
            task_id=task["id"],
            payload={
                "authorization_id": auth_id,
                "kind": "default_consent",
                "proposal_id": proposal_id,
                "proposal_version": int(proposal["version"]),
                "project_root": proposal["project_root"],
                "covered_capabilities": low,
                "excluded_high_risk": high,
            },
            actor="owner",
        )

        row = conn.execute("SELECT * FROM authorizations WHERE id = ?", (auth_id,)).fetchone()
        return {
            "authorization": serialize_auth(row),
            "covered_capabilities": low,
            "excluded_high_risk": high,
            "note": "默认同意只覆盖当前提案版本、项目目录与上述低风险能力；换版或范围变化即失效。",
        }


def list_proposals(settings: Settings, task_id: str) -> list[dict[str, Any]]:
    with db(settings) as conn:
        load_task(conn, task_id)
        rows = conn.execute(
            "SELECT * FROM proposals WHERE task_id = ? ORDER BY version DESC", (task_id,)
        ).fetchall()
        return [_serialize(conn, r) for r in rows]
