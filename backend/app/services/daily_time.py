"""Stable message timestamps for daily chat payloads, without rewriting source text."""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def _parse(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def message_time(conn, settings, item, current_turn_id):
    stamp = _parse(item.get("created_at"))
    if stamp is None:
        return ""
    name = getattr(settings, "owner_timezone", "UTC") or "UTC"
    try:
        zone = ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        name, zone = "UTC", timezone.utc
    local = stamp.astimezone(zone)
    current = item["turn_id"] == current_turn_id and item["kind"] == "user"
    label = "本轮发送时间" if current else "发送时间"
    lines = ["［时间信息｜系统附加］", f"{label}：{local.isoformat(sep=' ', timespec='seconds')}", f"用户时区：{name}"]
    if current:
        previous = conn.execute(
            "SELECT s.created_at FROM daily_source_messages s JOIN daily_turns t ON t.id=s.turn_id "
            "WHERE t.conversation_id=(SELECT conversation_id FROM daily_turns WHERE id=?) "
            "AND t.seq < (SELECT seq FROM daily_turns WHERE id=?) ORDER BY t.seq DESC LIMIT 1",
            (current_turn_id, current_turn_id),
        ).fetchone()
        before = _parse(previous["created_at"]) if previous else None
        if before is not None and before <= stamp:
            seconds = int((stamp - before).total_seconds())
            days, rem = divmod(seconds, 86400)
            hours, rem = divmod(rem, 3600)
            minutes = rem // 60
            elapsed = f"约 {days} 天 {hours} 小时 {minutes} 分钟" if days else f"约 {hours} 小时 {minutes} 分钟" if hours else f"约 {minutes} 分钟" if minutes else "不足 1 分钟"
            lines.append(f"距上次用户消息：{elapsed}")
    lines.append("［时间信息结束］")
    return "\n".join(lines)
