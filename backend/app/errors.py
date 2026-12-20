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


class StaleReference(Conflict):
    """冻结引用已失效（材料被人工/其他任务修订，或基准摘要已被更新）。

    与普通的租约冲突不同：这表示本次持有的产物基于旧版本数据，已不可发布。
    夜间执行应把对应计划单标为 invalidated（而非跳过等待重试），
    保留新版记忆待下一轮重新处理。
    """

    code = "stale_reference"


class Forbidden(AevoraError):
    status_code = 403
    code = "forbidden"


class InvalidRequest(AevoraError):
    status_code = 422
    code = "invalid_request"


class AtomicSourcesMissing(InvalidRequest):
    """原子记忆没有标注来源。

    来源不是可选装饰：没有来源就无法回溯源句、无法判定发言时间，
    也无法核对正文里的专名。宁可不发布，也不留一条无依据的记忆。
    继承 InvalidRequest（422）：这是模型产物不合约，不是服务端故障。
    """

    code = "atomic_sources_missing"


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
