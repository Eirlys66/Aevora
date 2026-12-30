"""列车读书室第三期：独立阅读整理模型、外发告知确认、交互轨迹与权威材料加载。"""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from typing import Any, Callable, Sequence
from urllib.parse import urlparse

from .. import model_profiles
from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, Forbidden, InvalidRequest, NotFound
from ..ids import new_id
from . import daily_model_io
from .reading_filter import ReadableMaterialFilter
from .reading_permissions import ReaderIdentity, assert_space_access

ORGANIZER_ROLE = "reading_processing"
VALID_ENGAGEMENT_KINDS = ("organized", "skimmed", "deep_read", "disclosure_ack")


def _safe_host(url: str) -> str:
    if not url:
        return ""
    try:
        return urlparse(url).netloc or ""
    except ValueError:
        return ""


def _read_organizer_profile(settings: Settings) -> dict[str, Any] | None:
    try:
        return model_profiles.get_chat_profile(settings, ORGANIZER_ROLE)
    except InvalidRequest:
        return None


def _is_disclosure_acked_conn(conn: sqlite3.Connection, space_id: str) -> bool:
    row = conn.execute(
        """
        SELECT 1 FROM reading_processing_records
        WHERE space_id = ? AND engagement_kind = 'disclosure_ack'
        LIMIT 1
        """,
        (space_id,),
    ).fetchone()
    return row is not None


def get_organizer_status(settings: Settings, space_id: str | None = None) -> dict[str, Any]:
    """查询阅读整理模型配置状态（绝不借用主聊天模型作为回退）。"""
    profile = _read_organizer_profile(settings)
    acked = False
    if space_id:
        with closing(connect(settings.db_path)) as conn:
            acked = _is_disclosure_acked_conn(conn, space_id)
    return {
        "role": ORGANIZER_ROLE,
        "title": model_profiles.ROLE_TITLES.get(ORGANIZER_ROLE, "阅读整理模型"),
        "configured": profile is not None,
        "model": str(profile.get("model") or "") if profile else "",
        "endpoint_host": _safe_host(str(profile.get("base_url") or "")) if profile else "",
        "disclosure_acknowledged": acked,
        "borrows_primary_model": False,
    }


def acknowledge_organizer_disclosure(
    settings: Settings,
    space_id: str,
    reader: ReaderIdentity,
) -> dict[str, Any]:
    """用户首次确认允许将已读正文发送给独立配置的阅读整理模型。"""
    if reader.kind != "user":
        raise Forbidden("只有用户可以确认阅读整理模型外发说明")
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        space = assert_space_access(conn, space_id, reader)
        ver_id = str(space.get("current_version_id") or "")
        if not ver_id:
            raise InvalidRequest("该书尚未解析出正文版本")
        if not _is_disclosure_acked_conn(conn, space_id):
            record_engagement(
                conn,
                space_id=space_id,
                book_id=str(space["book_id"]),
                version_id=ver_id,
                round_number=int(space["current_round"]),
                actor_kind="user",
                actor_id=reader.reader_id,
                engagement_kind="disclosure_ack",
                target_kind="organizer",
                target_id=ORGANIZER_ROLE,
                detail={"confirmed_at": now},
            )
    return get_organizer_status(settings, space_id)


