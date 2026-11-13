"""有序事件：分页补读 + SSE 实时流。

两条通道共用同一张事件表与同一个游标（seq）：
- 断线后用 ``GET /api/events?after=<last_seq>`` 补读；
- 在线时用 ``/api/events/stream`` 收推送。

SSE 只做"通知有新事件"，权威数据仍以 REST 查询为准——推送丢失不影响一致性。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse

from ..config import Settings
from ..db import connect
from ..events import latest_seq, read_events
from .deps import settings_dep

router = APIRouter(tags=["events"])

POLL_INTERVAL_SECONDS = 1.0
KEEPALIVE_EVERY_TICKS = 15


def _fetch(settings: Settings, after: int, limit: int, task_id: str | None, project_id: str | None) -> list[dict[str, Any]]:
    conn = connect(settings.db_path)
    try:
        return read_events(
            conn, after_seq=after, limit=limit, task_id=task_id, project_id=project_id
        )
    finally:
        conn.close()


@router.get("/events")
def list_events(
    after: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=500),
    task_id: str | None = Query(default=None),
    project_id: str | None = Query(default=None),
    settings: Settings = Depends(settings_dep),
) -> dict:
    events = _fetch(settings, after, limit, task_id, project_id)
    next_cursor = events[-1]["seq"] if events else after
    return {
        "events": events,
        "next_cursor": next_cursor,
        "has_more": len(events) == limit,
    }


@router.get("/events/head")
def events_head(settings: Settings = Depends(settings_dep)) -> dict:
    conn = connect(settings.db_path)
    try:
        return {"latest_seq": latest_seq(conn)}
    finally:
        conn.close()


@router.get("/events/stream")
async def stream_events(
    request: Request,
    after: int = Query(default=0, ge=0),
    task_id: str | None = Query(default=None),
    project_id: str | None = Query(default=None),
    settings: Settings = Depends(settings_dep),
) -> StreamingResponse:
    async def generator():
        cursor = after
        ticks = 0
        # 首帧立刻给个注释，让浏览器 onopen 尽快触发
        yield ": connected\n\n"
        while True:
            if await request.is_disconnected():
                break
            try:
                batch = await run_in_threadpool(_fetch, settings, cursor, 100, task_id, project_id)
            except Exception as exc:  # noqa: BLE001
                yield f": error {type(exc).__name__}\n\n"
                break

            if batch:
                for event in batch:
                    payload = json.dumps(event, ensure_ascii=False)
                    yield f"id: {event['seq']}\ndata: {payload}\n\n"
                    cursor = event["seq"]
                ticks = 0
            else:
                ticks += 1
                if ticks % KEEPALIVE_EVERY_TICKS == 0:
                    yield ": keep-alive\n\n"

            await asyncio.sleep(POLL_INTERVAL_SECONDS)

    return StreamingResponse(
        generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
