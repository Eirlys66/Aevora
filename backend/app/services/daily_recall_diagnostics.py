"""Bounded per-request recall trace, without messages, bodies, vectors or secrets.

ContextVar follows asyncio.to_thread; simultaneous chats never share a trace.
Call sites provide only explicit metadata, not upstream exception/response text.
"""
from contextlib import contextmanager
from contextvars import ContextVar
import re

_trace: ContextVar[list | None] = ContextVar("recall_diagnostics", default=None)
MAX_STAGES = 16


@contextmanager
def capture():
    rows = []
    token = _trace.set(rows)
    try:
        yield rows
    finally:
        _trace.reset(token)


def emit(stage, **metadata):
    rows = _trace.get()
    if rows is not None and len(rows) < MAX_STAGES:
        rows.append({"stage": stage, **metadata})


def error_details(exc):
    # Only recognize our adapter's fixed HTTP error template. Arbitrary
    # exceptions may contain Authorization, URLs, user text or upstream bodies.
    result = {"error_type": type(exc).__name__}
    match = re.fullmatch(r"(?:模型服务|向量模型|重排模型)返回 HTTP ([1-5][0-9]{2})",
                         str(exc))
    if match:
        result["http_status"] = int(match[1])
    return result


def candidates(rows, *, limit=40):
    result = []
    for rank, row in enumerate(rows[:limit], 1):
        src = row["source"]
        item = {"key": [src["source_kind"], src["entity_id"], src["revision_id"],
                        row["paragraph_no"]], "rank": rank}
        for key in ("score", "rrf_score", "keyword_score", "vector_score",
                    "cue_score", "entity_score", "keyword_rank", "vector_rank",
                    "cue_rank", "entity_rank", "score_valid", "selection"):
            if key in row:
                item[key] = row[key]
        # 四路命中情况：面板要能看出这条是"哪几路都提名了"还是单路。
        paths = row.get("paths")
        if paths:
            item["paths"] = sorted(str(path) for path in paths)
        result.append(item)
    return result


# ─────────────────────────────────────────────────────────────
# 诊断契约 v3：Debug 面板读的那份载荷
# ─────────────────────────────────────────────────────────────

#: 契约版本。字段只增不改语义；面板按 stage 名渲染，认不出就只显示名字。
TRACE_VERSION = 3
#: 单条诊断串上限：id/原因/模型名都远短于此，超长说明塞进了别的东西。
MAX_FIELD_CHARS = 80
#: 一次 trace 保留的 stage 上限。
MAX_TRACE_STAGES = 24

_CANDIDATE_FIELDS = (
    "rank", "score", "rrf_score", "keyword_score", "vector_score", "cue_score",
    "entity_score", "keyword_rank", "vector_rank", "cue_rank", "entity_rank",
    "selection", "score_valid",
)
#: 逐条去向行：四路分数 + 精排分 + 本轮阈值 + 结论 + 身份（key 里的
#: 来源/实体/修订/段号，以及标题）。没有身份行，面板的分数对不上具体候选。
_DECISION_FIELDS = (
    "decision", "threshold", "score", "rrf_score", "keyword_score", "vector_score",
    "cue_score", "entity_score", "paths", "title",
)
_DROP_FIELDS = ("reason", "source_kind", "entity_id")
_SURFACED_FIELDS = ("atomic_memory_id", "revision_id", "surfaced_by", "score", "tokens")
_T0_FIELDS = ("atomic_memory_id", "revision_id", "message_id", "role", "ordinal", "tokens")

#: 每个 stage 允许出现在面板里的字段。**没列出的字段一律不进载荷**——
#: 这是"严禁泄露 private/正文"的硬保证：不靠"我们不会往里塞正文"的自觉，
#: 靠白名单。未知 stage 只保留名字。
_STAGE_FIELDS = {
    "router": ("status", "recall", "error_type", "http_status"),
    "embedding": ("status", "model", "shared", "elapsed_ms", "query_dimensions",
                  "examined_rows", "current_rows", "invalid_vectors",
                  "dimension_mismatches", "input_chars", "context_mode",
                  "context_turns"),
    "retrieval": ("vector_mode", "source_count", "keyword", "vector", "cue", "entity",
                  "dropped_sources"),
    "rerank_profile": ("role", "status", "error_type", "http_status"),
    "rerank_attempt": ("role", "model", "status", "failure_step", "returned_rows",
                       "elapsed_ms", "error_type", "http_status"),
    "rerank_pool": ("fused_count", "candidates", "excluded_from_pool"),
    "rerank_scores": ("role", "threshold", "prompt_revision", "invalid_rows",
                      "missing_refs", "candidates"),
    "rank_result": ("mode", "rerank_mode", "threshold", "candidates", "dropped"),
    "surface": ("mode", "surfaced", "dropped"),
    "t0": ("mode", "items", "dropped", "budget", "tokens"),
    "injection": ("max_chars", "injected", "dropped", "decisions"),
    # 直注发生在召回之外（最新组直注的已注入原子记忆；memory_count 是旧架构
    # 的历史 T1 直注计数，新链路恒为空），单独一层才看得出"这轮模型到底看到了什么"。
    "direct": ("memory_count", "atomic_count", "memory_ids", "atomic_ids"),
    # 实际发送：复核之后的三层内容，与落库快照同源。
    "sent": ("surface_count", "t0_count", "recall_count", "surface_chars",
             "t0_chars", "recall_chars", "total_chars", "surface_ids", "t0_ids",
             "recall_ids"),
    "failed": ("error_type", "http_status"),
}