def require_organizer_ready(
    settings: Settings,
    space_id: str,
    *,
    require_disclosure: bool = True,
    model_fn: Callable[[dict[str, Any], list[dict[str, Any]]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """确保独立阅读整理模型已配置且完成首次外发确认；绝不回退主聊天模型。"""
    if model_fn is None:
        profile = _read_organizer_profile(settings)
        if not profile:
            raise InvalidRequest(
                "尚未配置独立的阅读整理模型（reading_processing），系统不会借用主聊天模型",
                detail={"role": ORGANIZER_ROLE, "code": "organizer_not_configured"},
            )
    else:
        profile = {"_role": ORGANIZER_ROLE, "model": "mock-organizer"}
    if require_disclosure:
        with closing(connect(settings.db_path)) as conn:
            if not _is_disclosure_acked_conn(conn, space_id):
                raise Conflict(
                    "首次使用阅读整理模型前，请先确认外发说明",
                    detail={"code": "disclosure_required", "role": ORGANIZER_ROLE},
                )
    return profile


def extract_json_object(raw_text: str) -> dict[str, Any]:
    """从模型输出中容错提取 JSON 对象。"""
    text = (raw_text or "").strip()
    if not text:
        return {}
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL | re.IGNORECASE)
    candidate = fence.group(1) if fence else text
    try:
        parsed = json.loads(candidate)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(text[start : end + 1])
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def call_organizer_json(
    settings: Settings,
    profile: dict[str, Any],
    messages: list[dict[str, Any]],
    *,
    model_fn: Callable[[dict[str, Any], list[dict[str, Any]]], dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], str]:
    """在事务外调用独立阅读整理模型并解析 JSON 响应。"""
    resp = model_fn(profile, messages) if model_fn is not None else daily_model_io._request_model(profile, messages)
    raw = str((resp or {}).get("content") or "").strip()
    if not raw:
        raise InvalidRequest("阅读整理模型未返回有效内容")
    model_name = str((resp or {}).get("model") or profile.get("model") or "")
    parsed = extract_json_object(raw)
    if not parsed:
        parsed = {"summary": raw}
    return parsed, model_name


def record_engagement(
    conn: sqlite3.Connection,
    *,
    space_id: str,
    book_id: str,
    version_id: str,
    round_number: int,
    actor_kind: str,
    actor_id: str,
    engagement_kind: str,
    target_kind: str = "",
    target_id: str = "",
    chapter_index: int | None = None,
    detail: dict[str, Any] | None = None,
) -> str:
    """记录阅读加工与阅读深度轨迹：organized / skimmed / deep_read / disclosure_ack。"""
    if engagement_kind not in VALID_ENGAGEMENT_KINDS:
        raise InvalidRequest(f"未知阅读轨迹类型：{engagement_kind}")
    rid = new_id("rpr")
    conn.execute(
        """
        INSERT INTO reading_processing_records
            (id, space_id, book_id, version_id, round_number, actor_kind, actor_id,
             engagement_kind, target_kind, target_id, chapter_index, detail_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            rid,
            space_id,
            book_id,
            version_id,
            int(round_number),
            actor_kind,
            actor_id,
            engagement_kind,
            target_kind,
            target_id,
            int(chapter_index) if chapter_index is not None else None,
            json.dumps(detail or {}, ensure_ascii=False),
            utcnow_iso(),
        ),
    )
    return rid


def get_engagement_counts(conn: sqlite3.Connection, space_id: str, round_number: int | None = None) -> dict[str, int]:
    sql = (
        "SELECT engagement_kind, COUNT(*) AS cnt FROM reading_processing_records "
        "WHERE space_id = ?"
    )
    params: list[Any] = [space_id]
    if round_number is not None:
        sql += " AND round_number = ?"
        params.append(int(round_number))
    sql += " GROUP BY engagement_kind"
    out = {"organized": 0, "skimmed": 0, "deep_read": 0}
    for r in conn.execute(sql, params).fetchall():
        k = str(r["engagement_kind"])
        if k in out:
            out[k] = int(r["cnt"])
    return out


def mark_annotation_digest_stale(
    conn: sqlite3.Connection,
    space_id: str,
    *,
    chapter_index: int | None = None,
) -> None:
    """划线编辑/删除或讨论串新增回复时，把相关批注摘要标为待更新。"""
    now = utcnow_iso()
    if chapter_index is None:
        conn.execute(
            "UPDATE reading_annotation_digests SET is_stale = 1, updated_at = ? WHERE space_id = ?",
            (now, space_id),
        )
        return
    conn.execute(
        """
        UPDATE reading_annotation_digests
        SET is_stale = 1, updated_at = ?
        WHERE space_id = ? AND (scope_kind = 'space' OR chapter_index = ?)
        """,
        (now, space_id, int(chapter_index)),
    )


def load_authoritative_materials(
    conn: sqlite3.Connection,
    space_id: str,
    reader: ReaderIdentity,
    *,
    chapter_indices: Sequence[int] | None = None,
) -> dict[str, Any]:
    """P3-01: 服务端直接按空间/书籍/版本/轮次加载权威摘要材料，杜绝混入外部或私密文本。"""
    space = assert_space_access(conn, space_id, reader)
    ver_id = str(space.get("current_version_id") or "")
    book_id = str(space.get("book_id") or "")
    round_no = int(space.get("current_round") or 1)
    if not ver_id or not book_id:
        raise NotFound("该书尚未解析出正文版本")

    # 共读空间一律经 ReadableMaterialFilter 裁剪，确保防剧透及私人划线绝不外泄
    persona_id = str(space.get("persona_id") or "")
    if space.get("space_kind") == "coread" and persona_id:
        data = ReadableMaterialFilter.load_summary_materials(
            conn, space_id, persona_id, chapter_indices=chapter_indices, round_number=round_no,
        )
        return {**data, "space": space}

    # 独立私书空间（无共读人格）按所有者作用域直接查询
    if chapter_indices is not None and len(chapter_indices) == 0:
        ch_rows, p_rows = [], []
    elif chapter_indices is not None:
        idxs = [int(i) for i in chapter_indices]
        ph = ",".join("?" for _ in idxs)
        ch_rows = [
            dict(r)
            for r in conn.execute(
                f"SELECT chapter_index, book_id, version_id, title, paragraph_start, paragraph_count, char_count "
                f"FROM reading_chapters WHERE book_id = ? AND version_id = ? AND chapter_index IN ({ph}) "
                f"ORDER BY chapter_index ASC",
                [book_id, ver_id, *idxs],
            ).fetchall()
        ]
        p_rows = [
            dict(r)
            for r in conn.execute(
                f"SELECT id, book_id, version_id, chapter_index, para_index, chapter_para_index, "
                f"block_type, text, char_count, resource_id, image_alt "
                f"FROM reading_paragraphs WHERE book_id = ? AND version_id = ? AND chapter_index IN ({ph}) "
                f"ORDER BY para_index ASC",
                [book_id, ver_id, *idxs],
            ).fetchall()
        ]
    else:
        ch_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT chapter_index, book_id, version_id, title, paragraph_start, paragraph_count, char_count "
                "FROM reading_chapters WHERE book_id = ? AND version_id = ? ORDER BY chapter_index ASC",
                (book_id, ver_id),
            ).fetchall()
        ]
        p_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT id, book_id, version_id, chapter_index, para_index, chapter_para_index, "
                "block_type, text, char_count, resource_id, image_alt "
                "FROM reading_paragraphs WHERE book_id = ? AND version_id = ? ORDER BY para_index ASC",
                (book_id, ver_id),
            ).fetchall()
        ]
    hl_rows = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM reading_highlights WHERE space_id = ? AND book_id = ? AND version_id = ? "
            "AND round_number = ? AND deleted_at IS NULL ORDER BY start_para_index ASC, start_char_offset ASC",
            (space_id, book_id, ver_id, round_no),
        ).fetchall()
    ]
    ann_rows = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM reading_annotations WHERE space_id = ? AND book_id = ? "
            "AND round_number = ? AND deleted_at IS NULL ORDER BY created_at ASC",
            (space_id, book_id, round_no),
        ).fetchall()
    ]
    return {
        "space": space,
        "space_id": space_id,
        "book_id": book_id,
        "version_id": ver_id,
        "round_number": round_no,
        "chapters": ch_rows,
        "paragraphs": p_rows,
        "highlights": hl_rows,
        "annotations": ann_rows,
        "filter": None,
    }
