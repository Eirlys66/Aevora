"""API 路由汇总。"""

from __future__ import annotations

from fastapi import APIRouter

from . import (
    routes_artifacts,
    routes_daily,
    routes_daily_memory,
    routes_memory_prompts,
    routes_chatgpt,
    routes_daily_assets,
    routes_daily_stream,
    routes_drafter,
    routes_events,
    routes_meta,
    routes_notifications,
    routes_projects,
    routes_proposals,
    routes_tasks,
)

api_router = APIRouter(prefix="/api")
api_router.include_router(routes_meta.router)
api_router.include_router(routes_notifications.router)
api_router.include_router(routes_projects.router)
api_router.include_router(routes_tasks.router)
api_router.include_router(routes_proposals.router)
api_router.include_router(routes_artifacts.router)
api_router.include_router(routes_events.router)
api_router.include_router(routes_daily.router)
api_router.include_router(routes_daily_memory.router)
api_router.include_router(routes_memory_prompts.router)
api_router.include_router(routes_chatgpt.router)
api_router.include_router(routes_daily_assets.router)
api_router.include_router(routes_daily_stream.router)
api_router.include_router(routes_drafter.router)

__all__ = ["api_router"]
