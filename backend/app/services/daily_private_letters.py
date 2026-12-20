"""暗房信箱（私密域）：AI 写给用户的单向私密信，可定时解锁，由用户主动拆封。

为什么单独一张表：私密正文一旦混进 ``daily_atomic_memories``，就会顺带获得
FTS、向量、四路召回、背景浮现、夜间巩固和调试面板的入口——那些链路的
可见面比"用户主动拆封"宽得多。这里只留两条受控出口：

- 用户信箱 API：列表与详情只给信封元数据，拆封动作走服务端事务；
- 模型工具：同人格、按需读取，读取**不**等于用户拆封。

状态不靠定时任务刷：``sealed`` / ``ready`` / ``opened`` 由 ``unlock_at``、
``opened_at`` 与当前时间实时算出；``status`` 是生命周期（active/archived/deleted），
两者正交。时间统一存 UTC（``Z``），只在给人看的时候转到所有者时区。
"""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from ..clock import iso_utc, to_local, utcnow, utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, InvalidRequest, NotFound
from ..ids import new_id
from . import daily_builtin_tools, memory_prompts, token_count

log = logging.getLogger(__name__)

TOOL_NAMES = frozenset({
    "write_private_letter", "update_private_letter_lock",
    "list_private_letters", "read_private_letter",
})

STATE_SEALED = "sealed"
STATE_READY = "ready"
STATE_OPENED = "opened"

STATUS_ACTIVE = "active"
STATUS_ARCHIVED = "archived"
STATUS_DELETED = "deleted"

MAX_BODY_CHARS = 8000
MAX_TITLE_CHARS = 60
LIST_DEFAULT_LIMIT = 20
LIST_MAX_LIMIT = 50
READ_DEFAULT_CHARS = 1500
READ_MAX_CHARS = 3000
#: 自动私密背景：最多几封、整块（含包装）最多多少 token。
CONTEXT_MAX_ITEMS = 3
CONTEXT_MAX_TOKENS = 600
CONTEXT_RECENT_DAYS = 3

#: 目录块的路径标记与"只有信封"的边界固定在代码里；可编辑的只是说明文案，
#: 全局提示词里对应 ``private_letter_context``，走现有的保存与两版回退。
_CONTEXT_PATH = "[暗房信箱目录]"
_CONTEXT_PROMPT = "private_letter_context"


# ─────────────────────────────────────────────────────────────
# 时间与状态
# ─────────────────────────────────────────────────────────────


def _parse_instant(value: str, *, field: str) -> datetime:
    """严格解析带时区的时刻；不带偏移的值直接拒绝，不做时区猜测。"""
    raw = str(value or "").strip()
    if not raw:
        raise InvalidRequest(f"{field}不能为空")
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise InvalidRequest(f"{field}不是可解析的时间：{raw[:40]}") from exc
    if parsed.tzinfo is None:
        raise InvalidRequest(
            f"{field}必须带时区偏移，例如 2026-11-24T09:00:00+08:00")
    return parsed.astimezone(timezone.utc)


def _stored_instant(value: str | None) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        # 库里的值由本模块写出，读不回来只可能是人工改坏；当作"没有时间"，
        # 方向上是保守的（ready 而非 sealed），不会把信永久锁住。
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def derived_state(row: Any, now: datetime | None = None) -> str:
    """展示状态：拆过就是 opened，否则看解锁时间。"""
    if str(row["opened_at"] or ""):
        return STATE_OPENED
    unlock = _stored_instant(row["unlock_at"])
    if unlock is not None and unlock > (now or utcnow()):
        return STATE_SEALED
    return STATE_READY