_CANDIDATE_LISTS = ("keyword", "vector", "cue", "entity", "injected", "candidates")
_DROP_LISTS = ("dropped", "dropped_sources")
#: 纯 id 列表：只保留短串，长度早已由写入侧截断。
_ID_LISTS = ("memory_ids", "atomic_ids", "surface_ids", "t0_ids", "recall_ids")


def _scalar(value):
    if isinstance(value, bool) or isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        return value[:MAX_FIELD_CHARS]
    return None


def _candidate(row) -> dict | None:
    if not isinstance(row, dict):
        return None
    item: dict = {}
    if isinstance(row.get("key"), list):
        item["key"] = [str(part)[:MAX_FIELD_CHARS] for part in row["key"][:4]]
    for field in _CANDIDATE_FIELDS:
        if field in row:
            value = _scalar(row[field])
            if value is not None:
                item[field] = value
    if isinstance(row.get("paths"), list):
        item["paths"] = sorted(str(path)[:20] for path in row["paths"][:4])
    return item or None


def _decision(row) -> dict | None:
    if not isinstance(row, dict):
        return None
    item: dict = {}
    if isinstance(row.get("key"), list):
        item["key"] = [str(part)[:MAX_FIELD_CHARS] for part in row["key"][:4]]
    for field in _DECISION_FIELDS:
        if field not in row:
            continue
        value = row[field]
        if field == "paths" and isinstance(value, list):
            item["paths"] = sorted(str(path)[:20] for path in value[:4])
            continue
        scalar = _scalar(value)
        if scalar is not None:
            item[field] = scalar
    return item or None


def _pick(row, fields) -> dict | None:
    if not isinstance(row, dict):
        return None
    item = {field: _scalar(row[field]) for field in fields if field in row}
    item = {key: value for key, value in item.items() if value is not None}
    return item or None


def contract_stage(stage) -> dict | None:
    """把一个诊断 stage 收敛成契约 v3 的形状；认不出的字段直接丢掉。"""
    if not isinstance(stage, dict):
        return None
    name = str(stage.get("stage") or "")[:40]
    if not name:
        return None
    result: dict = {"stage": name}
    allowed = _STAGE_FIELDS.get(name)
    if not allowed:
        return result
    for field in allowed:
        if field not in stage:
            continue
        value = stage[field]
        if field in _CANDIDATE_LISTS:
            rows = [item for item in (_candidate(row) for row in (value or [])[:40]) if item]
            result[field] = rows
        elif field in _DROP_LISTS:
            rows = [item for item in (_pick(row, _DROP_FIELDS) for row in (value or [])[:40]) if item]
            result[field] = rows
        elif field == "surfaced":
            rows = [item for item in (_pick(row, _SURFACED_FIELDS) for row in (value or [])[:20]) if item]
            result[field] = rows
        elif field == "decisions":
            rows = [item for item in (_decision(row) for row in (value or [])[:40]) if item]
            result[field] = rows
        elif field in _ID_LISTS:
            result[field] = [str(item)[:MAX_FIELD_CHARS] for item in (value or [])[:40]]
        elif field == "items":
            rows = [item for item in (_pick(row, _T0_FIELDS) for row in (value or [])[:20]) if item]
            result[field] = rows
        elif field == "excluded_from_pool":
            result[field] = [list(map(str, keys))[:4] for keys in (value or [])[:20]
                             if isinstance(keys, list)]
        elif field == "missing_refs":
            result[field] = [int(ref) for ref in (value or [])[:40]
                             if isinstance(ref, int) and not isinstance(ref, bool)]
        elif field == "invalid_rows":
            result[field] = {str(key)[:40]: int(count)
                             for key, count in list((value or {}).items())[:10]
                             if isinstance(count, int) and not isinstance(count, bool)}
        else:
            scalar = _scalar(value)
            if scalar is not None:
                result[field] = scalar
    return result


def contract(payload) -> dict | None:
    """把一条 ``daily.memory_recall.diagnostics`` 事件收敛成面板载荷。"""
    if not isinstance(payload, dict):
        return None
    stages = payload.get("stages")
    if not isinstance(stages, list):
        stages = []
    return {
        "engine": _scalar(payload.get("engine")),
        "version": TRACE_VERSION,
        "query_chars": _scalar(payload.get("query_chars")),
        "stages": [item for item in (contract_stage(stage) for stage in stages[:MAX_TRACE_STAGES])
                   if item],
    }
