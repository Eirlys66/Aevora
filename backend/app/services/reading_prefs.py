"""列车读书室按书阅读偏好与自定义字体管理。"""

from __future__ import annotations

import os
from contextlib import closing
from pathlib import Path
from typing import Any

from ..clock import utcnow_iso
from ..config import Settings, effective_reading_dir
from ..db import connect, tx
from ..errors import InvalidRequest, NotFound
from ..ids import new_id
from ..security import PathSecurityError, resolve_within

DEFAULT_PREF_KEY = "__default__"
MAX_FONT_BYTES = 10 * 1024 * 1024
ALLOWED_THEMES = frozenset({"follow", "ember", "parchment", "moonlight", "pine", "deep_sea", "ink_night"})
ALLOWED_COLORS = frozenset({"brass", "sage", "clay", "ink", "slate", "rose"})


def _default_prefs() -> dict[str, Any]:
    return {
        "book_id": DEFAULT_PREF_KEY,
        "theme_key": "follow",
        "layout_mode": "scroll",
        "page_columns": 1,
        "font_family": "serif",
        "custom_font_id": None,
        "custom_font_name": "",
        "font_size": 18,
        "line_height": 1.85,
        "paragraph_spacing": 14,
        "page_margin": 24,
        "brightness": 1.0,
        "user_highlight_color": "brass",
        "persona_highlight_color": "sage",
        "hide_annotations": False,
        "hide_partner_position": False,
    }


