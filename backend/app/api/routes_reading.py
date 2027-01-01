"""列车读书室 HTTP API 路由（一期：安静阅读）。"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Body, Depends, File, Form, Query, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from ..config import Settings
from ..errors import InvalidRequest
from ..services import reading_bookshop, reading_highlights, reading_import, reading_library, reading_parser, reading_permissions, reading_prefs, reading_reader, reading_spaces
from ..services.reading_permissions import owner_reader, persona_reader
from .deps import settings_dep

router = APIRouter(prefix="/reading", tags=["reading"])

_SECURE_HEADERS = {
    "Cache-Control": "private, max-age=300",
    "X-Content-Type-Options": "nosniff",
}


class BookMetaPatch(BaseModel):
    title: str | None = None
    author: str | None = None
    category: str | None = None
    description: str | None = None
    tags: list[str] | None = None
    owner_status: str | None = None


class ReparseRequest(BaseModel):
    encoding: str | None = None
    chapter_pattern: str | None = None


class DeleteBookRequest(BaseModel):
    confirm: bool = False


class InviteSpaceRequest(BaseModel):
    persona_id: str
    boundary_mode: str = "accompany"
    allow_ahead: bool = False
    free_reading_enabled: bool = False


class SpacePatch(BaseModel):
    status: str | None = None
    persona_access_allowed: bool | None = None
    boundary_mode: str | None = None
    allow_ahead: bool | None = None
    free_reading_enabled: bool | None = None
    allow_auto_note: bool | None = None
    allow_auto_reply: bool | None = None
    reading_status: str | None = None


class RecommendationCreate(BaseModel):
    title: str
    author: str = ""
    reason: str = ""
    book_id: str | None = None
    to_kind: str = "persona"
    to_id: str


class RecommendationPatch(BaseModel):
    status: str


class ProgressUpdate(BaseModel):
    chapter_index: int = Field(ge=0)
    para_index: int = Field(ge=0)
    char_offset: int = Field(default=0, ge=0)
    read_start_para: int | None = Field(default=None, ge=0)
    read_end_para: int | None = Field(default=None, ge=0)
    read_ranges: list[list[int]] | None = None
    read_spans: list[list[int]] | None = None
    mark_read: bool = False
    expected_revision: int | None = None


class HighlightCreate(BaseModel):
    style: str = "highlight"
    color_key: str = "brass"
    is_excerpt: bool = False
    visibility: str = "space"
    start_para_index: int = Field(ge=0)
    start_char_offset: int = Field(ge=0)
    end_para_index: int = Field(ge=0)
    end_char_offset: int = Field(ge=0)
    note_text: str = ""
    idempotency_key: str | None = None


class HighlightPatch(BaseModel):
    style: str | None = None
    color_key: str | None = None
    visibility: str | None = None
    is_excerpt: bool | None = None
    note_text: str | None = None


class HighlightRelocate(BaseModel):
    start_para_index: int = Field(ge=0)
    start_char_offset: int = Field(ge=0)
    end_para_index: int = Field(ge=0)
    end_char_offset: int = Field(ge=0)


class PreferencesPatch(BaseModel):
    theme_key: str | None = None
    layout_mode: str | None = None
    page_columns: int | None = None
    font_family: str | None = None
    custom_font_id: str | None = None
    custom_font_name: str | None = None
    font_size: int | None = None
    line_height: float | None = None
    paragraph_spacing: int | None = None
    page_margin: int | None = None
    brightness: float | None = None
    user_highlight_color: str | None = None
    persona_highlight_color: str | None = None
    hide_annotations: bool | None = None
    hide_partner_position: bool | None = None


def _reader_from_query(settings: Settings, persona_id: str | None = None):
    if persona_id:
        return persona_reader(persona_id)
    return owner_reader(settings.owner_id)


@router.get("/home")
def reading_home(persona_id: str | None = Query(None), settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return reading_library.get_home_summary(settings, persona_id=persona_id)


@router.get("/bookshop")
def bookshop(persona_id: str, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return reading_bookshop.overview(settings, persona_id)


@router.get("/books")
def list_books(
    scope: str = Query("all"),
    persona_id: str | None = Query(None),
    status: str | None = Query(None),
    q: str | None = Query(None),
    category: str | None = Query(None),
    tag: str | None = Query(None),
    settings: Settings = Depends(settings_dep),
) -> dict[str, Any]:
    return {"books": reading_library.list_books(settings, scope=scope, persona_id=persona_id, status=status, q=q, category=category, tag=tag)}


@router.post("/books/preview-txt")
async def preview_txt(
    file: UploadFile = File(...),
    encoding: str | None = Form(None),
    chapter_pattern: str | None = Form(None),
) -> dict[str, Any]:
    raw = await file.read(reading_library.MAX_BOOK_FILE_BYTES + 1)
    if len(raw) > reading_library.MAX_BOOK_FILE_BYTES:
        raise InvalidRequest("TXT 文件超过 40 MiB 上限")
    return reading_parser.preview_txt_split(
        raw,
        fallback_title=file.filename or "未命名书籍",
        encoding=encoding or None,
        chapter_pattern=chapter_pattern or None,
    )


@router.post("/books/import")
async def import_book(
    file: UploadFile = File(...),
    title: str | None = Form(None),
    author: str | None = Form(None),
    category: str | None = Form(None),
    tags_json: str | None = Form(None),
    description: str | None = Form(None),
    encoding: str | None = Form(None),
    chapter_pattern: str | None = Form(None),
    duplicate_action: str = Form("check"),
    target_book_id: str | None = Form(None),
    shelf_persona_id: str | None = Form(None),
    wish_id: str | None = Form(None),
    settings: Settings = Depends(settings_dep),
) -> dict[str, Any]:
    raw = await file.read(reading_library.MAX_BOOK_FILE_BYTES + 1)
    if len(raw) > reading_library.MAX_BOOK_FILE_BYTES:
        raise InvalidRequest("书籍文件超过 40 MiB 上限")
    tags = None
    if tags_json:
        try:
            tags = json.loads(tags_json)
        except ValueError:
            tags = [s.strip() for s in tags_json.replace("，", ",").split(",") if s.strip()]
    if wish_id and not shelf_persona_id:
        raise InvalidRequest("关联书单时请明确选择收书的伙伴")
    if shelf_persona_id:
        if target_book_id or duplicate_action != "check":
            raise InvalidRequest("放入伙伴书架时不能覆盖已有书籍")
        return reading_bookshop.bring_book(
            settings, shelf_persona_id, filename=file.filename or "book.txt", raw=raw,
            wish_id=wish_id or "", title=title, author=author, category=category, tags=tags,
            description=description, encoding=encoding, chapter_pattern=chapter_pattern,
        )
    return reading_import.import_book(
        settings,
        filename=file.filename or "book.txt",
        raw=raw,
        title=title or None,
        author=author or None,
        category=category or None,
        tags=tags,
        description=description or None,
        encoding=encoding or None,
        chapter_pattern=chapter_pattern or None,
        duplicate_action=duplicate_action,
        target_book_id=target_book_id or None,
    )


@router.patch("/books/{book_id}")
def patch_book(book_id: str, body: BookMetaPatch, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return {"book": reading_library.update_book_meta(settings, book_id, body.model_dump(exclude_unset=True))}


@router.post("/books/{book_id}/reparse")
def reparse_book(book_id: str, body: ReparseRequest, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return reading_import.retry_or_reparse_book(settings, book_id, encoding=body.encoding, chapter_pattern=body.chapter_pattern)


@router.post("/books/{book_id}/cover")
async def upload_cover(book_id: str, file: UploadFile = File(...), settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    raw = await file.read(reading_library.MAX_COVER_BYTES + 1)
    return {"book": reading_library.upload_cover(settings, book_id, raw)}


@router.get("/books/{book_id}/cover")
def get_cover(book_id: str, settings: Settings = Depends(settings_dep)):
    path, mime = reading_library.get_cover_file(settings, book_id)
    return FileResponse(path, media_type=mime, headers=_SECURE_HEADERS)


@router.post("/books/{book_id}/trash")
def trash_book(book_id: str, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return {"book": reading_library.trash_book(settings, book_id)}


@router.post("/books/{book_id}/restore")
def restore_book(book_id: str, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return {"book": reading_library.restore_book(settings, book_id)}


@router.get("/books/{book_id}/deletion-impact")
def deletion_impact(book_id: str, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return reading_library.get_deletion_impact(settings, book_id)


@router.delete("/books/{book_id}")
def delete_book(book_id: str, confirm: bool = Query(False), delete_invitations: bool = Query(False), settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return reading_library.permanently_delete_book(settings, book_id, confirm=confirm, delete_invitations=delete_invitations)


@router.post("/books/{book_id}/spaces/invite")
def invite_space(book_id: str, body: InviteSpaceRequest, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return {"space": reading_spaces.invite_persona_space(settings, book_id, body.persona_id, boundary_mode=body.boundary_mode, allow_ahead=body.allow_ahead, free_reading_enabled=body.free_reading_enabled)}


@router.patch("/spaces/{space_id}")
def patch_space(space_id: str, body: SpacePatch, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return {"space": reading_spaces.update_space(settings, space_id, body.model_dump(exclude_unset=True))}


@router.get("/recommendations")
def get_recommendations(settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return {"recommendations": reading_spaces.list_recommendations(settings)}


@router.post("/recommendations", status_code=201)
def create_recommendation(body: RecommendationCreate, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return {"recommendation": reading_spaces.create_recommendation(
        settings, title=body.title, author=body.author, reason=body.reason,
        book_id=body.book_id, from_kind="user", from_id=settings.owner_id,
        to_kind=body.to_kind, to_id=body.to_id,
    )}


@router.patch("/recommendations/{rec_id}")
def patch_recommendation(rec_id: str, body: RecommendationPatch, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return {"recommendation": reading_spaces.update_recommendation(settings, rec_id, body.status)}


@router.get("/spaces/{space_id}/toc")
def get_toc(space_id: str, as_persona_id: str | None = Query(None), settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return reading_reader.get_toc(settings, space_id, _reader_from_query(settings, as_persona_id))


@router.get("/spaces/{space_id}/chapters/{chapter_index}")
def get_chapter(
    space_id: str,
    chapter_index: int,
    as_persona_id: str | None = Query(None),
    settings: Settings = Depends(settings_dep),
) -> dict[str, Any]:
    return reading_reader.get_chapter(settings, space_id, chapter_index, _reader_from_query(settings, as_persona_id))


@router.get("/resources/{resource_id}")
def get_resource(resource_id: str, as_persona_id: str | None = Query(None), settings: Settings = Depends(settings_dep)):
    path, mime = reading_reader.get_resource_file(settings, resource_id, _reader_from_query(settings, as_persona_id))
    return FileResponse(path, media_type=mime, headers=_SECURE_HEADERS)


@router.get("/spaces/{space_id}/search")
def search_space(
    space_id: str,
    q: str = Query(""),
    limit: int = Query(50),
    as_persona_id: str | None = Query(None),
    settings: Settings = Depends(settings_dep),
) -> dict[str, Any]:
    return {"results": reading_reader.search_space(settings, space_id, q, _reader_from_query(settings, as_persona_id), limit=limit)}


@router.get("/spaces/{space_id}/progress")
def get_progress(space_id: str, as_persona_id: str | None = Query(None), settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return reading_reader.get_progress(settings, space_id, _reader_from_query(settings, as_persona_id))


@router.put("/spaces/{space_id}/progress")
def put_progress(space_id: str, body: ProgressUpdate, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return {"progress": reading_reader.update_progress(
        settings, space_id, owner_reader(settings.owner_id), **body.model_dump(),
    )}


@router.get("/spaces/{space_id}/partner-preview")
def partner_preview(space_id: str, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return reading_reader.preview_partner_position(settings, space_id, owner_reader(settings.owner_id))


@router.get("/spaces/{space_id}/highlights")
def list_highlights(
    space_id: str,
    only_excerpts: bool = Query(False),
    as_persona_id: str | None = Query(None),
    settings: Settings = Depends(settings_dep),
) -> dict[str, Any]:
    return {"highlights": reading_highlights.list_highlights(settings, space_id, _reader_from_query(settings, as_persona_id), only_excerpts=only_excerpts)}


@router.post("/spaces/{space_id}/highlights", status_code=201)
def create_highlight(space_id: str, body: HighlightCreate, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return {"highlight": reading_highlights.create_highlight(settings, space_id, owner_reader(settings.owner_id), body.model_dump())}


@router.patch("/highlights/{highlight_id}")
def patch_highlight(highlight_id: str, body: HighlightPatch, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return {"highlight": reading_highlights.update_highlight(settings, highlight_id, owner_reader(settings.owner_id), body.model_dump(exclude_unset=True))}


@router.delete("/highlights/{highlight_id}")
def delete_highlight(
    highlight_id: str,
    if_no_replies: bool = Query(False),
    settings: Settings = Depends(settings_dep),
) -> dict[str, Any]:
    return reading_highlights.delete_highlight(
        settings,
        highlight_id,
        owner_reader(settings.owner_id),
        if_no_replies=if_no_replies,
    )


@router.post("/highlights/{highlight_id}/relocate")
def relocate_highlight(highlight_id: str, body: HighlightRelocate, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return {"highlight": reading_highlights.relocate_highlight(settings, highlight_id, owner_reader(settings.owner_id), **body.model_dump())}


@router.get("/excerpts")
def list_excerpts(
    book_id: str | None = Query(None),
    space_id: str | None = Query(None),
    q: str | None = Query(None),
    as_persona_id: str | None = Query(None),
    settings: Settings = Depends(settings_dep),
) -> dict[str, Any]:
    return {"excerpts": reading_highlights.list_excerpts(settings, _reader_from_query(settings, as_persona_id), book_id=book_id, space_id=space_id, q=q)}


@router.get("/preferences/{book_id}")
def get_preferences(book_id: str, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return {"preferences": reading_prefs.get_preferences(settings, book_id)}


@router.put("/preferences/{book_id}")
def save_preferences(book_id: str, body: PreferencesPatch, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return {"preferences": reading_prefs.save_preferences(settings, book_id, body.model_dump(exclude_unset=True))}


@router.get("/fonts")
def list_fonts(settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return {"fonts": reading_prefs.list_custom_fonts(settings)}


@router.post("/fonts", status_code=201)
async def upload_font(
    file: UploadFile = File(...),
    name: str | None = Form(None),
    settings: Settings = Depends(settings_dep),
) -> dict[str, Any]:
    raw = await file.read(reading_prefs.MAX_FONT_BYTES + 1)
    return {"font": reading_prefs.upload_custom_font(settings, file.filename or "font.ttf", raw, name=name)}


@router.get("/fonts/{font_id}/file")
def get_font_file(font_id: str, settings: Settings = Depends(settings_dep)):
    path, mime = reading_prefs.get_custom_font_file(settings, font_id)
    return FileResponse(path, media_type=mime, headers=_SECURE_HEADERS)


class OpenChapterRequest(BaseModel):
    version_id: str | None = None
    round_number: int | None = None


@router.post("/spaces/{space_id}/chapters/{chapter_index}/open")
def mark_chapter_opened(
    space_id: str,
    chapter_index: int,
    body: OpenChapterRequest | None = Body(default=None),
    settings: Settings = Depends(settings_dep),
) -> dict[str, Any]:
    return reading_permissions.record_chapter_opened(
        settings,
        space_id,
        chapter_index,
        owner_reader(settings.owner_id),
        version_id=body.version_id if body else None,
        round_number=body.round_number if body else None,
    )


@router.get("/spaces/{space_id}/opened-chapters")
def get_opened_chapters(
    space_id: str,
    settings: Settings = Depends(settings_dep),
) -> dict[str, Any]:
    from contextlib import closing
    from ..db import connect
    with closing(connect(settings.db_path)) as conn:
        info = reading_permissions.assert_space_access(conn, space_id, owner_reader(settings.owner_id))
        opened = reading_permissions.list_opened_chapters_conn(
            conn, space_id, str(info.get("current_version_id") or ""), int(info["current_round"]),
        )
    return {"space_id": space_id, "opened_chapters": opened}
