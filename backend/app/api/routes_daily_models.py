"""日常模型与搜索配置 API。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from ..config import Settings
from .. import chatgpt_auth
from ..model_profiles import ROLE_TITLES, delete_api_preset, list_api_presets, list_available_models, list_profiles, list_search_api, save_profile, save_search_api
from ..schemas import ModelProfileUpdate, SearchApiUpdate
from .deps import settings_dep

router = APIRouter(prefix="/daily", tags=["daily"])


@router.get("/model-profiles")
def get_model_profiles(settings: Settings = Depends(settings_dep)) -> dict:
    return {"profiles": list_profiles(settings), "roles": ROLE_TITLES, "presets": list_api_presets(settings)}


@router.get("/model-reasoning-options")
def model_reasoning_options(model: str = Query('', max_length=200), provider: str = Query('openai_compatible', max_length=80)):
    from ..services import model_reasoning
    return {'options': model_reasoning.options({'model':model,'provider':provider})}


@router.put("/model-profiles/{role}")
def put_model_profile(
    role: str, payload: ModelProfileUpdate, settings: Settings = Depends(settings_dep)
) -> dict:
    try:
        return save_profile(settings, role, payload.model_dump(exclude_unset=True))
    except chatgpt_auth.ChatGPTError as error:
        from .routes_chatgpt import failure
        raise failure(error) from None


@router.get("/search-api")
def get_search_api(settings: Settings = Depends(settings_dep)) -> dict:
    """搜索 API 配置视图。密钥只报"是否已配置"，不回传原文。"""
    return list_search_api(settings)


@router.put("/search-api")
def put_search_api(payload: SearchApiUpdate, settings: Settings = Depends(settings_dep)) -> dict:
    return save_search_api(settings, payload.model_dump(exclude_unset=True))


@router.get("/model-profiles/{role}/available-models")
def get_available_models(role: str, settings: Settings = Depends(settings_dep)) -> dict:
    try:
        return {"models": list_available_models(settings, role)}
    except chatgpt_auth.ChatGPTError as error:
        from .routes_chatgpt import failure
        raise failure(error) from None


@router.delete("/model-api-presets/{preset_id}")
def delete_model_api_preset(preset_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    return delete_api_preset(settings, preset_id)
