"""工作区起草模型配置的接口。

四个入口，都只服务工作区，不碰日常区的 ``/daily/model-profiles``：

- ``GET    /api/drafter/config``            读配置（不含密钥明文）
- ``PUT    /api/drafter/config``            保存（密钥留空 = 保持不变）
- ``DELETE /api/drafter/config``            删掉界面配置，回到环境变量
- ``GET    /api/drafter/available-models``  按当前配置拉模型列表
- ``POST   /api/drafter/probe``             探测"这个模型会不会返回 tool_calls"

**探测不执行任何工具**，只看模型有没有发出调用意图。而且必须记住：
起草流程从头到尾**没有给模型任何工具**，所以"支持工具调用"与"草稿会不会
调用工具"是两件不相干的事——前者只是"将来能不能用"的判断依据。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from ..config import Settings
from ..drafter_profile import (
    available_models,
    clear_config,
    public_config,
    save_config,
)
from ..errors import ServiceUnavailable, UpstreamFailure
from ..schemas import DrafterConfigUpdate
from ..services.draft_provider import (
    DraftProviderEmpty,
    DraftProviderNotConfigured,
    DraftProviderTimeout,
    DraftProviderUnavailable,
    build_provider,
)
from .deps import settings_dep

router = APIRouter(tags=["drafter"])


@router.get("/drafter/config")
def get_drafter_config(settings: Settings = Depends(settings_dep)) -> dict:
    return public_config(settings)


@router.put("/drafter/config")
def put_drafter_config(
    payload: DrafterConfigUpdate, settings: Settings = Depends(settings_dep)
) -> dict:
    return save_config(settings, payload.model_dump())


@router.delete("/drafter/config")
def delete_drafter_config(settings: Settings = Depends(settings_dep)) -> dict:
    clear_config(settings)
    return public_config(settings)


@router.get("/drafter/available-models")
def get_drafter_models(settings: Settings = Depends(settings_dep)) -> dict:
    return {"models": available_models(settings)}


@router.post("/drafter/probe")
def probe_drafter_tools(settings: Settings = Depends(settings_dep)) -> dict:
    try:
        provider = build_provider(settings)
    except DraftProviderNotConfigured as exc:
        raise ServiceUnavailable(str(exc), detail={"configured": False}) from exc

    probe = getattr(provider, "probe_tool_calling", None)
    if probe is None:  # pragma: no cover - 生产适配器一定有；防的是换实现时静默失效
        raise ServiceUnavailable(
            "当前适配器不支持工具调用探测", detail={"configured": True}
        )

    try:
        result = probe()
    except DraftProviderTimeout as exc:
        raise UpstreamFailure(f"{exc}；未完成探测", detail={"reason": "timeout"}) from exc
    except DraftProviderEmpty as exc:
        raise UpstreamFailure(f"{exc}；未完成探测", detail={"reason": "empty"}) from exc
    except DraftProviderUnavailable as exc:
        raise UpstreamFailure(str(exc), detail={"reason": "unavailable"}) from exc

    return {**result, "model": getattr(provider, "model", "")}
