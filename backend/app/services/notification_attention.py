"""Unified read-only attention/exception feed with controlled Chinese descriptions.

Never exposes raw model responses, credentials, or full logs. Distinguishes
read state (seen by user) from resolution state (actually fixed/recovered).
"""
from __future__ import annotations

from contextlib import closing
import json
from itertools import islice
from typing import Any
from urllib.parse import quote, urlencode

from ..clock import utcnow_iso
from ..db import connect, tx
from ..errors import InvalidRequest
from .notifications import _readonly
from .daily_background_settings import scheduler_status as background_settings
from . import worker_heartbeat
from .daily_approval_resume import judged_approvals, is_shell


_ERROR_COPY: dict[str, tuple[str, str]] = {
    "model_provider_failed": ("模型服务请求失败或暂时不可用", "模型未返回可用结果，原输入与此前已完成的步骤已保留。"),
    "model_timeout": ("模型请求超时", "本次生成在超时前未完成，已完成的前置工具结果已保留。"),
    "protocol_error": ("模型返回格式异常", "响应未能按预期协议解析，未写入残缺回复。"),
    "interrupted": ("回合中途被打断", "生成或执行过程被中断，无法确认全部后续步骤是否完成。"),
    "cancelled": ("任务已手动取消", "执行已停止，不会继续自动恢复。"),
    "stream_interrupted": ("流式传输意外中断", "连接提前断开，已保存的过程可继续查看。"),
    "retries_exhausted": ("自动重试已耗尽", "多次重试仍未成功，后台已停止自动重试。"),
    "invalid_material_contract": ("生成结果未通过材料校验", "已保留原有记忆，未发布未通过检查的内容。"),
    "stale_reference": ("依赖的记忆版本已变化", "旧计划已失效，未改写当前记忆。"),
}


