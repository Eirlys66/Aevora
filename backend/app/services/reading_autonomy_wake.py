"""列车读书室第四期 B：自然唤醒接入与人格阅读意愿（完全自愿，无强制打卡）。"""

from __future__ import annotations

import json
from contextlib import closing
from datetime import datetime
from typing import Any

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import InvalidRequest
from .reading_autonomy_policy import get_quota_status
from .reading_permissions import assert_space_access, persona_reader

VALID_WILLINGNESS_STATES = frozenset({"active", "paused_by_persona", "shelved_by_persona"})
_STATE_LABELS = {
    "active": "在读",
    "paused_by_persona": "暂搁",
    "shelved_by_persona": "搁置",
}


def resolve_turn_autonomy_context(settings: Settings, turn_id: str) -> dict[str, Any] | None:
    """从 daily_turns.wake_meta_json 判断当前工具调用是否属于自然/预约自主唤醒回合。"""
    if not turn_id:
        return None
    with closing(connect(settings.db_path)) as conn:
        row = conn.execute("SELECT wake_meta_json FROM daily_turns WHERE id = ?", (turn_id,)).fetchone()
    if row is None or not row["wake_meta_json"]:
        return None
    try:
        meta = json.loads(str(row["wake_meta_json"]))
    except (TypeError, ValueError):
        return None
    if not isinstance(meta, dict):
        return None
    source = str(meta.get("source") or "").strip()
    if source not in ("natural", "scheduled"):
        return None
    return {
        "is_autonomous_wake": True,
        "source": source,
        "session_key": f"turn:{turn_id}",
    }


def build_reading_wake_context(settings: Settings, persona_id: str, *, now: datetime | None = None) -> str:
    """为现有自然/预约唤醒装配零压力的读书室可选上下文；未开启或无自由阅读书目时返回空串。"""
    status = get_quota_status(settings, persona_id, now=now)
    policy = status["policy"]
    free_books = [s for s in status["eligible_spaces"] if s["free_reading_enabled"]]
    if not policy["enabled"]:
        return ""
    if status["door"]["is_locked"]:
        return "【列车读书室】当前处于关门暂停状态，暂不阅读（已有阅读念头或待办可继续保留）。"
    reason = status["block_reason"]
    if reason != "ok":
        return f"【列车读书室】本次自主阅读暂不可用（原因：{reason}），无需读取，可保留念头待下次再看。"
    if not free_books:
        return (
            "【沿途书店（完全可选）】目前书架上暂未开启自由阅读的书；"
            "若此刻恰好有兴趣，也可自由联网寻书、逛沿途书店或看看心愿书单，"
            "也可以完全不去（输出 [NO_ACTION]）。"
        )

    shelved_count = 0
    with closing(connect(settings.db_path)) as conn:
        pending = dict(conn.execute(
            "SELECT space_id, COUNT(*) FROM reading_annotations WHERE pending_for_persona_id=? "
            "AND reply_state='pending_partner' AND deleted_at IS NULL "
            "AND space_id IN (SELECT value FROM json_each(?)) GROUP BY space_id",
            (persona_id, json.dumps([b["space_id"] for b in free_books])),
        ))
        selected = []
        for b in free_books:
            pending_cnt = pending.get(b["space_id"], 0)
            if str(b.get("persona_reading_state") or "active") == "shelved_by_persona" and pending_cnt == 0:
                shelved_count += 1
                continue
            if len(selected) < 5:
                selected.append((b, pending_cnt))
        waiting = {row[0] for row in conn.execute(
            "SELECT DISTINCT space_id FROM reading_bookmarks WHERE kind='wait' "
            "AND status IN ('active','partner_arrived','both_arrived') "
            "AND space_id IN (SELECT value FROM json_each(?))",
            (json.dumps([b["space_id"] for b, _ in selected]),),
        )}
        active_entries = [(b, count, b["space_id"] in waiting) for b, count in selected]
    if not active_entries:
        return ""

    u = status["usage_today"]
    lines = ["【列车读书室（完全可选）】"]
    rem_sess = max(0, int(u["daily_session_limit"]) - int(u["sessions_used"]))
    near_cap_chars = max(2000, int(int(u["daily_char_limit"]) * 0.2))
    if rem_sess <= 1 or int(u["remaining_chars"]) <= near_cap_chars:
        lines.append(f"轻提示：今日阅读额度已接近上限（余 {rem_sess} 次 / {u['remaining_chars']} 正文字，非完成指标）。")
    for b, pending_cnt, has_wait in active_entries:
        w_label = _STATE_LABELS.get(str(b.get("persona_reading_state") or "active"), "在读")
        tags = [w_label]
        if pending_cnt > 0:
            tags.append(f"有 {pending_cnt} 条待看留言")
        if has_wait:
            tags.append("存在等待书签")
        lines.append(f"- 《{b['title']}》（space_id={b['space_id']}，{' · '.join(tags)}）")
    if shelved_count > 0:
        lines.append(f"（另有 {shelved_count} 本你已搁置的书，除非有新留言否则不再重复提醒。）")
    if policy.get("allow_daily_mention", True):
        lines.append("分享提示：若读完有想分享的感受，也可自然地在日常对话里提起（无需刻意汇报）。")
        with closing(connect(settings.db_path)) as c_done:
            done_cnt = c_done.execute(
                "SELECT COUNT(DISTINCT s.id) FROM reading_spaces s "
                "WHERE s.persona_id = ? AND s.status = 'active' "
                "AND EXISTS (SELECT 1 FROM reading_completion_records r1 WHERE r1.space_id=s.id AND r1.round_number=s.current_round AND r1.reader_kind='user') "
                "AND EXISTS (SELECT 1 FROM reading_completion_records r2 WHERE r2.space_id=s.id AND r2.round_number=s.current_round AND r2.reader_kind='persona')",
                (persona_id,),
            ).fetchone()[0]
        if done_cnt:
            lines.append(f"共读联动：你们已有 {int(done_cnt)} 本共同读完的书，若聊到相关话题可自然提起「我们读过的书」。")
    else:
        lines.append("分享提示：主人当前关闭了「日常聊天主动提及」，本次自主阅读的进展与感想请留在读书室内，不要主动在日常对话里提起。")
    lines.append(
        "提示：阅读属于自主生活的一部分。你可以按此刻意愿读一读、只看看新留言、"
        "用 reading_set_willingness 暂搁/搁置、按兴趣联网找书/逛沿途书店/看看心愿书单、记个念头或待办，也可以完全不读（输出 [NO_ACTION]）；"
        "不要求每次打开书都留批注或手记。"
    )
    return "\n".join(lines)


def set_persona_willingness(
    settings: Settings,
    space_id: str,
    persona_id: str,
    state: str,
) -> dict[str, Any]:
    clean = str(state or "").strip()
    if clean not in VALID_WILLINGNESS_STATES:
        raise InvalidRequest("阅读意愿状态仅支持 active / paused_by_persona / shelved_by_persona")
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        assert_space_access(conn, space_id, persona_reader(persona_id))
        conn.execute(
            "UPDATE reading_spaces SET persona_reading_state = ?, updated_at = ? WHERE id = ?",
            (clean, now, space_id),
        )
    return {"space_id": space_id, "persona_reading_state": clean}
