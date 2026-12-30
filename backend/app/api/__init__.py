"""API 路由汇总。"""

from __future__ import annotations

from fastapi import APIRouter

from . import (
    routes_daily,
    routes_daily_autonomy,
    routes_daily_user_profile,
    routes_daily_tools,
    routes_daily_personas,
    routes_daily_cognition,
    routes_daily_models,
    routes_daily_memory,
    routes_memory_prompts,
    routes_chatgpt,
    routes_daily_assets,
    routes_daily_stream,
    routes_reading,
    routes_reading_coread,
    routes_reading_memory,
    routes_reading_autonomy,
    routes_reading_invitations,
    routes_reading_memorial,
    routes_events,
    routes_meta,
    routes_notifications,
    routes_projects,
    routes_tasks,
    routes_studio,
    routes_workspace_codex,
)

api_router = APIRouter(prefix="/api")
api_router.include_router(routes_meta.router)
api_router.include_router(routes_notifications.router)
api_router.include_router(routes_projects.router)
api_router.include_router(routes_tasks.router)
api_router.include_router(routes_studio.router)
api_router.include_router(routes_workspace_codex.router)
api_router.include_router(routes_events.router)
api_router.include_router(routes_daily_tools.router)
api_router.include_router(routes_daily_personas.router)
api_router.include_router(routes_daily.router)
api_router.include_router(routes_daily_autonomy.router)
api_router.include_router(routes_daily_user_profile.router)
api_router.include_router(routes_daily_cognition.router)
api_router.include_router(routes_daily_models.router)
api_router.include_router(routes_daily_memory.router)
api_router.include_router(routes_memory_prompts.router)
api_router.include_router(routes_chatgpt.router)
api_router.include_router(routes_daily_assets.router)
api_router.include_router(routes_daily_stream.router)
api_router.include_router(routes_reading.router)
api_router.include_router(routes_reading_coread.router)
api_router.include_router(routes_reading_memory.router)
api_router.include_router(routes_reading_autonomy.router)
api_router.include_router(routes_reading_invitations.router)
api_router.include_router(routes_reading_memorial.router)

__all__ = ["api_router"]