def _local_text(value: str | None, tz_name: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        return to_local(raw, tz_name).strftime("%Y-%m-%d %H:%M")
    except Exception:  # noqa: BLE001 —— 展示用，格式坏了不影响判断
        return raw


def envelope(row: Any, *, now: datetime | None = None, tz_name: str = "UTC") -> dict[str, Any]:
    """信封：不带正文，列表与详情共用。"""
    return {
        "letter_id": str(row["id"]),
        "title": str(row["title"] or ""),
        "status": str(row["status"]),
        "state": derived_state(row, now),
        "created_at": str(row["created_at"]),
        "unlock_at": str(row["unlock_at"] or "") or None,
        "opened_at": str(row["opened_at"] or "") or None,
        "created_local": _local_text(row["created_at"], tz_name),
        "unlock_local": _local_text(row["unlock_at"], tz_name),
        "opened_local": _local_text(row["opened_at"], tz_name),
    }


def _require_persona(conn: sqlite3.Connection, persona_id: str) -> None:
    row = conn.execute(
        "SELECT 1 FROM daily_personas WHERE id=? AND status='active'", (persona_id,),
    ).fetchone()
    if row is None:
        raise NotFound("当前人格不存在或已停用")


def _row_by_id(conn: sqlite3.Connection, persona_id: str, letter_id: str) -> Any:
    return conn.execute(
        "SELECT * FROM daily_private_letters WHERE id=? AND persona_id=?",
        (letter_id, persona_id),
    ).fetchone()


# ─────────────────────────────────────────────────────────────
# 写入
# ─────────────────────────────────────────────────────────────


def create_letter(
    settings: Settings,
    persona_id: str,
    *,
    body: str,
    title: str = "",
    unlock_at: str | None = None,
    conversation_id: str = "",
    turn_id: str = "",
    idempotency_key: str,
) -> dict[str, Any]:
    """写一封私密信。幂等键重复时返回原信，不产生第二封。"""
    text = str(body or "").strip()
    if not text:
        raise InvalidRequest("私密信正文不能为空")
    if len(text) > MAX_BODY_CHARS:
        raise InvalidRequest(f"私密信正文 {len(text)} 字超过 {MAX_BODY_CHARS} 字上限")
    title_text = str(title or "").strip()
    if len(title_text) > MAX_TITLE_CHARS:
        raise InvalidRequest(f"题签 {len(title_text)} 字超过 {MAX_TITLE_CHARS} 字上限")
    key = str(idempotency_key or "").strip()
    if not key:
        raise InvalidRequest("写入私密信缺少稳定操作标识")

    conn = connect(settings.db_path)
    try:
        _require_persona(conn, persona_id)
        # 先认已完成的同一操作，再校验新写入的时间：写信成功后断线重试时，
        # 原定解锁时间可能已经过去——那是"这封信早已写好"，不是"参数不合法"。
        existing = conn.execute(
            "SELECT * FROM daily_private_letters WHERE persona_id=? AND idempotency_key=?",
            (persona_id, key),
        ).fetchone()
        if existing is not None:
            return {**envelope(existing, tz_name=settings.owner_timezone),
                    "already_saved": True}
        unlock: str | None = None
        if unlock_at not in (None, ""):
            moment = _parse_instant(str(unlock_at), field="解锁时间")
            if moment <= utcnow():
                raise InvalidRequest("解锁时间必须晚于当前时间")
            unlock = iso_utc(moment)
        with tx(conn):
            existing = conn.execute(
                "SELECT * FROM daily_private_letters WHERE persona_id=? AND idempotency_key=?",
                (persona_id, key),
            ).fetchone()
            if existing is not None:
                return {**envelope(existing, tz_name=settings.owner_timezone),
                        "already_saved": True}
            letter_id = new_id("letter")
            stamp = utcnow_iso()
            try:
                conn.execute(
                    "INSERT INTO daily_private_letters "
                    "(id,persona_id,conversation_id,turn_id,title,body,unlock_at,opened_at,"
                    "status,idempotency_key,created_at,updated_at) "
                    "VALUES (?,?,?,?,?,?,?,NULL,'active',?,?,?)",
                    (letter_id, persona_id, conversation_id or None, turn_id or None,
                     title_text, text, unlock, key, stamp, stamp),
                )
            except sqlite3.IntegrityError:
                # 并发重试：另一个请求刚建好同一操作的信，以它为准。
                existing = conn.execute(
                    "SELECT * FROM daily_private_letters WHERE persona_id=? AND idempotency_key=?",
                    (persona_id, key),
                ).fetchone()
                if existing is None:
                    raise
                return {**envelope(existing, tz_name=settings.owner_timezone),
                        "already_saved": True}
            row = _row_by_id(conn, persona_id, letter_id)
    finally:
        conn.close()
    return {**envelope(row, tz_name=settings.owner_timezone), "already_saved": False}


def update_lock(
    settings: Settings,
    persona_id: str,
    letter_id: str,
    *,
    unlock_now: bool = False,
    unlock_at: str | None = None,
) -> dict[str, Any]:
    """改解锁时间：提前（清空）或改期。只允许同人格、active、未拆封。"""
    has_now = bool(unlock_now)
    has_at = unlock_at not in (None, "")
    if has_now == has_at:
        raise InvalidRequest("unlock_now 与 unlock_at 必须二选一")
    moment = None
    if has_at:
        moment = _parse_instant(str(unlock_at), field="解锁时间")
        if moment <= utcnow():
            raise InvalidRequest("解锁时间必须晚于当前时间")
    target = None if has_now else iso_utc(moment)

    conn = connect(settings.db_path)
    try:
        with tx(conn):
            row = _row_by_id(conn, persona_id, letter_id)
            if row is None or str(row["status"]) == STATUS_DELETED:
                raise NotFound("当前人格下没有这封信")
            if str(row["status"]) != STATUS_ACTIVE:
                raise Conflict("已归档的信不能改解锁时间")
            if str(row["opened_at"] or ""):
                raise Conflict("这封信已经被拆开，不能再上锁或改期")
            stamp = utcnow_iso()
            cursor = conn.execute(
                "UPDATE daily_private_letters SET unlock_at=?,updated_at=? "
                "WHERE id=? AND status='active' AND opened_at IS NULL",
                (target, stamp, letter_id),
            )
            if cursor.rowcount == 0:
                # 事务内复核失败：并发拆封先提交，改锁让位。
                raise Conflict("信件状态已变化；请重新读取后再试")
            row = _row_by_id(conn, persona_id, letter_id)
    finally:
        conn.close()
    return envelope(row, tz_name=settings.owner_timezone)


def open_letter(settings: Settings, persona_id: str, letter_id: str) -> dict[str, Any]:
    """用户拆封：一个短事务内核对状态、到点与首次拆封时间。"""
    now = utcnow()
    stamp = iso_utc(now)
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            row = _row_by_id(conn, persona_id, letter_id)
            if row is None or str(row["status"]) != STATUS_ACTIVE:
                raise NotFound("当前人格下没有这封可拆的信")
            if str(row["opened_at"] or ""):
                return {**envelope(row, now=now, tz_name=settings.owner_timezone),
                        "body": str(row["body"]), "already_opened": True}
            unlock = _stored_instant(row["unlock_at"])
            if unlock is not None and unlock > now:
                raise Conflict("这封信还没到显影时间")
            cursor = conn.execute(
                "UPDATE daily_private_letters SET opened_at=?,updated_at=? "
                "WHERE id=? AND opened_at IS NULL",
                (stamp, stamp, letter_id),
            )
            if cursor.rowcount == 0:
                # 并发拆封：先提交者定的时间就是首次拆封时间。
                row = _row_by_id(conn, persona_id, letter_id)
                if row is None or str(row["status"]) != STATUS_ACTIVE:
                    raise NotFound("当前人格下没有这封可拆的信")
                return {**envelope(row, now=now, tz_name=settings.owner_timezone),
                        "body": str(row["body"]), "already_opened": True}
            row = _row_by_id(conn, persona_id, letter_id)
    finally:
        conn.close()
    return {**envelope(row, now=now, tz_name=settings.owner_timezone),
            "body": str(row["body"]), "already_opened": False}


def _set_status(
    settings: Settings, persona_id: str, letter_id: str, status: str,
) -> dict[str, Any]:
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            row = _row_by_id(conn, persona_id, letter_id)
            if row is None:
                raise NotFound("当前人格下没有这封信")
            current = str(row["status"])
            if current == status:
                # 幂等：重复归档/删除返回当前状态，不报错。
                return {**envelope(row, tz_name=settings.owner_timezone), "already_saved": True}
            if current == STATUS_DELETED:
                # 已删除的信不因再次操作复活或报错。
                return {**envelope(row, tz_name=settings.owner_timezone), "already_saved": True}
            conn.execute(
                "UPDATE daily_private_letters SET status=?,updated_at=? "
                "WHERE id=? AND status=?",
                (status, utcnow_iso(), letter_id, current),
            )
            row = _row_by_id(conn, persona_id, letter_id)
    finally:
        conn.close()
    return {**envelope(row, tz_name=settings.owner_timezone), "already_saved": False}


def archive_letter(settings: Settings, persona_id: str, letter_id: str) -> dict[str, Any]:
    """归档：退出默认信箱、角标与自动背景；解锁与拆封时间原样保留。"""
    return _set_status(settings, persona_id, letter_id, STATUS_ARCHIVED)


def delete_letter(settings: Settings, persona_id: str, letter_id: str) -> dict[str, Any]:
    """删除：保留行与时间戳但不再可读；聊天里的历史记录不受影响。"""
    return _set_status(settings, persona_id, letter_id, STATUS_DELETED)


# ─────────────────────────────────────────────────────────────
# 读取
# ─────────────────────────────────────────────────────────────


def _ready_count(conn: sqlite3.Connection, persona_id: str, now: datetime) -> int:
    return int(conn.execute(
        "SELECT COUNT(*) FROM daily_private_letters "
        "WHERE persona_id=? AND status='active' AND opened_at IS NULL "
        "AND (unlock_at IS NULL OR unlock_at='' OR unlock_at<=?)",
        (persona_id, iso_utc(now)),
    ).fetchone()[0])


def list_letters(
    settings: Settings,
    persona_id: str,
    *,
    limit: int = LIST_DEFAULT_LIMIT,
    offset: int = 0,
    include_archived: bool = False,
) -> dict[str, Any]:
    """目录：默认只含有效信；归档信必须显式索取，且标明生命周期状态。"""
    if type(limit) is not int or not 1 <= limit <= LIST_MAX_LIMIT:
        raise InvalidRequest(f"列表条数必须在 1～{LIST_MAX_LIMIT} 之间")
    if type(offset) is not int or offset < 0:
        raise InvalidRequest("列表偏移必须是非负整数")
    statuses = (STATUS_ACTIVE, STATUS_ARCHIVED) if include_archived else (STATUS_ACTIVE,)
    marks = ",".join("?" for _ in statuses)
    now = utcnow()
    conn = connect(settings.db_path)
    try:
        _require_persona(conn, persona_id)
        total = int(conn.execute(
            f"SELECT COUNT(*) FROM daily_private_letters "
            f"WHERE persona_id=? AND status IN ({marks})",
            (persona_id, *statuses),
        ).fetchone()[0])
        rows = conn.execute(
            f"SELECT * FROM daily_private_letters WHERE persona_id=? AND status IN ({marks}) "
            f"ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
            (persona_id, *statuses, limit, offset),
        ).fetchall()
        ready = _ready_count(conn, persona_id, now)
    finally:
        conn.close()
    return {
        "letters": [envelope(row, now=now, tz_name=settings.owner_timezone) for row in rows],
        "offset": offset,
        "limit": limit,
        "total": total,
        "has_more": offset + len(rows) < total,
        "ready_count": ready,
    }


def read_letter(
    settings: Settings,
    persona_id: str,
    letter_id: str,
    *,
    offset_chars: int = 0,
    limit_chars: int = READ_DEFAULT_CHARS,
) -> dict[str, Any]:
    """按段读取正文。删除信不可读（归档信可读）；读取不改 opened_at。"""
    if type(offset_chars) is not int or offset_chars < 0:
        raise InvalidRequest("读取偏移必须是非负整数")
    if type(limit_chars) is not int or not 1 <= limit_chars <= READ_MAX_CHARS:
        raise InvalidRequest(f"单次读取字符数必须在 1～{READ_MAX_CHARS} 之间")
    conn = connect(settings.db_path)
    try:
        row = _row_by_id(conn, persona_id, letter_id)
    finally:
        conn.close()
    if row is None or str(row["status"]) == STATUS_DELETED:
        raise NotFound("当前人格下没有这封可读取的信")
    body = str(row["body"])
    total = len(body)
    if offset_chars >= total and total > 0:
        raise InvalidRequest("读取偏移超出正文长度")
    chunk = body[offset_chars: offset_chars + limit_chars]
    now = utcnow()
    return {
        **envelope(row, now=now, tz_name=settings.owner_timezone),
        "content": chunk,
        "offset_chars": offset_chars,
        "total_chars": total,
        "has_more": offset_chars + len(chunk) < total,
    }


def get_letter(settings: Settings, persona_id: str, letter_id: str) -> dict[str, Any]:
    """单封详情：只有已拆封的有效信才带正文。"""
    conn = connect(settings.db_path)
    try:
        row = _row_by_id(conn, persona_id, letter_id)
    finally:
        conn.close()
    if row is None or str(row["status"]) != STATUS_ACTIVE:
        raise NotFound("当前人格下没有这封信")
    now = utcnow()
    state = derived_state(row, now)
    payload = {**envelope(row, now=now, tz_name=settings.owner_timezone)}
    if state == STATE_OPENED:
        payload["body"] = str(row["body"])
    return payload


def ready_count(settings: Settings, persona_id: str) -> int:
    conn = connect(settings.db_path)
    try:
        _require_persona(conn, persona_id)
        return _ready_count(conn, persona_id, utcnow())
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────
# 自动私密背景（只有信封元数据）
# ─────────────────────────────────────────────────────────────


def _context_line(row: Any, now: datetime, tz_name: str) -> str:
    parts = [str(row["id"])]
    title = str(row["title"] or "").strip()
    if title:
        parts.append("题签「" + title.replace("\n", " ")[:MAX_TITLE_CHARS] + "」")
    parts.append("写于 " + _local_text(row["created_at"], tz_name))
    state = derived_state(row, now)
    if state == STATE_OPENED:
        parts.append("已于 " + _local_text(row["opened_at"], tz_name) + " 拆封")
    elif state == STATE_SEALED:
        parts.append("对方还没拆封，将于 " + _local_text(row["unlock_at"], tz_name) + " 显影")
    else:
        parts.append("对方还没拆封，现在可以拆")
    return "｜".join(parts)


def _header_text(body: str) -> str:
    return _CONTEXT_PATH + "\n" + body + "\n"


def prompt_budget_warning(body: str) -> str | None:
    """保存时只检查已知说明（含固定约束）；信封能否装下在回合中实算。"""
    rendered = memory_prompts.Snapshot(_CONTEXT_PROMPT, body, "").render().strip()
    used = token_count.estimate_tokens(_header_text(rendered))
    if used < CONTEXT_MAX_TOKENS:
        return None
    return (
        f"这段说明（含固定约束）约 {used} tokens，已占满目录预算 "
        f"{CONTEXT_MAX_TOKENS} tokens，无法再放入信封。"
        "保存后不会替换为默认说明；装不下信封的回合会跳过自动目录并记录原因，"
        "聊天及信箱查看不受影响。请缩短说明以恢复自动目录。"
    )


def build_context_block(
    settings: Settings, persona_id: str, *, max_tokens: int = CONTEXT_MAX_TOKENS,
) -> str:
    """私密元数据块：只查 active、只给信封，最多 3 封，整块含包装 ≤600 tokens。

    始终使用当前提示词，超预算只减少信封；一封也放不下就跳过本轮目录并记录
    原因，不替换文案、不打断聊天。信封按整条退出，不截半句或丢失状态字段。
    """
    now = utcnow()
    since = iso_utc(now - timedelta(days=CONTEXT_RECENT_DAYS))
    conn = connect(settings.db_path)
    try:
        # 先按资格筛、再限条数。反过来（取最新 N 封再挑）会让一封更早的未拆封
        # 信被一堆新的已读信挤出目录，看起来像"没有信"。
        unopened = conn.execute(
            "SELECT * FROM daily_private_letters WHERE persona_id=? AND status='active' "
            "AND (opened_at IS NULL OR opened_at='') "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            (persona_id, CONTEXT_MAX_ITEMS),
        ).fetchall()
        room = CONTEXT_MAX_ITEMS - len(unopened)
        recently_opened = conn.execute(
            "SELECT * FROM daily_private_letters WHERE persona_id=? AND status='active' "
            "AND opened_at IS NOT NULL AND opened_at<>'' AND opened_at>=? "
            "ORDER BY opened_at DESC, id DESC LIMIT ?",
            (persona_id, since, room),
        ).fetchall() if room > 0 else []
    finally:
        conn.close()
    picked = (list(unopened) + list(recently_opened))[:CONTEXT_MAX_ITEMS]
    if not picked:
        return ""
    try:
        snapshot = memory_prompts.load(settings, _CONTEXT_PROMPT)
    except Exception as exc:  # noqa: BLE001 —— 辅助目录读取失败不阻断聊天
        log.warning("private_letter_context_skipped reason=prompt_unavailable error_type=%s",
                    type(exc).__name__)
        return ""
    header = _header_text(snapshot.render().strip())
    tz_name = settings.owner_timezone
    lines: list[str] = []
    for row in picked:
        line = f"{len(lines) + 1}. {_context_line(row, now, tz_name)}"
        if token_count.estimate_tokens(header + "\n".join(lines + [line])) > max_tokens:
            continue  # 这一封装不下，后面更短的信封仍可尝试。
        lines.append(line)
    if len(lines) < len(picked):
        # 只记录原因与计数，不把提示词、题签或信件正文写入日志。
        log.warning(
            "private_letter_context_budget reason=%s candidates=%s injected=%s "
            "budget=%s header_tokens=%s prompt_revision=%s",
            "no_envelope_fits" if not lines else "fewer_envelopes",
            len(picked), len(lines), max_tokens,
            token_count.estimate_tokens(header), snapshot.revision,
        )
    return header + "\n".join(lines) if lines else ""


# ─────────────────────────────────────────────────────────────
# 历史回放折叠（只影响模型上下文）
# ─────────────────────────────────────────────────────────────


def letter_id_of_result(content: str) -> str | None:
    """从工具结果里取信件 ID（三种读写工具的回执都带 letter_id）。"""
    try:
        payload = json.loads(content)
    except (TypeError, ValueError):
        return None
    result = payload.get("result") if isinstance(payload, dict) else None
    if not isinstance(result, dict):
        return None
    value = result.get("letter_id")
    return str(value) if isinstance(value, str) and value else None


def status_map(settings: Settings, persona_id: str, letter_ids: set[str]) -> dict[str, dict]:
    """按 ID 取当前状态（含已删除），供历史折叠判断正文还能不能重放。"""
    ids = [value for value in letter_ids if value]
    if not ids:
        return {}
    marks = ",".join("?" for _ in ids)
    conn = connect(settings.db_path)
    try:
        rows = conn.execute(
            f"SELECT * FROM daily_private_letters WHERE persona_id=? AND id IN ({marks})",
            (persona_id, *ids),
        ).fetchall()
    finally:
        conn.close()
    return {str(row["id"]): envelope(row, tz_name=settings.owner_timezone) for row in rows}


def private_tool_of(name: str, arguments: str) -> str:
    """这次调用真正落在哪个私密工具上；不是私密工具返回空串。

    模型可以直呼 ``write_private_letter``，也可以经由常驻的
    ``call_internal_tool`` 包装调用。durable transcript 保留的是**包装名与
    嵌套参数**（执行时只改写派发身份，不改落库记录），所以折叠必须按内层
    真实工具判断，否则正文会从 ``arguments.body`` 原样回放。
    """
    if name in TOOL_NAMES:
        return name
    if name != daily_builtin_tools.CALL_TOOL:
        return ""
    try:
        payload = json.loads(arguments)
    except (TypeError, ValueError):
        return ""
    inner = payload.get("tool_name") if isinstance(payload, dict) else None
    return inner if isinstance(inner, str) and inner in TOOL_NAMES else ""


def fold_call_arguments(name: str, arguments: str, *, letter_id: str | None) -> str:
    """写信参数的正文不回放；其余三个工具的参数只有 ID 与时间，原样保留。

    包装调用保持包装形态，只替换内层 ``arguments``：模型看到的仍是同一次
    ``call_internal_tool``，只是正文换成了引用。
    """
    inner = private_tool_of(name, arguments)
    if inner != "write_private_letter":
        return arguments
    folded = {
        "letter_id": letter_id,
        "note": "写信参数已折叠：正文不再随历史回放；需要时用 read_private_letter 按 ID 读取。",
    }
    if inner == name:
        return json.dumps(folded, ensure_ascii=False, separators=(",", ":"))
    return json.dumps({"tool_name": inner, "arguments": folded},
                      ensure_ascii=False, separators=(",", ":"))


def fold_result(name: str, content: str, *, letter: dict | None) -> str:
    """私密读取的正文不回放；信已删除时连正文带标题一起停供。"""
    if name != "read_private_letter":
        return content
    if letter is None or str(letter.get("status")) == STATUS_DELETED:
        folded = {
            "removed": True,
            "note": "这封信已删除，正文不再提供。",
        }
    else:
        folded = {
            "letter_id": letter["letter_id"],
            "title": letter.get("title") or "",
            "state": letter.get("state"),
            "note": "历史读取的正文已折叠；需要时用 read_private_letter 重新读取。",
        }
    return json.dumps({"ok": True, "result": folded}, ensure_ascii=False, separators=(",", ":"))


# ─────────────────────────────────────────────────────────────
# 模型工具
# ─────────────────────────────────────────────────────────────


def _require_text(args: dict[str, Any], key: str) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise InvalidRequest(f"{key} 必须是非空字符串")
    return value


def execute_tool(
    settings: Settings,
    persona_id: str,
    name: str,
    args: dict[str, Any],
    *,
    conversation_id: str = "",
    turn_id: str = "",
) -> dict[str, Any]:
    """模型工具入口。身份、来源会话与回合一律由执行上下文给出。"""
    if name == "write_private_letter":
        body = _require_text(args, "body")
        title = args.get("title")
        if title is not None and not isinstance(title, str):
            raise InvalidRequest("title 必须是字符串")
        unlock = args.get("unlock_at")
        if unlock is not None and not isinstance(unlock, str):
            raise InvalidRequest("unlock_at 必须是带时区的时间字符串")
        # 幂等身份：同一回合、同一份正文 = 同一次操作。跨回合写同样的正文是
        # 合法的另一封信，所以不把正文哈希做成全局唯一约束。
        key = "letter:" + hashlib.sha256(
            f"{turn_id}:{hashlib.sha256(body.strip().encode('utf-8')).hexdigest()}".encode("utf-8")
        ).hexdigest()
        return create_letter(
            settings, persona_id, body=body, title=title or "", unlock_at=unlock,
            conversation_id=conversation_id, turn_id=turn_id, idempotency_key=key,
        )
    if name == "update_private_letter_lock":
        letter_id = _require_text(args, "letter_id")
        unlock_now = args.get("unlock_now")
        if unlock_now is not None and not isinstance(unlock_now, bool):
            raise InvalidRequest("unlock_now 必须是布尔值")
        unlock_at = args.get("unlock_at")
        if unlock_at is not None and not isinstance(unlock_at, str):
            raise InvalidRequest("unlock_at 必须是带时区的时间字符串")
        return update_lock(
            settings, persona_id, letter_id,
            unlock_now=bool(unlock_now), unlock_at=unlock_at,
        )
    if name == "list_private_letters":
        limit = args.get("limit", 10)
        offset = args.get("offset", 0)
        include_archived = args.get("include_archived", False)
        if type(limit) is not int or not 1 <= limit <= LIST_MAX_LIMIT:
            raise InvalidRequest(f"limit 必须在 1～{LIST_MAX_LIMIT} 之间")
        if type(offset) is not int or offset < 0:
            raise InvalidRequest("offset 必须是非负整数")
        if not isinstance(include_archived, bool):
            raise InvalidRequest("include_archived 必须是布尔值")
        return list_letters(
            settings, persona_id, limit=limit, offset=offset,
            include_archived=include_archived,
        )
    if name == "read_private_letter":
        letter_id = _require_text(args, "letter_id")
        offset_chars = args.get("offset_chars", 0)
        limit_chars = args.get("limit_chars", READ_DEFAULT_CHARS)
        return read_letter(
            settings, persona_id, letter_id,
            offset_chars=offset_chars if type(offset_chars) is int else 0,
            limit_chars=limit_chars if type(limit_chars) is int else READ_DEFAULT_CHARS,
        )
    raise InvalidRequest("不是暗房信箱工具")