def _get_preferences_conn(conn: Any, key: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM reading_preferences WHERE book_id = ?", (key,)).fetchone()
    if row is None and key != DEFAULT_PREF_KEY:
        row = conn.execute("SELECT * FROM reading_preferences WHERE book_id = ?", (DEFAULT_PREF_KEY,)).fetchone()
    if row is None:
        return {**_default_prefs(), "book_id": key}
    d = dict(row)
    d["hide_annotations"] = bool(d["hide_annotations"])
    d["hide_partner_position"] = bool(d["hide_partner_position"])
    return d


def get_preferences(settings: Settings, book_id: str | None = None) -> dict[str, Any]:
    key = (book_id or "").strip() or DEFAULT_PREF_KEY
    with closing(connect(settings.db_path)) as conn:
        return _get_preferences_conn(conn, key)


def save_preferences(settings: Settings, book_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    key = (book_id or "").strip() or DEFAULT_PREF_KEY
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        # 在 BEGIN IMMEDIATE 写事务内读取当前偏好并按传入字段局部合并，防止并发 PUT 丢更新。
        current = _get_preferences_conn(conn, key)
        theme_key = str(payload.get("theme_key", current["theme_key"]))
        if theme_key not in ALLOWED_THEMES:
            raise InvalidRequest("主题不支持")
        layout_mode = str(payload.get("layout_mode", current["layout_mode"]))
        if layout_mode not in {"scroll", "paged"}:
            raise InvalidRequest("阅读模式不合法")
        page_columns = int(payload.get("page_columns", current["page_columns"]))
        if page_columns not in {1, 2}:
            raise InvalidRequest("页栏数仅支持 1 或 2")
        font_size = max(12, min(36, int(payload.get("font_size", current["font_size"]))))
        line_height = max(1.2, min(3.0, float(payload.get("line_height", current["line_height"]))))
        para_spacing = max(0, min(48, int(payload.get("paragraph_spacing", current["paragraph_spacing"]))))
        page_margin = max(8, min(96, int(payload.get("page_margin", current["page_margin"]))))
        brightness = max(0.45, min(1.15, float(payload.get("brightness", current["brightness"]))))
        u_color = str(payload.get("user_highlight_color", current["user_highlight_color"]))
        p_color = str(payload.get("persona_highlight_color", current["persona_highlight_color"]))
        if u_color not in ALLOWED_COLORS or p_color not in ALLOWED_COLORS:
            raise InvalidRequest("标注颜色不合法")
        font_family = str(payload.get("font_family", current["font_family"]))[:64] or "serif"
        custom_font_id = payload.get("custom_font_id", current.get("custom_font_id")) or None
        custom_font_name = str(payload.get("custom_font_name", current.get("custom_font_name", "")))[:64]
        hide_ann = int(bool(payload.get("hide_annotations", current["hide_annotations"])))
        hide_partner = int(bool(payload.get("hide_partner_position", current["hide_partner_position"])))
        conn.execute(
            """
            INSERT INTO reading_preferences
                (book_id, theme_key, layout_mode, page_columns, font_family,
                 custom_font_id, custom_font_name, font_size, line_height,
                 paragraph_spacing, page_margin, brightness,
                 user_highlight_color, persona_highlight_color,
                 hide_annotations, hide_partner_position, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(book_id) DO UPDATE SET
                theme_key=excluded.theme_key,
                layout_mode=excluded.layout_mode,
                page_columns=excluded.page_columns,
                font_family=excluded.font_family,
                custom_font_id=excluded.custom_font_id,
                custom_font_name=excluded.custom_font_name,
                font_size=excluded.font_size,
                line_height=excluded.line_height,
                paragraph_spacing=excluded.paragraph_spacing,
                page_margin=excluded.page_margin,
                brightness=excluded.brightness,
                user_highlight_color=excluded.user_highlight_color,
                persona_highlight_color=excluded.persona_highlight_color,
                hide_annotations=excluded.hide_annotations,
                hide_partner_position=excluded.hide_partner_position,
                updated_at=excluded.updated_at
            """,
            (
                key, theme_key, layout_mode, page_columns, font_family,
                custom_font_id, custom_font_name, font_size, line_height,
                para_spacing, page_margin, brightness, u_color, p_color,
                hide_ann, hide_partner, now,
            ),
        )
        return _get_preferences_conn(conn, key)


def _sniff_font(raw: bytes, filename: str) -> tuple[str, str]:
    head = raw[:4]
    if head == b"wOF2":
        return "font/woff2", ".woff2"
    if head == b"OTTO":
        return "font/otf", ".otf"
    if head in {b"\x00\x01\x00\x00", b"true", b"typ1"}:
        return "font/ttf", ".ttf"
    if head == b"wOFF":
        return "font/woff", ".woff"
    raise InvalidRequest(f"不支持的字体文件格式（{Path(filename).suffix}），仅支持 woff2/woff/ttf/otf")


def list_custom_fonts(settings: Settings) -> list[dict[str, Any]]:
    with closing(connect(settings.db_path)) as conn:
        rows = conn.execute(
            "SELECT id, name, mime_type, byte_size, created_at FROM reading_custom_fonts ORDER BY created_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]


def upload_custom_font(settings: Settings, filename: str, raw: bytes, name: str | None = None) -> dict[str, Any]:
    if not raw or len(raw) > MAX_FONT_BYTES:
        raise InvalidRequest("字体文件为空或超过 10 MiB 上限")
    mime, ext = _sniff_font(raw, filename)
    font_id = new_id("rft")
    clean_label = (name or Path(filename or "font").stem).strip()[:48] or "自定义字体"
    rel = f"fonts/{font_id}{ext}"
    reading_root = effective_reading_dir(settings)
    dest = resolve_within(reading_root, rel)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.tmp")
    with open(tmp, "wb") as fh:
        fh.write(raw)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, dest)
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        conn.execute(
            "INSERT INTO reading_custom_fonts (id, name, rel_path, mime_type, byte_size, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (font_id, clean_label, rel, mime, len(raw), now),
        )
        row = conn.execute(
            "SELECT id, name, mime_type, byte_size, created_at FROM reading_custom_fonts WHERE id = ?",
            (font_id,),
        ).fetchone()
        return dict(row)


def get_custom_font_file(settings: Settings, font_id: str) -> tuple[Path, str]:
    reading_root = effective_reading_dir(settings)
    with closing(connect(settings.db_path)) as conn:
        row = conn.execute("SELECT rel_path, mime_type FROM reading_custom_fonts WHERE id = ?", (font_id,)).fetchone()
    if row is None:
        raise NotFound("字体不存在")
    try:
        path = resolve_within(reading_root, row["rel_path"])
    except PathSecurityError as exc:
        raise NotFound("字体路径不可用") from exc
    if not path.is_file():
        raise NotFound("字体文件缺失")
    return path, str(row["mime_type"])
