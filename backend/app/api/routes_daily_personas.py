"""人格、首页绑定与世界书 API。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Response, status
from pydantic import BaseModel, StrictBool
from ..services import daily_persona_activity
from ..config import Settings
from ..schemas import DailyPersonaCreate, DailyPersonaUpdate, DailyPersonaChatModelRoleUpdate, DailyPersonaCoreUpdate, DailyHomeCardBind, DailyWorldbookBlockCreate, DailyWorldbookBlockUpdate, DailyWorldbookBlockMove
from ..services import daily_personas
from ..services import daily_home
from ..services import daily_worldbook
from .deps import settings_dep

router = APIRouter(prefix="/daily", tags=["daily"])


@router.get("/home-cards")
def list_home_cards(settings: Settings = Depends(settings_dep)) -> dict:
    return {"bindings": daily_home.list_bindings(settings)}


@router.put("/home-cards/{card_key}")
def bind_home_card(card_key: str, payload: DailyHomeCardBind, settings: Settings = Depends(settings_dep)) -> dict:
    return {"bindings": daily_home.bind_persona(settings, card_key, payload.persona_id)}


@router.get("/personas")
def list_personas(settings: Settings = Depends(settings_dep)) -> dict:
    return {"personas": daily_personas.list_personas(settings)}


@router.post("/personas", status_code=status.HTTP_201_CREATED)
def create_persona(payload: DailyPersonaCreate, settings: Settings = Depends(settings_dep)) -> dict:
    return daily_personas.create_persona(settings, payload.model_dump())


@router.patch("/personas/{persona_id}")
def update_persona(persona_id: str, payload: DailyPersonaUpdate, settings: Settings = Depends(settings_dep)) -> dict:
    return daily_personas.update_persona(settings, persona_id, payload.model_dump(exclude_unset=True))


class ActivityChange(BaseModel):
    enabled: StrictBool


@router.put("/personas/{persona_id}/activity")
def change_activity(persona_id: str, payload: ActivityChange, settings: Settings = Depends(settings_dep)) -> dict:
    return daily_persona_activity.set_enabled(settings, persona_id, payload.enabled)


@router.put("/personas/{persona_id}/chat-model-role")
def set_persona_chat_model_role(
    persona_id: str,
    payload: DailyPersonaChatModelRoleUpdate,
    settings: Settings = Depends(settings_dep),
) -> dict:
    return daily_personas.set_persona_chat_model_role(settings, persona_id, payload.chat_model_role)


@router.get("/personas/{persona_id}/core")
def get_persona_core(persona_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    return daily_worldbook.get_core_persona(settings, persona_id)


@router.patch("/personas/{persona_id}/core")
def update_persona_core(
    persona_id: str,
    payload: DailyPersonaCoreUpdate,
    settings: Settings = Depends(settings_dep),
) -> dict:
    data = payload.model_dump(exclude_unset=True)
    return daily_worldbook.update_core_persona(
        settings,
        persona_id,
        expected_revision=data["expected_revision"],
        label=data.get("label"),
        ai_persona=data.get("ai_persona"),
        user_persona=data.get("user_persona"),
    )


@router.get("/personas/{persona_id}/worldbook-blocks")
def list_worldbook_blocks(
    persona_id: str,
    mode: str | None = Query(default=None),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=20, ge=1, le=50),
    settings: Settings = Depends(settings_dep),
) -> dict:
    return daily_worldbook.list_blocks(settings, persona_id, mode=mode, offset=offset, limit=limit)


@router.post("/personas/{persona_id}/worldbook-blocks", status_code=status.HTTP_201_CREATED)
def create_worldbook_block(
    persona_id: str,
    payload: DailyWorldbookBlockCreate,
    settings: Settings = Depends(settings_dep),
) -> dict:
    return daily_worldbook.create_block(
        settings,
        persona_id,
        title=payload.title,
        content=payload.content,
        mode=payload.mode,
        idempotency_key=payload.idempotency_key,
    )


@router.get("/personas/{persona_id}/worldbook-blocks/{block_id}")
def get_worldbook_block(
    persona_id: str,
    block_id: str,
    settings: Settings = Depends(settings_dep),
) -> dict:
    return daily_worldbook.get_block(settings, persona_id, block_id)


@router.patch("/personas/{persona_id}/worldbook-blocks/{block_id}")
def update_worldbook_block(
    persona_id: str,
    block_id: str,
    payload: DailyWorldbookBlockUpdate,
    settings: Settings = Depends(settings_dep),
) -> dict:
    data = payload.model_dump(exclude_unset=True)
    return daily_worldbook.update_block(
        settings,
        persona_id,
        block_id,
        expected_revision=data["expected_revision"],
        title=data.get("title"),
        content=data.get("content"),
        mode=data.get("mode"),
    )


@router.post("/personas/{persona_id}/worldbook-blocks/{block_id}/move")
def move_worldbook_block(
    persona_id: str,
    block_id: str,
    payload: DailyWorldbookBlockMove,
    settings: Settings = Depends(settings_dep),
) -> dict:
    return daily_worldbook.move_block(
        settings,
        persona_id,
        block_id,
        direction=payload.direction,
        expected_revision=payload.expected_revision,
    )


@router.delete("/personas/{persona_id}/worldbook-blocks/{block_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_worldbook_block(
    persona_id: str,
    block_id: str,
    expected_revision: int = Query(..., ge=1),
    settings: Settings = Depends(settings_dep),
) -> Response:
    daily_worldbook.delete_block(settings, persona_id, block_id, expected_revision=expected_revision)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
