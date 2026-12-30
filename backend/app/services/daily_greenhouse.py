"""Unified read projection and manual triggers for the Greenhouse (cognition) UI."""
from __future__ import annotations

from typing import Any

from . import daily_persona_activity as activity_gate
from ..config import Settings
from ..db import connect
from ..errors import InvalidRequest, NotFound
from ..model_profiles import get_chat_profile
from . import (
    daily_background_settings,
    daily_cognition_context,
    daily_cognition_introspect,
    daily_cognition_planner,
    daily_cognition_review,
    daily_core_memories,
    daily_model_io,
    daily_reflection_review,
    daily_self_awareness,
)
from .model_reasoning import for_background


def overview(settings: Settings, persona_id: str) -> dict[str, Any]:
    """Single-shot read projection for the Greenhouse Carriage UI."""
    conn = connect(settings.db_path)
    try:
        if conn.execute("SELECT 1 FROM daily_personas WHERE id=?", (persona_id,)).fetchone() is None:
            raise NotFound("人格不存在")

        # T3 items (active + inactive) with review_miss_count, resolved info, and linked group id
        groups, _ = daily_cognition_review._group_entries(settings, conn, persona_id)  # noqa: SLF001
        group_of: dict[str, int] = {}
        group_size: dict[int, int] = {}
        for idx, grp in enumerate(groups, start=1):
            if len(grp) > 1:
                group_size[idx] = len(grp)
                for entry in grp:
                    group_of[str(entry["t3_id"])] = idx

        t3_rows = conn.execute(
            "SELECT entity.id, entity.title, entity.status, entity.review_miss_count, "
            "entity.resolved_kind, entity.resolved_into, entity.current_revision_id, "
            "entity.updated_at, revision.revision_no, revision.relative_path, revision.sha256 "
            "FROM daily_self_awareness entity "
            "JOIN daily_self_awareness_revisions revision ON revision.id=entity.current_revision_id "
            "WHERE entity.persona_id=? AND revision.state='current' "
            "ORDER BY CASE entity.status WHEN 'active' THEN 0 ELSE 1 END, entity.updated_at DESC, entity.id",
            (persona_id,),
        ).fetchall()

        t3_items: list[dict[str, Any]] = []
        active_count = 0
        inactive_count = 0
        for row in t3_rows:
            r = dict(row)
            if r["status"] == "active":
                active_count += 1
            else:
                inactive_count += 1
            try:
                body = daily_self_awareness._read_body(settings, r)  # noqa: SLF001
            except Exception:  # noqa: BLE001
                body = ""
            gid = group_of.get(str(r["id"]))
            t3_items.append({
                "id": str(r["id"]),
                "title": str(r["title"]),
                "body_preview": body[:160],
                "status": str(r["status"]),
                "review_miss_count": int(r["review_miss_count"] or 0),
                "resolved_kind": r["resolved_kind"],
                "resolved_into": r["resolved_into"],
                "revision_no": int(r["revision_no"]),
                "group_id": gid,
                "group_size": group_size.get(gid, 1) if gid else 1,
                "updated_at": str(r["updated_at"]),
            })

        # Recent reflection review records (for journal)
        refl_runs = [dict(r) for r in conn.execute(
            "SELECT id, status, card_count, started_at, finished_at "
            "FROM daily_reflection_reviews WHERE persona_id=? "
            "ORDER BY started_at DESC LIMIT 8",
            (persona_id,),
        ).fetchall()]
    finally:
        conn.close()

    # T4 core memories (with full body for resident/pending preview & char count)
    t4_raw = daily_core_memories.list_core_memories(settings, persona_id)
    t4_items: list[dict[str, Any]] = []
    resident_chars_used = 0
    resident_count = 0
    pending_review_count = 0
    nonresident_count = 0
    for item in t4_raw.get("core_memories", []):
        if item.get("status") != "active":
            continue
        detail = daily_core_memories.read_core_memory(settings, str(item["id"]), persona_id)
        body = str(detail.get("body") or "")
        state = str(item.get("residency_state") or "nonresident")
        if state == "resident":
            resident_count += 1
            resident_chars_used += len(body)
        elif state == "pending_review":
            pending_review_count += 1
        else:
            nonresident_count += 1
        t4_items.append({
            "id": str(item["id"]),
            "title": str(item["title"]),
            "body": body,
            "residency_state": state,
            "revision_no": int(item.get("revision_no") or 1),
            "t3_links": detail.get("t3_links", []),
            "updated_at": str(item.get("updated_at") or ""),
        })

    # Reflection overview & cards
    refl_overview = daily_reflection_review.overview(settings, persona_id)
    pending_cards = daily_reflection_review.pending_cards(settings, persona_id, limit=50)
    reviewed_cards = daily_reflection_review.reviewed_cards(settings, persona_id, limit=50)

    # Monthly cognition review status
    review_state = daily_cognition_review.review_state(settings, persona_id)
    latest_review = daily_cognition_review.latest_review(settings, persona_id)

    # Cognition model configuration status
    try:
        prof = get_chat_profile(settings, "cognition_processing")
        model_info = {"configured": True, "model": str(prof.get("model") or ""), "role": "cognition_processing"}
    except InvalidRequest:
        model_info = {"configured": False, "model": "", "role": "cognition_processing"}

    return {
        "model": model_info,
        "reflection": {
            "overview": refl_overview,
            "pending_cards": pending_cards,
            "reviewed_cards": reviewed_cards,
            "recent_reviews": refl_runs,
        },
        "t3": {
            "active_count": active_count,
            "inactive_count": inactive_count,
            "items": t3_items,
        },
        "t4": {
            "resident_count": resident_count,
            "resident_limit": settings.core_memory_resident_limit,
            "resident_chars_used": resident_chars_used,
            "resident_chars_limit": settings.core_memory_resident_chars,
            "pending_review_count": pending_review_count,
            "nonresident_count": nonresident_count,
            "items": t4_items,
        },
        "review": {
            "enabled": daily_background_settings.get(settings)["cognition_review_enabled"],
            "batch_chars": settings.cognition_review_batch_chars,
            "state": review_state,
            "latest": latest_review,
        },
        "introspect": {
            "enabled": daily_background_settings.get(settings)["cognition_introspect_enabled"],
            "runs": _recent_introspect_runs(settings, persona_id),
        },
    }


