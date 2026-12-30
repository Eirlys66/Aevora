"""夜间认知内省：按域初筛原话切片 -> 活跃窗口唤醒主模型直写 T3。

设计契约：
- 仅增量扩展，不删除任何既有心语卡、反思整理或手动工具；
- 上游只从 mood（心境与自我）与 bond（彼此关系）域尚未初筛的新原子记忆反查真实原话；
- 只给本次真正送入筛选模型的原话所对应的原子记忆打已筛标记，超出 12 组或预算截断的自动留待下批；
- 每个自然整理日每个人格最多自动初筛一次（trigger_source='nightly'）；deferred 顺延任务独立持续补发；
- 具备并发互斥（同人格同时仅允许一条 screening/waking）与崩溃/重启恢复（recover_unfinished_runs）；
- 后台 cognition_processing 门卫只挑 0~3 段原话编号，绝不代写认知草稿。
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
import re
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

from . import daily_persona_activity as activity_gate
from ..clock import utcnow, utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict
from ..ids import new_id
from ..model_profiles import get_chat_profile
from . import daily_background_settings, daily_cognition_context, daily_model_io, memory_prompts

log = logging.getLogger("aevora.daily.cognition_introspect")

TARGET_DOMAIN_KEYS = ("mood", "bond")
MAX_SELECTED_QUOTES = 3
MAX_CANDIDATE_SLICES = 12
MAX_SLICE_CHARS = 1800
USER_IDLE_DEFER_MINUTES = 15
STALE_LEASE_MINUTES = 10
NIGHTLY_CUTOFF_HOUR = 5
MAX_NIGHTLY_SCREEN_FAILURES = 3
MAX_WAKE_RETRIES = 3
# 最多尝试 3 次（含首次）：第 1 次失败退避 60s，第 2 次失败退避 300s，第 3 次失败落终态 failed。
WAKE_RETRY_BACKOFF_SECONDS = (60, 300)


def _local_date(settings: Settings, *, now: datetime | None = None) -> str:
    """与夜间主题巩固统一的 05:00 切日规则：本地 05:00 前归属前一日，05:00 及之后归属当日。"""
    tz = ZoneInfo(settings.owner_timezone)
    moment = (now or utcnow()).astimezone(tz)
    if moment.hour < NIGHTLY_CUTOFF_HOUR:
        moment = moment - timedelta(days=1)
    return moment.strftime("%Y-%m-%d")


def _parse_wake_retry(reason: str | None) -> tuple[int, datetime | None]:
    text = str(reason or "").strip()
    if not text.startswith("wake_retry:"):
        return 0, None
    parts = text.split(":", 2)
    try:
        attempts = int(parts[1])
    except (IndexError, ValueError):
        return 0, None
    rest = parts[2] if len(parts) >= 3 else ""
    if not rest or rest.startswith(":"):
        return attempts, None
    return attempts, _parse_utc(rest)


def _preserve_defer_reason(prev_attempts: int, tag: str) -> str:
    """因会话忙碌或崩溃恢复退回 deferred 时保留已有失败重试计数，不清零也不追加额外退避。"""
    if prev_attempts > 0:
        return f"wake_retry:{prev_attempts}::{tag}"
    return tag


def _record_wake_failure(
    conn, run_id: str, *, prev_attempts: int, exc: Exception, now: datetime,
) -> tuple[str, str]:
    """唤醒失败有限重试 + 退避；超过上限落终态 failed，不再无限循环。"""
    next_attempts = prev_attempts + 1
    err_text = f"{type(exc).__name__}: {exc}"[:400]
    stamp = utcnow_iso()
    if next_attempts >= MAX_WAKE_RETRIES:
        conn.execute(
            "UPDATE daily_cognition_introspect_runs "
            "SET status='failed', reason='wake_max_retries_exceeded', error=?, updated_at=? WHERE id=?",
            (err_text, stamp, run_id),
        )
        return "failed", "wake_max_retries_exceeded"
    backoff_sec = WAKE_RETRY_BACKOFF_SECONDS[min(next_attempts - 1, len(WAKE_RETRY_BACKOFF_SECONDS) - 1)]
    next_retry_iso = (now + timedelta(seconds=backoff_sec)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    retry_reason = f"wake_retry:{next_attempts}:{next_retry_iso}"
    conn.execute(
        "UPDATE daily_cognition_introspect_runs "
        "SET status='deferred', reason=?, error=?, updated_at=? WHERE id=?",
        (retry_reason, err_text, stamp, run_id),
    )
    return "deferred", retry_reason


def _parse_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _collect_unscreened_atoms(conn, persona_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT m.id AS atomic_memory_id, m.current_revision_id AS revision_id, "
        "m.conversation_id, m.spoken_at, d.system_key AS domain_key, d.name AS domain_name, "
        "r.content AS summary, r.importance "
        "FROM daily_atomic_memories m "
        "JOIN daily_domains d ON d.id = m.domain_id "
        "JOIN daily_atomic_memory_revisions r ON r.id = m.current_revision_id "
        "WHERE m.persona_id=? AND m.status='active' "
        "AND d.system_key IN ('mood', 'bond') "
        "AND m.current_revision_id IS NOT NULL "
        "AND NOT EXISTS ("
        "  SELECT 1 FROM daily_cognition_screened_atoms s "
        "  WHERE s.persona_id=m.persona_id "
        "    AND s.atomic_memory_id=m.id "
        "    AND s.revision_id=m.current_revision_id"
        ") "
        "ORDER BY m.spoken_at ASC, m.created_at ASC, m.id ASC LIMIT 60",
        (persona_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def _build_quote_slices(
    conn, persona_id: str, atoms: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], set[str]]:
    """顺着 daily_atomic_memory_sources 反查回合，合并同会话相邻回合为完整原话切片。

    返回 ``(slices, unresolvable_atom_ids)``：
    - 仅纳入前 MAX_CANDIDATE_SLICES 组且实际装进字符预算的回合及其原子记忆；
    - 超出 MAX_CANDIDATE_SLICES 的组（如第 13 组及以后）不进入 slices 也不进入 unresolvable，
      留待下一批自动处理，绝不提前标记已筛。
    """
    turn_atoms: dict[tuple[str, int], dict[str, Any]] = {}
    resolved_atom_ids: set[str] = set()
    for atom in atoms:
        rev_id = atom["revision_id"]
        aid = str(atom["atomic_memory_id"])
        src_rows = conn.execute(
            "SELECT source_user_message_id, source_assistant_message_id "
            "FROM daily_atomic_memory_sources WHERE revision_id=? ORDER BY ordinal ASC",
            (rev_id,),
        ).fetchall()
        for sr in src_rows:
            turn_row = None
            if sr["source_user_message_id"]:
                turn_row = conn.execute(
                    "SELECT t.id AS turn_id, t.conversation_id, t.seq, t.created_at, "
                    "s.id AS user_msg_id, s.content AS user_content, "
                    "m.id AS asst_msg_id, m.content AS asst_content "
                    "FROM daily_visible_inputs s "
                    "JOIN daily_turns t ON t.id = s.turn_id "
                    "LEFT JOIN daily_visible_replies m ON m.turn_id = t.id "
                    "WHERE s.id=? AND t.turn_kind='user'",
                    (sr["source_user_message_id"],),
                ).fetchone()
            elif sr["source_assistant_message_id"]:
                turn_row = conn.execute(
                    "SELECT t.id AS turn_id, t.conversation_id, t.seq, t.created_at, "
                    "s.id AS user_msg_id, s.content AS user_content, "
                    "m.id AS asst_msg_id, m.content AS asst_content "
                    "FROM daily_visible_replies m "
                    "JOIN daily_turns t ON t.id = m.turn_id "
                    "LEFT JOIN daily_visible_inputs s ON s.turn_id = t.id "
                    "WHERE m.id=? AND t.turn_kind='user'",
                    (sr["source_assistant_message_id"],),
                ).fetchone()
            if turn_row is None or turn_row["seq"] is None or not turn_row["user_msg_id"]:
                continue
            resolved_atom_ids.add(aid)
            key = (str(turn_row["conversation_id"]), int(turn_row["seq"]))
            entry = turn_atoms.get(key)
            if entry is None:
                entry = {
                    "conversation_id": str(turn_row["conversation_id"]),
                    "seq": int(turn_row["seq"]),
                    "turn_id": str(turn_row["turn_id"]),
                    "created_at": str(turn_row["created_at"]),
                    "user_msg_id": str(turn_row["user_msg_id"]),
                    "user_content": str(turn_row["user_content"] or ""),
                    "asst_content": str(turn_row["asst_content"] or ""),
                    "atomic_memory_ids": [],
                    "domains": set(),
                }
                turn_atoms[key] = entry
            if aid not in entry["atomic_memory_ids"]:
                entry["atomic_memory_ids"].append(aid)
            entry["domains"].add(str(atom["domain_name"]))

    unresolvable_atom_ids = {str(a["atomic_memory_id"]) for a in atoms} - resolved_atom_ids

    ordered = sorted(turn_atoms.values(), key=lambda x: (x["conversation_id"], x["seq"]))
    groups: list[list[dict[str, Any]]] = []
    for item in ordered:
        if (
            groups
            and groups[-1][-1]["conversation_id"] == item["conversation_id"]
            and item["seq"] - groups[-1][-1]["seq"] <= 1
            and len(groups[-1]) < 4
        ):
            groups[-1].append(item)
        else:
            groups.append([item])

    slices: list[dict[str, Any]] = []
    for idx, grp in enumerate(groups[:MAX_CANDIDATE_SLICES], 1):
        lines: list[str] = []
        atom_ids: list[str] = []
        user_msg_ids: list[str] = []
        domains: list[str] = []
        turn_seqs: list[int] = []
        char_len = 0
        truncated = False
        for turn in grp:
            t_lines: list[str] = []
            u_text = turn["user_content"].strip()
            a_text = turn["asst_content"].strip()
            if u_text:
                t_lines.append(f"对方：{u_text}")
            if a_text:
                t_lines.append(f"你：{a_text}")
            block = "\n".join(t_lines)
            if not block:
                continue
            projected = char_len + (1 if lines else 0) + len(block)
            if lines and projected > MAX_SLICE_CHARS:
                truncated = True
                break
            if len(block) > MAX_SLICE_CHARS:
                block = block[:MAX_SLICE_CHARS].rstrip() + "…"
                truncated = True
            lines.append(block)
            char_len += (1 if len(lines) > 1 else 0) + len(block)
            turn_seqs.append(turn["seq"])
            if turn["user_msg_id"] not in user_msg_ids:
                user_msg_ids.append(turn["user_msg_id"])
            for aid in turn["atomic_memory_ids"]:
                if aid not in atom_ids:
                    atom_ids.append(aid)
            for dn in sorted(turn["domains"]):
                if dn not in domains:
                    domains.append(dn)
        dialogue = "\n".join(lines).strip()
        if not dialogue or not user_msg_ids:
            continue
        slices.append({
            "quote_id": f"Q{idx}",
            "conversation_id": grp[0]["conversation_id"],
            "turn_seqs": turn_seqs,
            "started_at": grp[0]["created_at"],
            "domains": domains,
            "atomic_memory_ids": atom_ids,
            "source_user_message_ids": user_msg_ids,
            "dialogue": dialogue,
            "truncated": truncated,
        })
    return slices, unresolvable_atom_ids


def _load_active_t3_briefs(conn, persona_id: str) -> list[dict[str, str]]:
    rows = conn.execute(
        "SELECT s.id, s.title, s.current_revision_id "
        "FROM daily_self_awareness s "
        "WHERE s.persona_id=? AND s.status='active' "
        "ORDER BY s.updated_at DESC, s.id ASC LIMIT 40",
        (persona_id,),
    ).fetchall()
    return [
        {
            "id": str(r["id"]),
            "title": str(r["title"]),
            "revision_id": str(r["current_revision_id"] or ""),
        }
        for r in rows
    ]


def _extract_json_object(text: str) -> dict[str, Any]:
    raw = str(text or "").strip()
    m = re.search(r"\{.*\}", raw, re.S)
    if not m:
        raise ValueError("门卫模型未返回有效 JSON 对象")
    parsed = json.loads(m.group(0))
    if not isinstance(parsed, dict):
        raise ValueError("门卫返回必须是 JSON 对象")
    return parsed


def _screen_quotes(
    settings: Settings,
    persona_id: str,
    slices: list[dict[str, Any]],
    t3_briefs: list[dict[str, str]],
    *,
    request_model: Callable[..., dict] | None = None,
) -> tuple[list[str], str]:
    """用 cognition_processing 门卫模型挑出 0~3 段原话编号，绝不代写认知草稿。"""
    from .model_reasoning import for_background

    persona_ctx = daily_cognition_context.build_background(settings, persona_id)
    t3_lines = (
        "\n".join(f"- [{b['id']}] {b['title']}" for b in t3_briefs)
        if t3_briefs else "（目前尚无活跃的 T3 自我认知）"
    )
    slice_blocks = "\n\n".join(
        f"### {s['quote_id']}（域：{'、'.join(s['domains'])}｜时间：{s['started_at'][:16]}）\n{s['dialogue']}"
        for s in slices
    )
    system_prompt = memory_prompts.load(settings, "cognition_introspect_screen").render()
    user_prompt = (
        f"{persona_ctx}\n\n"
        f"【现有活跃 T3 自我认知目录】\n{t3_lines}\n\n"
        f"【今日候选原话片段】\n{slice_blocks}"
    )
    profile = for_background(get_chat_profile(settings, "cognition_processing"))
    caller = request_model or daily_model_io._request_model
    resp = caller(profile, [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ])
    parsed = _extract_json_object(resp.get("content", ""))
    raw_ids = parsed.get("selected_quote_ids")
    if not isinstance(raw_ids, list):
        raise ValueError("selected_quote_ids 必须是数组")
    valid = {s["quote_id"] for s in slices}
    selected: list[str] = []
    for item in raw_ids:
        qid = str(item or "").strip()
        if qid in valid and qid not in selected:
            selected.append(qid)
        if len(selected) >= MAX_SELECTED_QUOTES:
            break
    reason = str(parsed.get("reason_brief") or "").strip()[:120]
    return selected, reason


def _is_active_conversation_busy(conn, conversation_id: str, *, now: datetime) -> bool:
    if conn.execute(
        "SELECT 1 FROM daily_turns WHERE conversation_id=? AND status='pending' LIMIT 1",
        (conversation_id,),
    ).fetchone() is not None:
        return True
    last_user = conn.execute(
        "SELECT s.created_at FROM daily_visible_inputs s "
        "JOIN daily_turns t ON t.id = s.turn_id "
        "WHERE s.conversation_id=? AND t.turn_kind='user' "
        "ORDER BY t.seq DESC, s.created_at DESC LIMIT 1",
        (conversation_id,),
    ).fetchone()
    if last_user is not None:
        dt = _parse_utc(last_user["created_at"])
        if dt is not None and (now - dt) < timedelta(minutes=USER_IDLE_DEFER_MINUTES):
            return True
    return False


def _format_introspect_message(
    selected_quotes: list[dict[str, Any]],
    t3_briefs: list[dict[str, str]],
    *,
    intro_body: str | None = None,
) -> str:
    quote_parts = []
    for i, q in enumerate(selected_quotes, 1):
        domains = "、".join(q.get("domains") or []) or "心境/关系"
        quote_parts.append(
            f"[片段 {i}]（{domains} · {str(q.get('started_at') or '')[:16]}）\n{q['dialogue']}"
        )
    t3_section = (
        "\n".join(
            f"- {b['title']}（id={b['id']}，rev={b['revision_id']}）"
            for b in t3_briefs[:25]
        )
        if t3_briefs else "（目前还没有已保存的活跃 T3 自我认知）"
    )
    body_text = (intro_body or "").strip() or memory_prompts.builtin("cognition_introspect_wake").body.strip()
    return (
        f"【夜间内省 · 今日递入 {len(selected_quotes)} 段触动原话】\n"
        f"{body_text}\n\n"
        + "\n\n".join(quote_parts)
        + f"\n\n【当前活跃 T3 自我认知简表】\n{t3_section}"
    )


def _select_active_conversation(conn, persona_id: str) -> str | None:
    row = conn.execute(
        "SELECT id FROM daily_conversations WHERE persona_id=? AND archived_at IS NULL "
        "ORDER BY updated_at DESC, id DESC LIMIT 1",
        (persona_id,),
    ).fetchone()
    return None if row is None else str(row["id"])


def _next_idempotency_key(conn, conversation_id: str, run_id: str) -> str:
    """若上次同 run_id 回合失败，分配新的重试幂等键；若已完成则复用以防重复执行。"""
    prefix = f"cogintro_{run_id}"
    rows = conn.execute(
        "SELECT idempotency_key, status FROM daily_turns "
        "WHERE conversation_id=? AND (idempotency_key=? OR idempotency_key LIKE ?) "
        "ORDER BY seq DESC",
        (conversation_id, prefix, f"{prefix}_r%"),
    ).fetchall()
    if not rows:
        return prefix
    for r in rows:
        if str(r["status"]) == "completed":
            return str(r["idempotency_key"])
    return f"{prefix}_r{len(rows) + 1}"


def dispatch_turn_via_api(
    settings: Settings,
    conversation_id: str,
    prompt_text: str,
    idempotency_key: str,
    wake_meta: dict[str, Any],
    *,
    timeout: int = 300,
) -> dict[str, Any]:
    """Worker 进程通过本机 API 委托执行内省回合，避免跨进程争抢 `.daily-chat.lock`。"""
    base = (settings.autonomous_wake_api_base or f"http://127.0.0.1:{settings.api_port}").rstrip("/")
    encoded_cid = urllib.parse.quote(conversation_id, safe="")
    url = f"{base}/api/daily/conversations/{encoded_cid}/cognition-introspect-turn"
    body = {
        "prompt_text": prompt_text,
        "idempotency_key": idempotency_key,
        "wake_meta": wake_meta,
    }
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if settings.api_token:
        headers["Authorization"] = f"Bearer {settings.api_token}"
    req = urllib.request.Request(url, data=payload, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:240]
        except Exception:
            pass
        if exc.code == 409:
            raise Conflict(detail or "conversation_busy") from None
        raise RuntimeError(f"cognition_introspect_api_http_{exc.code}: {detail}") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"cognition_introspect_api_unreachable: {exc.reason}") from None


def _dispatch_introspect_turn(
    settings: Settings,
    run_id: str,
    persona_id: str,
    conversation_id: str,
    selected_quotes: list[dict[str, Any]],
    t3_briefs: list[dict[str, str]],
    *,
    run_introspect_turn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    from . import daily_chat_stream

    conn = connect(settings.db_path)
    try:
        idempotency_key = _next_idempotency_key(conn, conversation_id, run_id)
    finally:
        conn.close()

    prompt_text = _format_introspect_message(
        selected_quotes, t3_briefs, intro_body=memory_prompts.load(settings, "cognition_introspect_wake").body
    )
    wake_meta = {
        "turn_kind": "cognition_introspect",
        "source": "cognition_introspect",
        "run_id": run_id,
        "quote_count": len(selected_quotes),
        "quotes": [
            {
                "quote_no": i,
                "quote_id": q["quote_id"],
                "started_at": q["started_at"],
                "domains": q["domains"],
                "atomic_memory_ids": q["atomic_memory_ids"],
                "source_user_message_ids": q["source_user_message_ids"],
            }
            for i, q in enumerate(selected_quotes, 1)
        ],
    }
    if run_introspect_turn is not None:
        return run_introspect_turn(settings, conversation_id, prompt_text, idempotency_key, wake_meta)

    async def _submit():
        return await daily_chat_stream.submit(
            settings,
            conversation_id,
            prompt_text,
            idempotency_key,
            streaming=False,
            wait=True,
            skip_distillation_check=True,
            wake_meta=wake_meta,
        )

    return asyncio.run(_submit())


def recover_unfinished_runs(
    settings: Settings,
    *,
    persona_id: str | None = None,
    stale_minutes: int = STALE_LEASE_MINUTES,
    now: datetime | None = None,
) -> dict[str, int]:
    """恢复服务重启或异常中断遗留的 screening / waking 任务，避免丢失或重复唤醒。"""
    moment = now or utcnow()
    cutoff = moment - timedelta(minutes=stale_minutes)
    recovered_screening = 0
    reconciled_completed = 0
    requeued_deferred = 0

    conn = connect(settings.db_path)
    try:
        if persona_id:
            rows = conn.execute(
                "SELECT * FROM daily_cognition_introspect_runs "
                "WHERE persona_id=? AND status IN ('screening', 'waking') ORDER BY created_at ASC",
                (persona_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM daily_cognition_introspect_runs "
                "WHERE status IN ('screening', 'waking') ORDER BY created_at ASC",
            ).fetchall()
        for row in rows:
            upd = _parse_utc(row["updated_at"])
            if upd is not None and upd > cutoff:
                continue
            run_id = str(row["id"])
            status = str(row["status"])
            stamp = utcnow_iso()
            with tx(conn):
                if status == "screening":
                    updated = conn.execute(
                        "UPDATE daily_cognition_introspect_runs "
                        "SET status='failed', reason='interrupted_during_screening', error='recovered_stale_screening', updated_at=? "
                        "WHERE id=? AND status='screening'",
                        (stamp, run_id),
                    ).rowcount
                    if updated:
                        recovered_screening += 1
                elif status == "waking":
                    cid = row["conversation_id"]
                    prefix = f"cogintro_{run_id}"
                    turn = None
                    if cid:
                        turn = conn.execute(
                            "SELECT id, status FROM daily_turns "
                            "WHERE conversation_id=? AND (idempotency_key=? OR idempotency_key LIKE ?) "
                            "ORDER BY seq DESC LIMIT 1",
                            (cid, prefix, f"{prefix}_r%"),
                        ).fetchone()
                    if turn is not None and str(turn["status"]) == "completed":
                        updated = conn.execute(
                            "UPDATE daily_cognition_introspect_runs "
                            "SET status='completed', turn_id=?, reason='reconciled_completed_turn', updated_at=? "
                            "WHERE id=? AND status='waking'",
                            (str(turn["id"]), stamp, run_id),
                        ).rowcount
                        if updated:
                            reconciled_completed += 1
                    elif turn is not None and str(turn["status"]) == "pending":
                        continue
                    else:
                        prev_attempts, _ = _parse_wake_retry(row["reason"])
                        preserved_reason = _preserve_defer_reason(prev_attempts, "recovered_from_waking")
                        updated = conn.execute(
                            "UPDATE daily_cognition_introspect_runs "
                            "SET status='deferred', reason=?, updated_at=? "
                            "WHERE id=? AND status='waking'",
                            (preserved_reason, stamp, run_id),
                        ).rowcount
                        if updated:
                            requeued_deferred += 1
    finally:
        conn.close()

    return {
        "recovered_screening": recovered_screening,
        "reconciled_completed": reconciled_completed,
        "requeued_deferred": requeued_deferred,
    }


def dispatch_deferred_runs(
    settings: Settings,
    *,
    persona_id: str | None = None,
    force: bool = False,
    now: datetime | None = None,
    run_introspect_turn: Callable[..., dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """尝试补发因用户正在聊天或重启恢复而处于 deferred 的夜间内省任务。"""
    moment = now or utcnow()
    recover_unfinished_runs(settings, persona_id=persona_id, now=moment)
    now = moment
    conn = connect(settings.db_path)
    try:
        if persona_id:
            rows = conn.execute(
                "SELECT * FROM daily_cognition_introspect_runs WHERE persona_id=? AND status='deferred' ORDER BY created_at ASC",
                (persona_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM daily_cognition_introspect_runs WHERE status='deferred' ORDER BY created_at ASC",
            ).fetchall()
        deferred = [dict(r) for r in rows]
    finally:
        conn.close()

    results: list[dict[str, Any]] = []
    for run in deferred:
        pid = str(run["persona_id"])
        with activity_gate.activity(settings, pid, "review") as allowed:
            if not allowed:
                continue
            run_id = str(run["id"])
            prev_attempts, next_retry_at = _parse_wake_retry(run.get("reason"))
            if not force and next_retry_at is not None and now < next_retry_at:
                results.append({"run_id": run_id, "status": "deferred", "reason": "retry_backoff"})
                continue
            quotes = json.loads(run["selected_quotes_json"] or "[]")
            conn = connect(settings.db_path)
            try:
                cid = _select_active_conversation(conn, pid)
                if not cid:
                    with tx(conn):
                        conn.execute(
                            "UPDATE daily_cognition_introspect_runs SET status='skipped', reason='no_active_conversation', updated_at=? "
                            "WHERE id=? AND status='deferred'",
                            (utcnow_iso(), run_id),
                        )
                    results.append({"run_id": run_id, "status": "skipped", "reason": "no_active_conversation"})
                    continue
                if not force and _is_active_conversation_busy(conn, cid, now=now):
                    results.append({"run_id": run_id, "status": "deferred", "reason": "conversation_busy"})
                    continue
                t3_briefs = _load_active_t3_briefs(conn, pid)
                with tx(conn):
                    if conn.execute(
                        "SELECT 1 FROM daily_cognition_introspect_runs WHERE persona_id=? AND status IN ('screening','waking') LIMIT 1",
                        (pid,),
                    ).fetchone() is not None:
                        results.append({"run_id": run_id, "status": "deferred", "reason": "another_run_active"})
                        continue
                    claimed = conn.execute(
                        "UPDATE daily_cognition_introspect_runs SET status='waking', conversation_id=?, updated_at=? "
                        "WHERE id=? AND status='deferred'",
                        (cid, utcnow_iso(), run_id),
                    ).rowcount
                    if not claimed:
                        continue
            finally:
                conn.close()

            try:
                turn_res = _dispatch_introspect_turn(
                    settings, run_id, pid, cid, quotes, t3_briefs,
                    run_introspect_turn=run_introspect_turn,
                )
                turn_id = str((turn_res.get("turn") or {}).get("id") or "")
                conn = connect(settings.db_path)
                try:
                    with tx(conn):
                        conn.execute(
                            "UPDATE daily_cognition_introspect_runs SET status='completed', turn_id=?, updated_at=? WHERE id=?",
                            (turn_id or None, utcnow_iso(), run_id),
                        )
                finally:
                    conn.close()
                results.append({"run_id": run_id, "status": "completed", "turn_id": turn_id})
            except Conflict:
                preserved_reason = _preserve_defer_reason(prev_attempts, "conversation_busy")
                conn = connect(settings.db_path)
                try:
                    with tx(conn):
                        conn.execute(
                            "UPDATE daily_cognition_introspect_runs SET status='deferred', reason=?, updated_at=? WHERE id=?",
                            (preserved_reason, utcnow_iso(), run_id),
                        )
                finally:
                    conn.close()
                results.append({"run_id": run_id, "status": "deferred", "reason": preserved_reason})
            except Exception as exc:
                log.exception("夜间内省补发失败；run_id=%s persona_id=%s", run_id, pid)
                conn = connect(settings.db_path)
                try:
                    with tx(conn):
                        new_status, new_reason = _record_wake_failure(
                            conn, run_id, prev_attempts=prev_attempts, exc=exc, now=now,
                        )
                finally:
                    conn.close()
                results.append({"run_id": run_id, "status": new_status, "reason": new_reason, "error": str(exc)[:200]})
    return results


def _already_screened_nightly_today(conn, persona_id: str, run_date: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM daily_cognition_introspect_runs "
        "WHERE persona_id=? AND run_date=? AND trigger_source='nightly' "
        "AND status IN ('screening', 'waking', 'deferred', 'completed', 'skipped') LIMIT 1",
        (persona_id, run_date),
    ).fetchone() is not None


def _nightly_failure_count_today(conn, persona_id: str, run_date: str) -> int:
    return int(conn.execute(
        "SELECT COUNT(*) FROM daily_cognition_introspect_runs "
        "WHERE persona_id=? AND run_date=? AND trigger_source='nightly' AND status='failed'",
        (persona_id, run_date),
    ).fetchone()[0])


def screen_and_introspect_persona(settings, persona_id, **options):
    with activity_gate.activity(settings, persona_id, "review") as allowed:
        if not allowed:
            return {"persona_id": persona_id, "status": "skipped", "reason": "persona_paused"}
        return _screen_active_persona(settings, persona_id, **options)


def _screen_active_persona(
    settings: Settings,
    persona_id: str,
    *,
    trigger_source: str = "nightly",
    force: bool = False,
    now: datetime | None = None,
    request_model: Callable[..., dict] | None = None,
    run_introspect_turn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """为单个人格执行一轮「每日闸门 -> 并发领取 -> 域硬筛 -> 拼原话 -> 门卫选段 -> 活跃窗口内省」。"""
    moment = now or utcnow()
    recover_unfinished_runs(settings, persona_id=persona_id, now=moment)
    now = moment
    now_iso = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    run_id = new_id("cogintro")
    run_date = _local_date(settings, now=now)

    conn = connect(settings.db_path)
    try:
        with tx(conn):
            if trigger_source == "nightly" and not force:
                if _already_screened_nightly_today(conn, persona_id, run_date):
                    return {"status": "already_ran_today", "run_date": run_date}
                failed_today = _nightly_failure_count_today(conn, persona_id, run_date)
                if failed_today >= MAX_NIGHTLY_SCREEN_FAILURES:
                    return {
                        "status": "daily_failure_limit_reached",
                        "run_date": run_date,
                        "failed_count": failed_today,
                    }

            active_row = conn.execute(
                "SELECT id, status FROM daily_cognition_introspect_runs "
                "WHERE persona_id=? AND status IN ('screening', 'waking') LIMIT 1",
                (persona_id,),
            ).fetchone()
            if active_row is not None:
                return {"status": "already_running", "run_id": str(active_row["id"])}

            atoms = _collect_unscreened_atoms(conn, persona_id)
            if not atoms:
                conn.execute(
                    "INSERT INTO daily_cognition_introspect_runs "
                    "(id,persona_id,run_date,trigger_source,status,candidate_atom_count,reason,created_at,updated_at) "
                    "VALUES (?,?,?,?, 'skipped', 0, 'no_new_atoms', ?, ?)",
                    (run_id, persona_id, run_date, trigger_source, now_iso, now_iso),
                )
                return {"run_id": run_id, "status": "skipped", "reason": "no_new_atoms", "candidate_atoms": 0}

            slices, unresolvable_atom_ids = _build_quote_slices(conn, persona_id, atoms)
            t3_briefs = _load_active_t3_briefs(conn, persona_id)
            actual_candidate_ids = {aid for s in slices for aid in s["atomic_memory_ids"]}
            conn.execute(
                "INSERT INTO daily_cognition_introspect_runs "
                "(id,persona_id,run_date,trigger_source,status,candidate_atom_count,created_at,updated_at) "
                "VALUES (?,?,?,?, 'screening', ?, ?, ?)",
                (run_id, persona_id, run_date, trigger_source, len(actual_candidate_ids), now_iso, now_iso),
            )
    finally:
        conn.close()

    atom_by_id = {str(a["atomic_memory_id"]): a for a in atoms}

    if not slices:
        conn = connect(settings.db_path)
        try:
            with tx(conn):
                stamp = utcnow_iso()
                for aid in unresolvable_atom_ids:
                    a = atom_by_id.get(aid)
                    if a:
                        conn.execute(
                            "INSERT OR IGNORE INTO daily_cognition_screened_atoms "
                            "(persona_id,atomic_memory_id,revision_id,run_id,outcome,screened_at) VALUES (?,?,?,?, 'skipped', ?)",
                            (persona_id, a["atomic_memory_id"], a["revision_id"], run_id, stamp),
                        )
                conn.execute(
                    "UPDATE daily_cognition_introspect_runs SET status='skipped', reason='no_verifiable_quotes', updated_at=? WHERE id=?",
                    (stamp, run_id),
                )
        finally:
            conn.close()
        return {"run_id": run_id, "status": "skipped", "reason": "no_verifiable_quotes", "candidate_atoms": 0}

    try:
        selected_ids, reason_brief = _screen_quotes(
            settings, persona_id, slices, t3_briefs, request_model=request_model,
        )
    except Exception as exc:
        log.exception("夜间认知初筛门卫失败；run_id=%s persona_id=%s", run_id, persona_id)
        conn = connect(settings.db_path)
        try:
            with tx(conn):
                conn.execute(
                    "UPDATE daily_cognition_introspect_runs SET status='failed', error=?, updated_at=? "
                    "WHERE id=? AND status='screening'",
                    (f"{type(exc).__name__}: {exc}"[:400], utcnow_iso(), run_id),
                )
        finally:
            conn.close()
        return {"run_id": run_id, "status": "failed", "error": f"{type(exc).__name__}: {exc}"[:200]}

    selected_set = set(selected_ids)
    selected_quotes = [s for s in slices if s["quote_id"] in selected_set]
    selected_atom_ids = {aid for s in selected_quotes for aid in s["atomic_memory_ids"]}
    to_stamp_ids = actual_candidate_ids | unresolvable_atom_ids

    conn = connect(settings.db_path)
    try:
        stamp = utcnow_iso()
        with tx(conn):
            cur_run = conn.execute(
                "SELECT status FROM daily_cognition_introspect_runs WHERE id=?",
                (run_id,),
            ).fetchone()
            if cur_run is None or str(cur_run["status"]) != "screening":
                # 迟到写回保护：若筛选超时已被恢复为 failed 或被接管，绝不写已筛标记也不再唤醒。
                return {
                    "run_id": run_id,
                    "status": "stale_aborted",
                    "reason": "screening_lease_lost",
                }
            for aid in to_stamp_ids:
                a = atom_by_id.get(aid)
                if not a:
                    continue
                outcome = "selected" if aid in selected_atom_ids else "skipped"
                conn.execute(
                    "INSERT OR IGNORE INTO daily_cognition_screened_atoms "
                    "(persona_id,atomic_memory_id,revision_id,run_id,outcome,screened_at) VALUES (?,?,?,?,?,?)",
                    (persona_id, a["atomic_memory_id"], a["revision_id"], run_id, outcome, stamp),
                )
            if not selected_quotes:
                conn.execute(
                    "UPDATE daily_cognition_introspect_runs "
                    "SET status='skipped', reason=?, updated_at=? WHERE id=?",
                    (reason_brief or "no_cognitive_delta", stamp, run_id),
                )
                return {
                    "run_id": run_id,
                    "status": "skipped",
                    "reason": reason_brief or "no_cognitive_delta",
                    "candidate_atoms": len(actual_candidate_ids),
                    "selected_quotes": 0,
                }
            cid = _select_active_conversation(conn, persona_id)
            if not cid:
                conn.execute(
                    "UPDATE daily_cognition_introspect_runs "
                    "SET status='skipped', selected_quotes_json=?, reason='no_active_conversation', updated_at=? WHERE id=?",
                    (json.dumps(selected_quotes, ensure_ascii=False), stamp, run_id),
                )
                return {
                    "run_id": run_id,
                    "status": "skipped",
                    "reason": "no_active_conversation",
                    "candidate_atoms": len(actual_candidate_ids),
                    "selected_quotes": len(selected_quotes),
                }
            if not force and _is_active_conversation_busy(conn, cid, now=now):
                conn.execute(
                    "UPDATE daily_cognition_introspect_runs "
                    "SET status='deferred', selected_quotes_json=?, conversation_id=?, reason=?, updated_at=? WHERE id=?",
                    (json.dumps(selected_quotes, ensure_ascii=False), cid, reason_brief or "conversation_busy", stamp, run_id),
                )
                return {
                    "run_id": run_id,
                    "status": "deferred",
                    "reason": "conversation_busy",
                    "candidate_atoms": len(actual_candidate_ids),
                    "selected_quotes": len(selected_quotes),
                }
            conn.execute(
                "UPDATE daily_cognition_introspect_runs "
                "SET status='waking', selected_quotes_json=?, conversation_id=?, reason=?, updated_at=? WHERE id=?",
                (json.dumps(selected_quotes, ensure_ascii=False), cid, reason_brief, stamp, run_id),
            )
    finally:
        conn.close()

    try:
        turn_res = _dispatch_introspect_turn(
            settings, run_id, persona_id, cid, selected_quotes, t3_briefs,
            run_introspect_turn=run_introspect_turn,
        )
        turn_id = str((turn_res.get("turn") or {}).get("id") or "")
        conn = connect(settings.db_path)
        try:
            with tx(conn):
                conn.execute(
                    "UPDATE daily_cognition_introspect_runs SET status='completed', turn_id=?, updated_at=? WHERE id=?",
                    (turn_id or None, utcnow_iso(), run_id),
                )
        finally:
            conn.close()
        return {
            "run_id": run_id,
            "status": "completed",
            "reason": reason_brief,
            "candidate_atoms": len(actual_candidate_ids),
            "selected_quotes": len(selected_quotes),
            "conversation_id": cid,
            "turn_id": turn_id,
        }
    except Conflict:
        conn = connect(settings.db_path)
        try:
            with tx(conn):
                conn.execute(
                    "UPDATE daily_cognition_introspect_runs SET status='deferred', reason='conversation_busy', updated_at=? WHERE id=?",
                    (utcnow_iso(), run_id),
                )
        finally:
            conn.close()
        return {
            "run_id": run_id,
            "status": "deferred",
            "reason": "conversation_busy",
            "candidate_atoms": len(actual_candidate_ids),
            "selected_quotes": len(selected_quotes),
        }
    except Exception as exc:
        log.exception("夜间内省唤醒失败；run_id=%s persona_id=%s", run_id, persona_id)
        conn = connect(settings.db_path)
        try:
            with tx(conn):
                new_status, new_reason = _record_wake_failure(
                    conn, run_id, prev_attempts=0, exc=exc, now=now,
                )
        finally:
            conn.close()
        return {"run_id": run_id, "status": new_status, "reason": new_reason, "error": f"{type(exc).__name__}: {exc}"[:200]}


def record_t3_outcome(conn, run_id: str, *, operation: str, t3_id: str) -> None:
    """在内省回合调用 save_cognition 成功后，将新增/修订的 T3 ID 记入台账。"""
    if not run_id or not t3_id:
        return
    row = conn.execute(
        "SELECT created_t3_ids_json, revised_t3_ids_json FROM daily_cognition_introspect_runs WHERE id=?",
        (run_id,),
    ).fetchone()
    if row is None:
        return
    col = "created_t3_ids_json" if operation == "create" else "revised_t3_ids_json"
    ids = json.loads(row[col] or "[]")
    if t3_id not in ids:
        ids.append(t3_id)
        conn.execute(
            f"UPDATE daily_cognition_introspect_runs SET {col}=?, updated_at=? WHERE id=?",
            (json.dumps(ids, ensure_ascii=False), utcnow_iso(), run_id),
        )


def run_introspect_round(
    settings: Settings,
    *,
    persona_ids: list[str] | None = None,
    force: bool = False,
    run_introspect_turn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """巡检所有活跃人格：先恢复与补发 deferred，再按每日闸门执行新一轮初筛。"""
    bg = daily_background_settings.get(settings)
    enabled = bool(bg.get("cognition_introspect_enabled", False))
    if not force and not enabled:
        return {"enabled": False, "deferred": [], "runs": []}

    deferred_res = dispatch_deferred_runs(
        settings, force=force, run_introspect_turn=run_introspect_turn,
    )
    conn = connect(settings.db_path)
    try:
        if persona_ids is None:
            rows = conn.execute(
                "SELECT id FROM daily_personas WHERE status='active' ORDER BY created_at ASC"
            ).fetchall()
            targets = [str(r["id"]) for r in rows]
        else:
            targets = list(persona_ids)
    finally:
        conn.close()

    runs = [
        screen_and_introspect_persona(
            settings,
            pid,
            trigger_source="nightly",
            force=force,
            run_introspect_turn=run_introspect_turn,
        )
        for pid in targets
    ]
    return {"enabled": enabled, "deferred": deferred_res, "runs": runs}


def list_recent_runs(conn, persona_id: str, *, limit: int = 10) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, run_date, trigger_source, status, candidate_atom_count, selected_quotes_json, "
        "conversation_id, turn_id, created_t3_ids_json, revised_t3_ids_json, reason, error, created_at, updated_at "
        "FROM daily_cognition_introspect_runs WHERE persona_id=? ORDER BY created_at DESC LIMIT ?",
        (persona_id, limit),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        quotes = json.loads(r["selected_quotes_json"] or "[]")
        out.append({
            "id": str(r["id"]),
            "run_date": str(r["run_date"]),
            "trigger_source": str(r["trigger_source"]),
            "status": str(r["status"]),
            "candidate_atom_count": int(r["candidate_atom_count"]),
            "selected_quote_count": len(quotes),
            "conversation_id": r["conversation_id"],
            "turn_id": r["turn_id"],
            "created_t3_ids": json.loads(r["created_t3_ids_json"] or "[]"),
            "revised_t3_ids": json.loads(r["revised_t3_ids_json"] or "[]"),
            "reason": str(r["reason"] or ""),
            "error": str(r["error"] or ""),
            "created_at": str(r["created_at"]),
            "updated_at": str(r["updated_at"]),
        })
    return out
