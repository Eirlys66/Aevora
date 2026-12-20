"""Stable message timestamps for daily chat payloads, without rewriting source text."""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from xml.etree.ElementTree import Element, tostring


def _parse(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def local_message_time(value, timezone_name):
    """Return a source timestamp in the owner's timezone; never use extraction time."""
    name = timezone_name or "UTC"
    try:
        zone = ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        name, zone = "UTC", timezone.utc
    stamp = _parse(value)
    return name, stamp.astimezone(zone).isoformat(timespec='seconds') if stamp else None


def message_time(conn, settings, item, current_turn_id):
    stamp = _parse(item.get("created_at"))
    if stamp is None:
        return ""
    name, local = local_message_time(item.get("created_at"), getattr(settings, "owner_timezone", "UTC"))
    attrs = {'source': 'system', 'next_message_role': item['kind'],
             'sent_at': local, 'timezone': name}
    if item['kind'] == 'user':
        previous = conn.execute(
            "SELECT s.created_at FROM daily_visible_inputs s JOIN daily_turns t ON t.id=s.turn_id "
            "WHERE t.conversation_id=(SELECT conversation_id FROM daily_turns WHERE id=?) "
            "AND t.seq < (SELECT seq FROM daily_turns WHERE id=?) ORDER BY t.seq DESC LIMIT 1",
            (item['turn_id'], item['turn_id']),
        ).fetchone()
        before = _parse(previous["created_at"]) if previous else None
        if before is not None and before <= stamp:
            attrs['since_previous_user_seconds'] = str(int((stamp - before).total_seconds()))
    # This is always a separate system message. No current/historical label that
    # rewrites old payloads on the next turn, and no timestamp added to raw text.
    return tostring(Element('message_time', attrs), encoding='unicode')