@activity_gate.guarded("review", "persona_id")
def trigger_cognition_review(settings: Settings, persona_id: str) -> dict[str, Any]:
    """Manually run one forced monthly cognition review round for this persona."""
    # Pre-check persona and cognition_processing model before opening a batch
    conn = connect(settings.db_path)
    try:
        if conn.execute("SELECT 1 FROM daily_personas WHERE id=?", (persona_id,)).fetchone() is None:
            raise NotFound("人格不存在")
    finally:
        conn.close()
    get_chat_profile(settings, "cognition_processing")
    return daily_cognition_planner.run_round(settings, persona_id=persona_id, force=True)


@activity_gate.guarded("review", "persona_id")
def trigger_residency_review(settings: Settings, persona_id: str) -> dict[str, Any]:
    """Manually run T4 core-memory residency selection with force=True."""
    conn = connect(settings.db_path)
    try:
        if conn.execute("SELECT 1 FROM daily_personas WHERE id=?", (persona_id,)).fetchone() is None:
            raise NotFound("人格不存在")
    finally:
        conn.close()
    profile = for_background(get_chat_profile(settings, "cognition_processing"))
    background = daily_cognition_context.build_background(settings, persona_id)
    return daily_core_memories.review_if_due(
        settings,
        persona_id,
        profile,
        daily_model_io._request_model,  # noqa: SLF001
        force=True,
        persona_context=background,
    )


def _recent_introspect_runs(settings: Settings, persona_id: str) -> list[dict[str, Any]]:
    conn = connect(settings.db_path)
    try:
        return daily_cognition_introspect.list_recent_runs(conn, persona_id, limit=10)
    finally:
        conn.close()


@activity_gate.guarded("review", "persona_id")
def trigger_cognition_introspect(settings: Settings, persona_id: str) -> dict[str, Any]:
    """Manually run one cognition introspect pass (force=True skips busy defer)."""
    conn = connect(settings.db_path)
    try:
        if conn.execute("SELECT 1 FROM daily_personas WHERE id=?", (persona_id,)).fetchone() is None:
            raise NotFound("人格不存在")
    finally:
        conn.close()
    get_chat_profile(settings, "cognition_processing")
    return daily_cognition_introspect.screen_and_introspect_persona(
        settings, persona_id, trigger_source="manual", force=True,
    )