def _safe_json(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (TypeError, ValueError):
        return {}


def _sanitize_code(code: str | None) -> str:
    if not code:
        return "unknown"
    text = str(code).strip()
    # Keep only short controlled token; never leak raw tracebacks or secrets.
    if len(text) > 64 or "\n" in text or "Bearer " in text or "sk-" in text:
        return "internal_error"
    return text


def _error_summary(code: str | None) -> tuple[str, str]:
    clean = _sanitize_code(code)
    if clean in _ERROR_COPY:
        return _ERROR_COPY[clean]
    return ("执行过程中遇到异常", "该步骤未能正常完成，此前已落库的记录保持不变。")


def _item(
    *,
    key: str,
    source_type: str,
    status: str,
    severity: str,
    persona_id: str | None,
    persona_name: str,
    conversation_id: str | None,
    conversation_name: str | None,
    title: str,
    where: str,
    what_failed: str,
    preserved: str,
    next_step: str,
    user_action_needed: bool,
    user_action_label: str,
    updated_at: str,
    read_at: str | None,
    target: str | None,
    target_label: str,
    diagnostics: dict[str, Any],
    turn_id: str | None = None,
) -> dict[str, Any]:
    return {
        "id": key,
        "source_type": source_type,
        "status": status,  # waiting_confirmation | failed | interrupted | retrying | degraded
        "severity": severity,  # high | medium
        "persona_id": persona_id,
        "persona_name": persona_name,
        "conversation_id": conversation_id,
        "conversation_name": conversation_name,
        "title": title,
        "where": where,
        "what_failed": what_failed,
        "preserved": preserved,
        "next_step": next_step,
        "user_action_needed": user_action_needed,
        "user_action_label": user_action_label,
        "updated_at": updated_at,
        "read_at": read_at,
        "resolved": False,
        "target": target,
        "target_label": target_label,
        "turn_id": turn_id,
        "diagnostics": diagnostics,
    }


def _read_map(conn, keys: list[str]) -> dict[str, str]:
    if not keys:
        return {}
    placeholders = ",".join("?" for _ in keys)
    rows = conn.execute(
        f"SELECT activity_key, read_at FROM starcore_activity_reads WHERE activity_key IN ({placeholders})",
        keys,
    ).fetchall()
    return {r["activity_key"]: r["read_at"] for r in rows}


def collect_attention(settings, *, limit: int = 50) -> dict[str, Any]:
    """Aggregate all currently unresolved actionable items across subsystems."""
    items: list[dict[str, Any]] = []
    with closing(_readonly(settings)) as conn:
        bg = background_settings(conn, settings)

        # 1. Pending tool approvals (always highest priority, waiting_confirmation).
        # 资格判断与聊天页 tool-status 共用同一套条件（UI-A02）：已过期或已被
        # 新回合取代的请求不再计入待办，只保留在会话历史里。
        approval_rows = conn.execute(
            "SELECT a.*, p.label AS persona_name, c.title AS conversation_name "
            "FROM daily_tool_approvals a "
            "JOIN daily_personas p ON p.id=a.persona_id "
            "LEFT JOIN daily_conversations c ON c.id=a.conversation_id "
            "WHERE a.status='pending' AND p.status='active' "
            "AND (a.conversation_id IS NULL OR c.archived_at IS NULL) "
            "ORDER BY a.requested_at DESC, a.id DESC"
        )
        eligible = (row for row, judgment in judged_approvals(conn, approval_rows)
                    if judgment["category"] == "approvable")
        for r in islice(eligible, 30):
            disp = _safe_json(r["display_json"])
            tool_label = str(disp.get("tool_name") or disp.get("title") or r["tool_id"] or "外部工具")
            target = (
                "/daily/" + quote(r["persona_id"], safe="") + "?" + urlencode({"conversation": r["conversation_id"]})
                if r["conversation_id"]
                else "/daily/" + quote(r["persona_id"], safe="")
            )
            items.append(
                _item(
                    key=f"attention:approval:{r['id']}",
                    source_type="tool_approval",
                    status="waiting_confirmation",
                    severity="high",
                    persona_id=r["persona_id"],
                    persona_name=r["persona_name"],
                    conversation_id=r["conversation_id"],
                    conversation_name=r["conversation_name"],
                    title=f"等待确认：{tool_label}",
                    where="工具执行前确认",
                    what_failed=f"「{tool_label}」需要你的明确授权才能继续执行。",
                    preserved="当前回合已暂停在确认节点，此前已完成的步骤均已保留。",
                    # UI-A04：只有内置 shell 批准后才会自动续跑；外部工具批准
                    # 仅登记本次授权，不得暗示已执行或将自动继续。
                    next_step=("前往对应会话批准或拒绝后，回合才会继续或结束。"
                               if is_shell(dict(r)) else
                               "前往对应会话批准或拒绝；批准仅登记本次授权，不会自动执行该操作。"),
                    user_action_needed=True,
                    user_action_label="需要你确认",
                    updated_at=r["requested_at"],
                    read_at=None,
                    target=target,
                    target_label="前往确认",
                    turn_id=r["turn_id"],
                    diagnostics={
                        "error_code": "waiting_confirmation",
                        "approval_kind": "shell" if is_shell(dict(r)) else "external",
                        "task_id": r["id"],
                        "turn_id": r["turn_id"],
                        "updated_at": r["requested_at"],
                    },
                )
            )

        # 2. Open starcore_notifications action cards (digest auto-paused / t1_paused, model config, etc.).
        for r in conn.execute(
            "SELECT n.id, n.kind, n.persona_id, n.conversation_id, n.source_kind, n.source_id, "
            "n.title, n.body, n.updated_at, n.read_at, "
            "p.label AS persona_name, c.title AS conversation_name "
            "FROM starcore_notifications n "
            "LEFT JOIN daily_personas p ON p.id=n.persona_id "
            "LEFT JOIN daily_conversations c ON c.id=n.conversation_id "
            "WHERE n.category='action' AND n.closed_at IS NULL "
            "ORDER BY n.updated_at DESC LIMIT 30"
        ).fetchall():
            target = None
            target_label = "查看记录"
            if r["source_kind"] == "models" and r["persona_id"]:
                # /daily/settings/models 不是可解析路由（会被当作 personaId），改走人格路由打开模型面板。
                target, target_label = "/daily/" + quote(r["persona_id"], safe="") + "?panel=models", "前往配置"
            elif r["persona_id"] and r["conversation_id"]:
                params = {"conversation": r["conversation_id"]}
                if r["kind"] == "t1_paused":
                    params["panel"] = "memoryCenter"
                    target_label = "查看整理设置"
                target = "/daily/" + quote(r["persona_id"], safe="") + "?" + urlencode(params)
            elif r["persona_id"]:
                target = "/daily/" + quote(r["persona_id"], safe="")
            items.append(
                _item(
                    key=f"attention:notice:{r['id']}",
                    source_type="notice",
                    status="failed",
                    severity="high",
                    persona_id=r["persona_id"],
                    persona_name=r["persona_name"] or "Aevora",
                    conversation_id=r["conversation_id"],
                    conversation_name=r["conversation_name"],
                    title=r["title"],
                    where="记忆整理" if r["kind"] == "t1_paused" else "后台配置",
                    what_failed=r["body"],
                    preserved="原有对话与已发布记忆均已保留，不会丢失。",
                    next_step="后台已暂停自动重试；请检查配置或手动处理。",
                    user_action_needed=True,
                    user_action_label="需要你检查",
                    updated_at=r["updated_at"],
                    read_at=r["read_at"],
                    target=target,
                    target_label=target_label,
                    diagnostics={
                        "error_code": r["kind"],
                        "task_id": r["source_id"],
                        "updated_at": r["updated_at"],
                    },
                )
            )

        # 3. Recent failed/interrupted turns or turns with unknown-outcome tools (last 7 days, latest 25).
        for r in conn.execute(
            "SELECT t.id, t.conversation_id, t.status, t.attempt_count, t.error_code, t.turn_kind, t.updated_at, "
            "c.persona_id, c.title AS conversation_name, p.label AS persona_name, "
            "(SELECT COUNT(*) FROM daily_tool_executions e WHERE e.turn_id=t.id AND e.status='succeeded') AS tool_ok, "
            "(SELECT COUNT(*) FROM daily_tool_executions e WHERE e.turn_id=t.id AND e.status='failed') AS tool_fail, "
            "(SELECT COUNT(*) FROM daily_tool_executions e WHERE e.turn_id=t.id AND e.status='unknown') AS tool_unknown "
            "FROM daily_turns t "
            "JOIN daily_conversations c ON c.id=t.conversation_id "
            "JOIN daily_personas p ON p.id=c.persona_id "
            "WHERE p.status='active' AND c.archived_at IS NULL "
            "AND t.updated_at >= datetime('now', '-7 days') "
            "AND (t.status='failed' OR EXISTS("
            "  SELECT 1 FROM daily_tool_executions e WHERE e.turn_id=t.id AND e.status='unknown'"
            ")) "
            "ORDER BY t.updated_at DESC LIMIT 25"
        ).fetchall():
            # Skip cancelled turns (cancelled is closed, not an active exception needing recovery).
            if r["error_code"] == "cancelled":
                continue
            is_unknown = int(r["tool_unknown"] or 0) > 0
            status = "interrupted" if is_unknown or r["error_code"] in {"interrupted", "stream_interrupted"} else "failed"
            title_prefix = "自主唤醒" if r["turn_kind"] == "autonomous_wake" else "聊天回合"
            what, base_preserved = _error_summary(r["error_code"])
            tool_ok = int(r["tool_ok"] or 0)
            tool_fail = int(r["tool_fail"] or 0)
            preserved = base_preserved
            if tool_ok > 0:
                preserved = f"此前成功执行的 {tool_ok} 次工具结果已保留，不会改判为失败。"
            if is_unknown:
                what = f"有 {r['tool_unknown']} 次工具调用在中断时结果未确认，无法保证是否已生效。"
            target = "/daily/" + quote(r["persona_id"], safe="") + "?" + urlencode({"conversation": r["conversation_id"]})
            items.append(
                _item(
                    key=f"attention:turn:{r['id']}",
                    source_type="wake_turn" if r["turn_kind"] == "autonomous_wake" else "chat_turn",
                    status=status,
                    severity="high" if is_unknown else "medium",
                    persona_id=r["persona_id"],
                    persona_name=r["persona_name"],
                    conversation_id=r["conversation_id"],
                    conversation_name=r["conversation_name"],
                    title=f"{title_prefix}{'结果待核实' if status == 'interrupted' else '未完成'}",
                    where="唤醒执行" if r["turn_kind"] == "autonomous_wake" else "聊天模型与工具",
                    what_failed=what,
                    preserved=preserved,
                    next_step="本次回合已停止，不会自动重放；可展开过程核对已执行步骤，或回到会话继续。",
                    user_action_needed=True,
                    user_action_label="建议核实" if is_unknown else "需要关注",
                    updated_at=r["updated_at"],
                    read_at=None,
                    target=target,
                    target_label="前往会话",
                    turn_id=r["id"],
                    diagnostics={
                        "error_code": _sanitize_code(r["error_code"]),
                        "task_id": r["id"],
                        "attempt_count": int(r["attempt_count"] or 1),
                        "tool_succeeded": tool_ok,
                        "tool_failed": tool_fail,
                        "tool_unknown": int(r["tool_unknown"] or 0),
                        "updated_at": r["updated_at"],
                    },
                )
            )

        # 4. Failed or retrying recall index jobs (aggregated per persona to prevent spam).
        for r in conn.execute(
            "SELECT j.persona_id, p.label AS persona_name, "
            "SUM(CASE WHEN j.status='failed' THEN 1 ELSE 0 END) AS failed_cnt, "
            "SUM(CASE WHEN j.status='retry' THEN 1 ELSE 0 END) AS retry_cnt, "
            "MAX(j.attempts) AS max_attempts, MAX(j.updated_at) AS last_at "
            "FROM daily_recall_index_jobs j "
            "JOIN daily_personas p ON p.id=j.persona_id "
            "WHERE p.status='active' AND j.status IN ('failed', 'retry') "
            "GROUP BY j.persona_id"
        ).fetchall():
            failed_cnt = int(r["failed_cnt"] or 0)
            retry_cnt = int(r["retry_cnt"] or 0)
            if failed_cnt == 0 and retry_cnt == 0:
                continue
            status = "failed" if failed_cnt > 0 else "retrying"
            target = "/daily/" + quote(r["persona_id"], safe="") + "?" + urlencode({"panel": "memoryCenter"})
            items.append(
                _item(
                    key=f"attention:index:{r['persona_id']}:{r['last_at']}",
                    source_type="recall_index",
                    status=status,
                    severity="high" if failed_cnt > 0 else "medium",
                    persona_id=r["persona_id"],
                    persona_name=r["persona_name"],
                    conversation_id=None,
                    conversation_name=None,
                    title="记忆召回索引异常" if failed_cnt > 0 else "记忆召回索引等待重试",
                    where="召回索引维护",
                    what_failed=(
                        f"{failed_cnt} 项索引任务已失败" + (f"，另有 {retry_cnt} 项等待重试。" if retry_cnt else "。")
                        if failed_cnt > 0
                        else f"{retry_cnt} 项索引任务暂时失败，正在等待自动重试。"
                    ),
                    preserved="原始记忆文本已正常保存；召回会自动走关键词/降级路径。",
                    next_step=(
                        "失败项已停止自动重试，请检查向量模型配置或网络状态。"
                        if failed_cnt > 0
                        else "后台会在退避时间到达后自动重试，成功后会自行消失。"
                    ),
                    user_action_needed=failed_cnt > 0,
                    user_action_label="需要检查向量配置" if failed_cnt > 0 else "等待自动重试",
                    updated_at=r["last_at"],
                    read_at=None,
                    target=target,
                    target_label="查看记忆",
                    diagnostics={
                        "error_code": "index_failed" if failed_cnt > 0 else "index_retrying",
                        "task_id": r["persona_id"],
                        "attempt_count": int(r["max_attempts"] or 0),
                        "failed_count": failed_cnt,
                        "retry_count": retry_cnt,
                        "updated_at": r["last_at"],
                    },
                )
            )

        # 5. Failed shared user profile jobs (current epoch only, when feature is enabled).
        prof_doc = conn.execute("SELECT enabled, epoch FROM daily_user_profile_document WHERE id=1").fetchone()
        profile_enabled = bool(prof_doc and prof_doc["enabled"])
        if profile_enabled:
            prof_fail = conn.execute(
                "SELECT COUNT(*) AS cnt, MAX(attempts) AS max_attempts, MAX(updated_at) AS last_at, MAX(seq) AS last_seq "
                "FROM daily_user_profile_jobs WHERE status='failed' AND epoch=?",
                (int(prof_doc["epoch"]),),
            ).fetchone()
        else:
            prof_fail = None
        if prof_fail and int(prof_fail["cnt"] or 0) > 0:
            cnt = int(prof_fail["cnt"])
            items.append(
                _item(
                    key=f"attention:user_profile:{prof_fail['last_seq']}",
                    source_type="user_profile",
                    status="failed",
                    severity="medium",
                    persona_id=None,
                    persona_name="全局",
                    conversation_id=None,
                    conversation_name=None,
                    title=f"共享用户近况维护失败（{cnt} 项）",
                    where="共享用户近况维护",
                    what_failed=f"有 {cnt} 项近况维护任务未能完成。",
                    preserved="既有共享用户近况内容完整保留，未写入损坏数据。",
                    next_step="失败任务已停止自动重试；可前往日常区检查模型配置或在近况页手动校对。",
                    user_action_needed=True,
                    user_action_label="需要检查",
                    updated_at=prof_fail["last_at"],
                    read_at=None,
                    target="/daily",
                    target_label="前往日常区",
                    diagnostics={
                        "error_code": "user_profile_job_failed",
                        "task_id": f"profile_job_{prof_fail['last_seq']}",
                        "attempt_count": int(prof_fail["max_attempts"] or 0),
                        "failed_count": cnt,
                        "updated_at": prof_fail["last_at"],
                    },
                )
            )

        # 6. Worker heartbeat offline / stale alert (only if worker is actually down and any loop is enabled).
        hb = worker_heartbeat.read(settings)
        if not hb["running"] and (bg["nightly_consolidation_enabled"] or bg["wake_active"] or bg["cognition_review_enabled"] or profile_enabled):
            items.append(
                _item(
                    key="attention:worker:offline",
                    source_type="worker",
                    status="degraded",
                    severity="high",
                    persona_id=None,
                    persona_name="全局",
                    conversation_id=None,
                    conversation_name=None,
                    title="后台 Worker 当前未在线",
                    where="后台运行循环",
                    what_failed="后台 Worker 心跳已停止或过期，定时唤醒、夜间整理与索引维护暂时不会推进。",
                    preserved="所有已登记的预约和待整理记录都安全保留在数据库中。",
                    next_step="重启后台 Worker 后会自动恢复轮询；若仅关闭功能则不会触发此提示。",
                    user_action_needed=True,
                    user_action_label="请检查后台服务",
                    updated_at=hb.get("updated_at") or utcnow_iso(),
                    read_at=None,
                    target=None,
                    target_label="",
                    diagnostics={
                        "error_code": "worker_heartbeat_stale",
                        "task_id": "worker-heartbeat",
                        "age_seconds": hb.get("age_seconds"),
                        "updated_at": hb.get("updated_at"),
                    },
                )
            )

        def _resolve_tool_exp_persona(pkg_id: str, preferred_pid: str | None) -> tuple[str | None, str]:
            if preferred_pid:
                p_row = conn.execute(
                    "SELECT id, label FROM daily_personas WHERE id=? AND status='active'",
                    (preferred_pid,),
                ).fetchone()
                if p_row is not None:
                    return str(p_row["id"]), str(p_row["label"] or p_row["id"])
            pref_row = conn.execute(
                "SELECT p.id, p.label FROM daily_persona_tool_preferences pr"
                " JOIN daily_personas p ON p.id = pr.persona_id"
                " WHERE pr.package_id=? AND pr.enabled=1 AND p.status='active'"
                " ORDER BY p.created_at ASC LIMIT 1",
                (pkg_id,),
            ).fetchone()
            if pref_row is not None:
                return str(pref_row["id"]), str(pref_row["label"] or pref_row["id"])
            fallback = conn.execute(
                "SELECT id, label FROM daily_personas WHERE status='active' ORDER BY created_at ASC LIMIT 1",
            ).fetchone()
            if fallback is not None:
                return str(fallback["id"]), str(fallback["label"] or fallback["id"])
            return None, "全局"

        # 7. Pending shared tool experience proposals (grouped per package to prevent duplicate spam).
        prop_rows = conn.execute(
            "SELECT e.package_id, p.name AS package_name, COUNT(*) AS cnt,"
            " MAX(e.id) AS latest_id, MAX(COALESCE(e.updated_at, e.created_at)) AS last_at,"
            " MAX(COALESCE(e.author_persona_id, e.persona_id)) AS preferred_pid"
            " FROM daily_tool_experiences e"
            " JOIN daily_tool_packages p ON p.id = e.package_id"
            " WHERE e.scope='shared' AND e.status='proposed' AND p.removed_at IS NULL"
            " GROUP BY e.package_id",
        ).fetchall()
        for pr in prop_rows:
            pkg_id = str(pr["package_id"])
            pkg_name = str(pr["package_name"] or pkg_id)
            cnt = int(pr["cnt"] or 0)
            if cnt <= 0:
                continue
            target_pid, target_pname = _resolve_tool_exp_persona(pkg_id, pr["preferred_pid"])
            target_url = (
                f"/daily/{quote(target_pid, safe='')}?{urlencode({'panel': 'tools', 'package_id': pkg_id, 'section': 'experiences', 'exp_tab': 'proposed'})}"
                if target_pid else "/daily"
            )
            items.append(
                _item(
                    key=f"attention:tool_exp_proposal:{pkg_id}:{pr['latest_id']}",
                    source_type="tool_experience",
                    status="waiting_confirmation",
                    severity="low",
                    persona_id=target_pid,
                    persona_name=target_pname,
                    conversation_id=None,
                    conversation_name=None,
                    title=f"{pkg_name} 有 {cnt} 条待审核的共享工具经验",
                    where=f"工具包 · {pkg_name}",
                    what_failed=f"人格提议了 {cnt} 条可跨人格共享的工具经验，尚未审核发布。",
                    preserved="未审核前不会对其他人格生效；原人格的个人经验不受影响。",
                    next_step="前往工具包管理页的「使用经验 → 待审核」查看并决定是否发布共享。",
                    user_action_needed=True,
                    user_action_label="去审核",
                    updated_at=pr["last_at"],
                    read_at=None,
                    target=target_url,
                    target_label="前往工具经验",
                    diagnostics={
                        "error_code": "tool_experience_proposal_pending",
                        "package_id": pkg_id,
                        "pending_count": cnt,
                        "updated_at": pr["last_at"],
                    },
                )
            )

        # 8. Stale tool experiences after package/tool upgrade (merged per package & catalog_revision).
        stale_rows = conn.execute(
            "SELECT e.package_id, p.name AS package_name, p.catalog_revision, COUNT(*) AS cnt,"
            " MAX(COALESCE(e.updated_at, e.created_at)) AS last_at,"
            " MAX(COALESCE(e.persona_id, e.author_persona_id)) AS preferred_pid"
            " FROM daily_tool_experiences e"
            " JOIN daily_tool_packages p ON p.id = e.package_id"
            " LEFT JOIN daily_package_tools t ON t.id = e.tool_id AND t.package_id = e.package_id"
            " WHERE e.status='published' AND e.tool_id IS NOT NULL AND p.removed_at IS NULL"
            " AND (t.id IS NULL OR t.retired_at IS NOT NULL OR e.applies_sha256 IS NULL OR e.applies_sha256 <> t.schema_sha256)"
            " GROUP BY e.package_id",
        ).fetchall()
        for sr in stale_rows:
            pkg_id = str(sr["package_id"])
            pkg_name = str(sr["package_name"] or pkg_id)
            cnt = int(sr["cnt"] or 0)
            if cnt <= 0:
                continue
            target_pid, target_pname = _resolve_tool_exp_persona(pkg_id, sr["preferred_pid"])
            target_url = (
                f"/daily/{quote(target_pid, safe='')}?{urlencode({'panel': 'tools', 'package_id': pkg_id, 'section': 'experiences', 'exp_tab': 'inactive'})}"
                if target_pid else "/daily"
            )
            items.append(
                _item(
                    key=f"attention:tool_exp_stale:{pkg_id}:rev{sr['catalog_revision']}",
                    source_type="tool_experience",
                    status="degraded",
                    severity="low",
                    persona_id=target_pid,
                    persona_name=target_pname,
                    conversation_id=None,
                    conversation_name=None,
                    title=f"{pkg_name} 工具升级导致 {cnt} 条经验失效",
                    where=f"工具包 · {pkg_name}",
                    what_failed=f"工具定义已更新或退役，{cnt} 条旧工具经验已自动暂停提供。",
                    preserved="历史经验已完整保留，未自动删除。",
                    next_step="可前往工具包管理页的「使用经验 → 已失效/停用」修订或停用旧经验。",
                    user_action_needed=True,
                    user_action_label="去核对",
                    updated_at=sr["last_at"],
                    read_at=None,
                    target=target_url,
                    target_label="查看失效经验",
                    diagnostics={
                        "error_code": "tool_experience_stale",
                        "package_id": pkg_id,
                        "stale_count": cnt,
                        "catalog_revision": int(sr["catalog_revision"] or 0),
                        "updated_at": sr["last_at"],
                    },
                )
            )

        # Merge read receipts from starcore_activity_reads (separate from resolution!).
        read_keys = [it["id"] for it in items if not it["id"].startswith("attention:notice:")]
        reads = _read_map(conn, read_keys)
        for it in items:
            if it["read_at"] is None and it["id"] in reads:
                it["read_at"] = reads[it["id"]]

    # Sort waiting_confirmation first, then newest updated_at descending within each tier.
    waiting = sorted([i for i in items if i["status"] == "waiting_confirmation"], key=lambda x: x["updated_at"] or "", reverse=True)
    others = sorted([i for i in items if i["status"] != "waiting_confirmation"], key=lambda x: x["updated_at"] or "", reverse=True)
    ordered = (waiting + others)[:limit]
    return {
        "items": ordered,
        "total": len(items),
        "unread": sum(1 for i in items if not i["read_at"]),
    }


def mark_attention_read(settings, ids: list[str]) -> dict[str, Any]:
    """Mark attention cards as seen without resolving or modifying underlying tasks."""
    if not ids:
        raise InvalidRequest("缺少已读标识")
    stamp = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        for ident in ids:
            if ident.startswith("attention:notice:"):
                try:
                    nid = int(ident.split(":")[-1])
                except ValueError:
                    continue
                conn.execute(
                    "UPDATE starcore_notifications SET read_at=COALESCE(read_at,?) WHERE id=? AND category='action'",
                    (stamp, nid),
                )
            elif ident.startswith("attention:"):
                conn.execute(
                    "INSERT OR IGNORE INTO starcore_activity_reads(activity_key,read_at) VALUES (?,?)",
                    (ident, stamp),
                )
    return {"ok": True}
