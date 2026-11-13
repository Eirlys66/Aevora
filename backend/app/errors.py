"""业务错误类型。

路由层把它们翻译成 HTTP 状态码；服务层只管抛，不关心渲染。
"""

from __future__ import annotations


class AevoraError(Exception):
    status_code = 400
    code = "aevora_error"

    def __init__(self, message: str, *, detail: dict | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.detail = detail or {}

    def to_payload(self) -> dict:
        return {"error": {"code": self.code, "message": self.message, "detail": self.detail}}


class NotFound(AevoraError):
    status_code = 404
    code = "not_found"


class Conflict(AevoraError):
    status_code = 409
    code = "conflict"


class Forbidden(AevoraError):
    status_code = 403
    code = "forbidden"


class InvalidRequest(AevoraError):
    status_code = 422
    code = "invalid_request"


class PayloadTooLarge(AevoraError):
    """产物超过上传上限。

    单独一个 413 而不是 422：前端要能区分"这个名字不合法"和"这个文件太大"，
    后者可以提示换文件，前者需要改名。
    """

    status_code = 413
    code = "payload_too_large"

    def __init__(self, message: str, *, max_bytes: int) -> None:
        super().__init__(message, detail={"max_bytes": max_bytes})


class NotImplementedYet(AevoraError):
    status_code = 501
    code = "not_implemented"


class ServiceUnavailable(AevoraError):
    status_code = 503
    code = "service_unavailable"


class UpstreamFailure(AevoraError):
    status_code = 502
    code = "model_provider_failed"


class DailyAckRequired(AevoraError):
    """发消息前需要「每日首次确认」。

    用 409 + 专用 code，而不是 200 里塞个布尔：前端必须显式处理，
    不能因为忘了解析字段就把消息悄悄发出去。
    """

    status_code = 409
    code = "daily_ack_required"

    def __init__(self, *, authorization_id: str, prompt: str, day: str) -> None:
        super().__init__(
            prompt,
            detail={
                "requires_daily_ack": True,
                "authorization_id": authorization_id,
                "prompt": prompt,
                "day": day,
            },
        )
