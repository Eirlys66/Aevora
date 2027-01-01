"""列车读书室第三期 HTTP API：整理模型状态、章节/阶段/批注摘要、事实版本、手记、续读与重读历史。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field, StrictBool

from ..config import Settings
from ..services import (
    reading_auto_organize,
    reading_facts,
    reading_journal,
    reading_memory_view,
    reading_organizer,
    reading_resume,
    reading_resume_settings,
    reading_summaries,
)
from ..services.reading_permissions import owner_reader
from .deps import get_settings

router = APIRouter(prefix="/reading", tags=["reading-memory"])


class ChapterSummaryRequest(BaseModel):
    force: bool = False


class StageSummaryRequest(BaseModel):
    start_chapter: int = Field(ge=0)
    end_chapter: int = Field(ge=0)
    window_size: int = Field(default=30, ge=1, le=60)
    force: bool = False


class DigestRequest(BaseModel):
    chapter_index: int | None = Field(default=None, ge=0)
    force: bool = False


class SummaryEditRequest(BaseModel):
    summary_text: str = Field(min_length=1, max_length=4000)
    key_points: list[str] | None = None


class DigestEditRequest(BaseModel):
    digest_text: str = Field(min_length=1, max_length=3000)


class FactCreateRequest(BaseModel):
    entity_kind: str = "character"
    entity_name: str = Field(min_length=1, max_length=120)
    fact_key: str = Field(min_length=1, max_length=120)
    fact_value: str = Field(min_length=1, max_length=1000)
    known_at_chapter: int = Field(default=0, ge=0)
    known_at_para: int = Field(default=0, ge=0)
    known_at_char: int = Field(default=0, ge=0)
    source_excerpt: str = ""


class FactEditRequest(BaseModel):
    entity_kind: str | None = None
    fact_value: str | None = None
    source_excerpt: str | None = None
    delete: bool = False


class JournalCreateRequest(BaseModel):
    title: str = ""
    body: str = Field(min_length=1, max_length=6000)
    visibility: str = "space"
    anchor_chapter_index: int | None = Field(default=None, ge=0)
    anchor_para_index: int | None = Field(default=None, ge=0)
    anchor_char_offset: int = Field(default=0, ge=0)


class PersonaJournalRequest(BaseModel):
    title: str = ""
    visibility: str = "space"
    prompt_hint: str = ""
    include_prior_rounds: bool = False


class JournalEditRequest(BaseModel):
    title: str | None = None
    body: str | None = None
    visibility: str | None = None


class RereadRequest(BaseModel):
    confirm: bool = False


class ResumeSettingsUpdateRequest(BaseModel):
    resume_max_chars: int


@router.get("/spaces/{space_id}/organizer")
def api_get_organizer_status(space_id: str, settings: Settings = Depends(get_settings)) -> dict[str, Any]:
    return reading_organizer.get_organizer_status(settings, space_id)


@router.post("/spaces/{space_id}/organizer/ack-disclosure")
def api_ack_organizer_disclosure(space_id: str, settings: Settings = Depends(get_settings)) -> dict[str, Any]:
    return reading_organizer.acknowledge_organizer_disclosure(settings, space_id, owner_reader("owner"))


@router.get("/spaces/{space_id}/memory-view")
def api_memory_view(space_id: str, settings: Settings = Depends(get_settings)) -> dict[str, Any]:
    return reading_memory_view.inspect_memory(settings, space_id)


@router.get("/resume-settings")
def api_get_resume_settings(settings: Settings = Depends(get_settings)) -> dict[str, Any]:
    return reading_resume_settings.get_resume_settings(settings)


@router.put("/resume-settings")
def api_update_resume_settings(
    body: ResumeSettingsUpdateRequest,
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return reading_resume_settings.update_resume_settings(settings, body.resume_max_chars)


@router.get("/spaces/{space_id}/resume")
def api_get_resume(
    space_id: str,
    max_chars: int | None = Query(default=None, ge=400, le=24000),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return reading_resume.build_resume_context(settings, space_id, owner_reader("owner"), max_chars=max_chars)


@router.get("/spaces/{space_id}/summaries/chapters")
def api_list_chapter_summaries(
    space_id: str,
    round_number: int | None = Query(default=None, ge=1),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return {"items": reading_summaries.list_chapter_summaries(settings, space_id, owner_reader("owner"), round_number=round_number)}


@router.post("/spaces/{space_id}/summaries/chapters/{chapter_index}")
def api_gen_chapter_summary(
    space_id: str,
    chapter_index: int,
    body: ChapterSummaryRequest,
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return reading_summaries.generate_chapter_summary(settings, space_id, chapter_index, owner_reader("owner"), force=body.force)


@router.patch("/summaries/chapters/{summary_id}")
def api_edit_chapter_summary(
    summary_id: str,
    body: SummaryEditRequest,
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return reading_summaries.update_chapter_summary(settings, summary_id, owner_reader("owner"), body.model_dump(exclude_none=True))


@router.get("/spaces/{space_id}/summaries/stages")
def api_list_stage_summaries(
    space_id: str,
    round_number: int | None = Query(default=None, ge=1),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return {"items": reading_summaries.list_stage_summaries(settings, space_id, owner_reader("owner"), round_number=round_number)}


@router.post("/spaces/{space_id}/summaries/stages")
def api_gen_stage_summary(
    space_id: str,
    body: StageSummaryRequest,
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return reading_summaries.generate_stage_summary(
        settings, space_id, body.start_chapter, body.end_chapter, owner_reader("owner"),
        window_size=body.window_size, force=body.force,
    )


@router.patch("/summaries/stages/{summary_id}")
def api_edit_stage_summary(
    summary_id: str,
    body: SummaryEditRequest,
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return reading_summaries.update_stage_summary(settings, summary_id, owner_reader("owner"), body.model_dump(exclude_none=True))


@router.get("/spaces/{space_id}/digests")
def api_list_digests(
    space_id: str,
    round_number: int | None = Query(default=None, ge=1),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return {"items": reading_summaries.list_annotation_digests(settings, space_id, owner_reader("owner"), round_number=round_number)}


@router.post("/spaces/{space_id}/digests")
def api_gen_digest(
    space_id: str,
    body: DigestRequest,
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return reading_summaries.generate_annotation_digest(
        settings, space_id, owner_reader("owner"), chapter_index=body.chapter_index, force=body.force,
    )


@router.patch("/digests/{digest_id}")
def api_edit_digest(
    digest_id: str,
    body: DigestEditRequest,
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return reading_summaries.update_annotation_digest(settings, digest_id, owner_reader("owner"), body.model_dump())


@router.get("/spaces/{space_id}/facts")
def api_list_facts(
    space_id: str,
    as_of_chapter: int | None = Query(default=None, ge=0),
    as_of_para: int | None = Query(default=None, ge=0),
    include_history: bool = False,
    round_number: int | None = Query(default=None, ge=1),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return {
        "items": reading_facts.list_facts_as_of(
            settings, space_id, owner_reader("owner"),
            as_of_chapter=as_of_chapter, as_of_para=as_of_para,
            include_history=include_history, round_number=round_number,
        )
    }


@router.post("/spaces/{space_id}/facts")
def api_create_fact(
    space_id: str,
    body: FactCreateRequest,
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return reading_facts.record_fact_version(settings, space_id, owner_reader("owner"), body.model_dump())


@router.patch("/facts/{fact_id}")
def api_edit_fact(
    fact_id: str,
    body: FactEditRequest,
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return reading_facts.edit_fact_version(settings, fact_id, owner_reader("owner"), body.model_dump(exclude_none=True))


@router.get("/spaces/{space_id}/journals")
def api_list_journals(
    space_id: str,
    round_number: int | None = Query(default=None, ge=1),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return {"items": reading_journal.list_journals(settings, space_id, owner_reader("owner"), round_number=round_number)}


@router.post("/spaces/{space_id}/journals")
def api_create_journal(
    space_id: str,
    body: JournalCreateRequest,
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return reading_journal.create_journal(settings, space_id, owner_reader("owner"), body.model_dump())


@router.post("/spaces/{space_id}/journals/generate-persona")
def api_gen_persona_journal(
    space_id: str,
    body: PersonaJournalRequest,
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return reading_journal.generate_persona_journal(
        settings, space_id, owner_reader("owner"),
        title=body.title, visibility=body.visibility, prompt_hint=body.prompt_hint, include_prior_rounds=body.include_prior_rounds,
    )


@router.patch("/journals/{journal_id}")
def api_edit_journal(
    journal_id: str,
    body: JournalEditRequest,
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return reading_journal.update_journal(settings, journal_id, owner_reader("owner"), body.model_dump(exclude_none=True))


@router.delete("/journals/{journal_id}")
def api_delete_journal(journal_id: str, settings: Settings = Depends(get_settings)) -> dict[str, Any]:
    return reading_journal.delete_journal(settings, journal_id, owner_reader("owner"))


@router.get("/spaces/{space_id}/rounds")
def api_list_rounds(space_id: str, settings: Settings = Depends(get_settings)) -> dict[str, Any]:
    return {"items": reading_journal.list_rounds(settings, space_id, owner_reader("owner"))}


@router.post("/spaces/{space_id}/reread")
def api_start_reread(
    space_id: str,
    body: RereadRequest,
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return reading_journal.start_reread_round(settings, space_id, owner_reader("owner"), confirm=body.confirm)


@router.get("/spaces/{space_id}/aged-annotations")
def api_list_aged_annotations(
    space_id: str,
    reveal_prior_spoilers: bool = False,
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return {
        "items": reading_journal.get_aged_annotations(
            settings, space_id, owner_reader("owner"), reveal_prior_spoilers=reveal_prior_spoilers,
        )
    }


class AutoOrganizeToggleRequest(BaseModel):
    enabled: bool


class IncrementalRequest(BaseModel):
    enabled: StrictBool
    scope: str = Field(min_length=1, max_length=500)


@router.put("/spaces/{space_id}/auto-organize/incremental")
def api_set_incremental(space_id: str, body: IncrementalRequest, settings: Settings = Depends(get_settings)):
    return reading_auto_organize.set_incremental_enabled(
        settings, space_id, owner_reader(settings.owner_id), body.enabled, expected_scope=body.scope,
    )


class AutoOrganizeRunRequest(BaseModel):
    limit: int = Field(default=3, ge=1, le=10)


@router.get("/spaces/{space_id}/auto-organize")
def api_get_auto_organize(space_id: str, settings: Settings = Depends(get_settings)) -> dict[str, Any]:
    return reading_auto_organize.get_auto_organize_state(settings, space_id, owner_reader("owner"))


@router.put("/spaces/{space_id}/auto-organize")
def api_set_auto_organize(
    space_id: str,
    body: AutoOrganizeToggleRequest,
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return reading_auto_organize.set_auto_organize_enabled(settings, space_id, owner_reader("owner"), body.enabled)


@router.post("/spaces/{space_id}/auto-organize/run")
def api_run_auto_organize(
    space_id: str,
    body: AutoOrganizeRunRequest,
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return reading_auto_organize.run_auto_organize_queue(settings, space_id, owner_reader("owner"), limit=body.limit)


@router.post("/auto-organize/jobs/{job_id}/retry")
def api_retry_auto_organize(job_id: str, settings: Settings = Depends(get_settings)) -> dict[str, Any]:
    return reading_auto_organize.retry_auto_organize_job(settings, job_id, owner_reader("owner"))
