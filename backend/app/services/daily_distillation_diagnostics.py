"""Allowlisted atomic-distillation diagnostics; never log exception text or model data."""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
import time


@dataclass
class AtomicDiagnostics:
    stage: str = "prepare"
    field: str | None = None
    item_ordinal: int | None = None
    response_chars: int = 0

    def at(self, stage: str, field: str | None = None, item_ordinal: int | None = None):
        self.stage, self.field, self.item_ordinal = stage, field, item_ordinal

    def failure(self, exc: Exception) -> dict:
        # HTTP status is retained only from the shared client's fixed error format.
        # Arbitrary upstream error messages can contain credentials or source text.
        status = None
        if isinstance(exc, RuntimeError):
            match = re.fullmatch(r"模型服务返回 HTTP ([1-5][0-9]{2})", str(exc))
            if match:
                status = int(match[1])
        cause = exc.__cause__
        seen = set()
        timeout = False
        while cause is not None and id(cause) not in seen:
            seen.add(id(cause))
            timeout = timeout or isinstance(cause, TimeoutError)
            cause = cause.__cause__
        if self.stage == "request":
            code = ("provider_http_error" if status else "provider_timeout"
                    if timeout or isinstance(exc, TimeoutError) else "provider_request_failed")
        elif self.stage == "parse_json":
            code = "invalid_output_json"
        elif self.field == "sources":
            code = "invalid_source_references"
        elif self.stage in {"validate_output", "validate_item"}:
            code = "invalid_output_contract"
        else:
            code = "preparation_failed"
        return {"stage": self.stage, "field": self.field, "item_ordinal": self.item_ordinal,
                "reason": code, "error_type": type(exc).__name__,
                "cause_type": type(exc.__cause__).__name__ if exc.__cause__ else None,
                "http_status": status, "response_chars": self.response_chars}

    def log_failure(self, logger, exc: Exception, *, batch_id: str,
                    conversation_id: str, started: float, message_count: int):
        payload = {"batch_id": batch_id, "conversation_id": conversation_id,
                   "elapsed_ms": round((time.monotonic() - started) * 1000),
                   "message_count": message_count, **self.failure(exc)}
        logger.warning("atomic_distillation_failed %s", json.dumps(payload, ensure_ascii=False))
