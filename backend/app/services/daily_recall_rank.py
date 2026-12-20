"""RRF 融合、精排与去重（docs/26 §六、§九）。

消费 ``daily_recall_retrieval.retrieve`` 的输出，产出最终注入候选。
本模块不读库、不注入、不碰预算——版本复核与统一预算属
``daily_recall_context``（第四步）。

RRF（§六）：多路名次分融合，``score = Σ 1/(k+rank_i)``，未进入某一路结果
列表不产生该路名次分。RRF 只负责融合候选与同分决胜，不与精排模型的 0–1
分混用。关键词、向量、Cue 线索与实体/日期四路（§6.3）
共用融合与保底席位代码（``MERGE_PATHS``）。

精排（§六）：融合候选池送精排模型（角色 ``reranker``，缺档回退
``memory_processing``），输出 0–1 相关性分数与可选
``redundant_with``；记忆正文只作为不可信资料。精排失败不阻塞：按 §九
降级为 RRF 保守排序（两路共同命中优先）或单路高置信第一项兜底（是否
注入由注入侧独立阈值决定，本模块只产出带标记的候选）。

精排候选池（防单路饿死）：RRF 是共识偏好——双路共同命中即使名次靠后也
压得过单路第一（每路上限 20 时，双路垫底 2/80 > 单路第一 1/61）。专有
名词、代码名、原话这类精确命中常出现在关键词单路前列，若只取 RRF 前列
可能在进精排前就被挤掉。因此候选池 = 关键词前 ``RERANK_PROTECTED_SEATS``
∪ 向量前 ``RERANK_PROTECTED_SEATS`` ∪ RRF 序补足，总量仍 ≤
``MAX_RERANK_CANDIDATES``，成本不增。

去重（§六，依次）：

1. 相同实体、revision、段号——确定性去重只认这一条，精排前后各做一遍
   （融合结果本已按位置唯一，精排前那层是防御）；
2. **不按正文去重**：正文相同不等于同一件事。主题摘要一张里可以装好几件
   事，《杭州出差》写一句"最后我还是取消了"，《成都旅行》也写一句；同来源
   不同段落同样如此。按正文删掉等于替模型删掉另一件事，这类只能由精排结合
   上下文判语义重复（送精排的候选带 ``context_before``/``context_after``）；
3. 最新直注原子整组当轮排除——已在检索层 ``exclude_atomic_ids`` 完成；
4. 精排标记的语义重复组只保留最高分项；
5. **不做**任何"部分包含即重复"的合并：同一事实一方带额外纠正、时间
   或证据细节时不算重复——只有精排模型显式标记才进语义重复组。

精排阈值：0.65 只是当前校准产物，不是普适常量。阈值跟**这一次实际执行
的档案**走——``rerank`` 返回它真正用的阈值（reranker 档案的 ``threshold``
→ 主模型调用失败退到 ``memory_processing`` 时改用后者的 ``threshold`` →
都没有则 ``RERANK_THRESHOLD``），筛选与上下文装配都用这个返回值，不在事
后按默认档案再推算一遍；否则备用模型的 0.7 会被主模型的 0.9 筛掉，反过来
也会把本该拒绝的候选放进来。``resolve_threshold`` 只用于调用前的估算。

降级兜底：单路兜底只看**原检索通道的相关性分数**（关键词词面分／向量相
似度），挂独立阈值 ``recall_fallback_min_keyword_score`` /
``recall_fallback_min_vector_score``，未校准（None）时本轮不注入。RRF 名
次分不能当相关性证明：单路第一名必然拿满分。
"""

from __future__ import annotations

from . import memory_prompts
from . import daily_recall_rerank_api as rerank_api

import asyncio
import json
import math
import logging
import time
from collections import Counter
from typing import Any, Callable

from ..config import Settings
from ..model_profiles import get_chat_profile
from .daily_recall_shared import _json_object
from .daily_recall_index import split_passages
from . import daily_recall_diagnostics as diagnostics

log = logging.getLogger("aevora.daily.recall_rank")

#: RRF 常数 k（docs/26 §八：初始 60）。
RRF_K = 60
#: 送精排的候选上限（docs/26 §八：20）。
MAX_RERANK_CANDIDATES = 20
#: 每路保底席位：关键词/向量各自的 top 候选保证进入精排池，防 RRF
#: 共识偏好把单路强命中（专有名词、原话的精确命中）挤到池外。
RERANK_PROTECTED_SEATS = 3
#: 精排阈值（docs/26 §八：暂用 0.65，真实案例校准后才能定稿）。
RERANK_THRESHOLD = 0.65
#: 专用重排接口的独立阈值。**不是** 0.65 的换算，是实测校准出来的。
#:
#: 校准口径（2026-11-22，`BAAI/bge-reranker-v2-m3`，固定 16 条候选 × 3 个
#: 查询 × 3 次重复，逐次分差 ≤ 0.013）：
#: - 该召回的（被吓醒的 3 条）最低 0.767；无关候选最高 0.227；
#: - 空壳误召记忆（"尚未提供任何具体信息"）在三个查询下都是 0.000–0.001；
#: - 取 0.40：正例最低分之上留 0.37 余量，无关最高分之下的间隔 0.17。
#:
#: 已知不可分：同一记忆里"引用原话的那段"与"原话本身"，交叉编码器都给到
#: 0.94/0.96 —— 这不是阈值能解决的，属同记忆相邻段的取舍问题。
RERANK_API_THRESHOLD = 0.40
PROTOCOL_CHAT = "chat"
PROTOCOL_API = "api"
#: 最大注入单元（阶段一：放宽到 4）。
MAX_INJECTED_UNITS = 4

# request_model 类型：profile, messages, tools=None -> {"content": str, ...}
RequestModel = Callable[..., dict[str, Any]]


def _hit_key(hit: dict[str, Any]) -> tuple[str, str, str, int]:
    src = hit["source"]
    return (str(src["source_kind"]), str(src["entity_id"]),
            str(src["revision_id"]), int(hit["paragraph_no"]))


# ─────────────────────────────────────────────────────────────
# RRF 融合
# ─────────────────────────────────────────────────────────────


def _hit_score(hit: dict[str, Any]) -> float:
    """原检索通道的相关性分数（关键词词面分／向量相似度），缺省 0。"""
    value = hit.get("score")
    if type(value) not in {int, float} or not math.isfinite(value):
        return 0.0
    return float(value)


#: 参与 RRF 的四条提名路（§6.3 Step 2）；没有命中的通道按空列表处理。
MERGE_PATHS = ("keyword", "vector", "cue", "entity")


def rrf_merge_paths(
    hits_by_path: dict[str, list[dict[str, Any]]],
    *,
    k: int = RRF_K,
) -> list[dict[str, Any]]:
    """多路名次融合。名次从 1 起；未上榜的路不贡献名次分。

    返回按 rrf 分降序的融合候选（同分按 entity/段号决胜，保证确定性），
    每项::

        {"key", "source", "paragraph_no", "content", "rrf_score",
         "<path>_rank": int, "<path>_score": float|None,
         "paths": {"keyword"?, "vector"?, "cue"?, "entity"?}}

    同时保留每路各自的相关性分数（``keyword_score``/``vector_score``/…）：
    RRF 分只表达名次，降级兜底要判"这条到底有多相关"时只有原通道分说话。
    """
    fused: dict[tuple, dict[str, Any]] = {}
    for path in MERGE_PATHS:
        for rank, hit in enumerate(hits_by_path.get(path) or [], 1):
            key = _hit_key(hit)
            cand = fused.setdefault(key, {
                "key": key, "source": hit["source"], "paragraph_no": int(hit["paragraph_no"]),
                "content": str(hit["content"]), "rrf_score": 0.0, "paths": set(),
            })
            cand["rrf_score"] += 1.0 / (k + rank)
            cand[f"{path}_rank"] = rank
            cand[f"{path}_score"] = _hit_score(hit)
            cand["paths"].add(path)
    return sorted(
        fused.values(),
        key=lambda c: (-c["rrf_score"], c["key"][1], c["key"][3]),
    )



# ─────────────────────────────────────────────────────────────
# 精排
# ─────────────────────────────────────────────────────────────


def _rerank_profile(settings: Settings) -> tuple[dict[str, str] | None, str]:
    """精排档案：reranker 优先，缺档回退 memory_processing；都没有则 None。"""
    try:
        return get_chat_profile(settings, "reranker"), "reranker"
    except Exception as exc:  # noqa: BLE001 —— 缺档走回退链，不是故障
        diagnostics.emit("rerank_profile", role="reranker", status="unavailable",
                         **diagnostics.error_details(exc))
    try:
        return get_chat_profile(settings, "memory_processing"), "memory_processing_fallback"
    except Exception:  # noqa: BLE001
        return None, "rerank_unavailable"


def _profile_threshold(profile: dict[str, Any]) -> float | None:
    """档案里的可选 threshold 字段；缺配/无效一律返回 None（回退常量）。"""
    value = profile.get("threshold")
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if 0.0 <= number <= 1.0 else None


def rerank_protocol(profile: dict[str, Any]) -> str:
    """档案走的协议：``chat``（聊天模型打分）或 ``api``（专用 rerank 接口）。

    协议跟档案走而不是跟环境变量走：它属于"这个模型怎么调"，与 base_url /
    model 是同一类配置；写在档案里，换模型时不会忘记换协议。
    """
    value = str(profile.get("protocol") or PROTOCOL_CHAT).strip().lower()
    return PROTOCOL_API if value == PROTOCOL_API else PROTOCOL_CHAT


def _effective_threshold(profile: dict[str, Any]) -> float:
    """某个精排档案的生效阈值：档案 ``threshold`` 优先，否则按协议取常量。

    两种协议的分数尺度不同源（聊天模型打 0–1 主观分、交叉编码器给原生
    relevance），所以默认值也必须是两个：0.65 只对聊天打分有意义。
    """
    number = _profile_threshold(profile)
    if number is not None:
        return number
    return (RERANK_API_THRESHOLD if rerank_protocol(profile) == PROTOCOL_API
            else RERANK_THRESHOLD)


def resolve_threshold(settings: Settings) -> float:
    """**调用前估算**：按当前默认生效的精排档案解析阈值（与
    ``_rerank_profile`` 同一条回退链）：reranker 档案的 ``threshold`` 优先
    → memory_processing 档案的 ``threshold`` → ``RERANK_THRESHOLD`` 常量。

    阈值是模型校准的产物：不同模型的 0.65 不是同一个含义。换模型后旧
    阈值不应自动沿用，否则会出现"代码没坏、换个模型就什么都召不出来"。

    注意这不是"本次执行"的阈值：主模型失败退到备用模型后，真正该用的是
    ``rerank`` 返回的那个值。本函数只给没有 rank 结果可用的调用方兜底。
    """
    profile, _mode = _rerank_profile(settings)
    if profile is not None:
        return _effective_threshold(profile)
    return RERANK_THRESHOLD


def _position_key(cand: dict[str, Any]) -> tuple[str, str, str, int]:
    """确定性去重键：来源 + revision + 段落位置（**不掺正文**）。

    正文相同不是副本的证明。主题摘要是"一张卡里装多件事"的记忆：杭州出差
    一段"最后我还是取消了"、成都旅行也写一句，两句一字不差却是两件事。按
    正文 hash 去重等于替模型删掉另一件事，跨来源、同来源都一样。

    所以确定性去重只认"同一版本、同一段落位置被重复命中"——那才是同一个
    东西。不同位置的同文一律保留，交给精排结合上下文判语义重复
    （``redundant_with``，见 ``rerank`` 的 ``context_before/context_after``）。
    """
    src = cand["source"]
    return (str(src["source_kind"]), str(src["entity_id"]),
            str(src["revision_id"]), int(cand["paragraph_no"]))


#: 送精排时附带的前/后段字符数：够判"是不是同一件事"即可，不求完整上下文。
_NEIGHBOR_CONTEXT_CHARS = 120


def _attach_neighbors(
    pool: list[dict[str, Any]], retrieval: dict[str, Any],
) -> None:
    """给精排候选补上前/后一段（同来源），让它有依据判"同文是不是两件事"。

    一张主题摘要里可以有多件事：杭州出差一段"最后我还是取消了"、成都旅行
    也写一句，一字不差。只给正文，模型看到的就是两段一模一样的话，只能判
    重复；给上前后段才有判据。取不到来源正文（降级路径、调用方没给
    ``sources``、拆段异常）就跳过——没有上下文也比凭空猜好。
    """
    sources = retrieval.get("sources") or []
    if not sources:
        return
    bodies: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for src in sources:
        try:
            key = (str(src["source_kind"]), str(src["entity_id"]))
            bodies[key] = split_passages(src["body"])
        except Exception:  # noqa: BLE001 —— 附加上下文失败不影响排序
            log.warning("精排上下文拆段失败；entity_id=%s", src.get("entity_id"))
            continue
    for cand in pool:
        src = cand["source"]
        paras = bodies.get((str(src["source_kind"]), str(src["entity_id"])))
        if not paras:
            continue
        position = next(
            (i for i, para in enumerate(paras)
             if int(para["paragraph_no"]) == int(cand["paragraph_no"])), None)
        if position is None:
            continue
        if position:
            cand["context_before"] = str(
                paras[position - 1]["content"])[-_NEIGHBOR_CONTEXT_CHARS:]
        if position + 1 < len(paras):
            cand["context_after"] = str(
                paras[position + 1]["content"])[:_NEIGHBOR_CONTEXT_CHARS]


def _rerank_pool(
    fused: list[dict[str, Any]],
    retrieval: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """构造精排候选池：保底席位 ∪ RRF 序，精排前确定性去重。

    - 保底席位：`MERGE_PATHS` 每一路各自前 ``RERANK_PROTECTED_SEATS`` 名，
      即使被 RRF 共识偏好挤出前列也保证进入池（候选必然在 fused 里，名次由
      检索列表序给出）；没有命中的通道不占保底席位；
    - 池内按"来源 + revision + 段落位置"去重（见 ``_position_key``），保留
      先到项（席位按融合序排列，其余按 RRF 序）。**不按正文 hash 去重**：
      同一张主题摘要里两段措辞相同的话可能是两件事；融合结果本已按位置
      唯一，这一层是防御（将来若合并多版本命中，同位置重复才算真副本）；
    - 总量 ≤ ``MAX_RERANK_CANDIDATES``。

    返回 ``(pool, pre_dropped)``，pre_dropped 每项
    ``{"candidate", "reason": "duplicate_content_pre_rerank"}``。
    """
    by_key = {c["key"]: c for c in fused}
    seat_keys: set[tuple] = set()
    for path in MERGE_PATHS:
        for hit in (retrieval.get(path) or [])[:RERANK_PROTECTED_SEATS]:
            key = _hit_key(hit)
            if key in by_key:
                seat_keys.add(key)
    seats = [c for c in fused if c["key"] in seat_keys]
    rest = [c for c in fused if c["key"] not in seat_keys]
    pool: list[dict[str, Any]] = []
    pre_dropped: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, str, int]] = set()
    for cand in seats + rest:
        if len(pool) >= MAX_RERANK_CANDIDATES:
            break
        key = _position_key(cand)
        if key in seen_keys:
            pre_dropped.append({
                "candidate": cand, "reason": "duplicate_position_pre_rerank"})
            continue
        seen_keys.add(key)
        pool.append(cand)
    _attach_neighbors(pool, retrieval)
    return pool, pre_dropped


async def _rerank_via_api(
    message: str,
    pool: list[dict[str, Any]],
    profile: dict[str, Any],
    threshold: float,
) -> tuple[list[dict[str, Any]] | None, str, float]:
    """专用 rerank 接口：一次请求拿全部候选的原生 relevance_score。

    **失败不回退聊天打分。** 两条路的分数不是同一量纲：0.40 是给交叉编码器
    的原生分布校准的，聊天模型的 0–1 主观分普遍偏高，切过去等于把阈值作废、
    全量放行——比"这轮没召回"糟糕得多。所以失败只报 ``rerank_api_failed``，
    由调用方走保守检索兜底，并把降级原因写进诊断与日志。

    也不做 0–1 裁剪：裁剪会把原生尺度压扁，阈值就再也校准不了。
    """
    documents: list[str] = []
    for cand in pool:
        title = str(cand["source"].get("title") or "").strip()
        body = str(cand.get("content") or "").strip()
        documents.append(f"{title}\n{body}" if title and body else body or title)
    started = time.monotonic()
    try:
        scores = await asyncio.to_thread(
            rerank_api.rerank_documents, profile, message, documents)
    except Exception as exc:  # noqa: BLE001 —— 失败只降级，不中断聊天
        error = diagnostics.error_details(exc)
        diagnostics.emit("rerank_attempt", role="rerank_api",
                         model=profile.get("model"), status="failed",
                         failure_step="api", elapsed_ms=round((time.monotonic() - started) * 1000),
                         **error)
        log.warning("专用精排失败，降级保守检索 error=%s", error)
        return None, "rerank_api_failed", threshold
    diagnostics.emit("rerank_attempt", role="rerank_api", model=profile.get("model"),
                     status="ok", returned_rows=len(scores),
                     elapsed_ms=round((time.monotonic() - started) * 1000))
    for index, cand in enumerate(pool):
        cand["score"] = float(scores.get(index, 0.0))
        # "模型没评到"与"评了 0 分"必须能区分：前者不进候选，后者是明确拒绝。
        cand["score_valid"] = index in scores
        cand["redundant_refs"] = set()
    missing = [index + 1 for index in range(len(pool)) if index not in scores]
    diagnostics.emit("rerank_scores", role="rerank_api", threshold=threshold,
                     invalid_rows={"missing_refs": len(missing)} if missing else {},
                     missing_refs=missing, candidates=diagnostics.candidates(pool))
    return sorted(
        pool,
        key=lambda c: (-c["score"], -c["rrf_score"], c["key"][1], c["key"][3]),
    ), "rerank_api", threshold


async def rerank(
    request_model: RequestModel,
    settings: Settings,
    message: str,
    pool: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]] | None, str]:
    """精排 ``MAX_RERANK_CANDIDATES`` 个融合候选。

    返回 ``(带 score/redundant_refs 的候选列表, mode, threshold)``：
    ``threshold`` 是**这一次实际执行**的精排档案的阈值——主模型失败退到
    ``memory_processing`` 时就是备用档案的阈值，调用方的筛选与上下文装配
    必须用这个返回值，不能按默认档案再算一遍。成功时列表非空（池空则为
    空列表）；失败返回 ``(None, rerank_failed, threshold)``——调用方按
    §九 降级，不抛异常。
    """
    if not pool:
        return [], "reranker", RERANK_THRESHOLD
    profile, mode = _rerank_profile(settings)
    if profile is None:
        return None, "rerank_unavailable", RERANK_THRESHOLD
    threshold = _effective_threshold(profile)
    if rerank_protocol(profile) == PROTOCOL_API:
        # 配置了专用接口就默认走它：失败**不**退回聊天打分（见函数文档）。
        return await _rerank_via_api(message, pool, profile, threshold)
    compact = []
    for index, cand in enumerate(pool, 1):
        item = {"ref": index, "title": cand["source"]["title"],
                "source_kind": cand["source"]["source_kind"],
                "paragraph_no": int(cand["paragraph_no"]),
                "content": cand["content"][:1200]}
        # 前后段：判"同文是不是同一件事"的唯一依据；取不到就不给字段。
        if cand.get("context_before"):
            item["context_before"] = cand["context_before"]
        if cand.get("context_after"):
            item["context_after"] = cand["context_after"]
        compact.append(item)
    user_payload = {"role": "user", "content": json.dumps({
        "current_message": message[:6000], "candidates": compact,
    }, ensure_ascii=False)}
    prompt_snapshot = await asyncio.to_thread(memory_prompts.load, settings, "recall_rank")
    system_prompt = prompt_snapshot.render()

    async def _attempt(used_profile: dict[str, str], role: str) -> list[Any]:
        started = time.monotonic()
        step = "capacity"
        try:
            messages = [{"role": "system", "content": system_prompt}, user_payload]
            memory_prompts.check_capacity(used_profile, messages)
            step = "request"
            result = await asyncio.to_thread(request_model, used_profile, messages)
            step = "tool_calls"
            if result.get("tool_calls"):
                raise ValueError("重排模型返回了非预期工具调用")
            step = "json"
            parsed = _json_object(result["content"])
            step = "scores"
            rows = parsed.get("scores")
            if not isinstance(rows, list):
                raise ValueError("重排结果缺少 scores 数组")
        except Exception as exc:
            error = diagnostics.error_details(exc)
            diagnostics.emit("rerank_attempt", role=role, model=used_profile.get("model"),
                             status="failed", failure_step=step, **error,
                             elapsed_ms=round((time.monotonic() - started) * 1000))
            log.warning("召回精排请求失败 role=%s step=%s error=%s", role, step, error)
            raise
        diagnostics.emit("rerank_attempt", role=role, model=used_profile.get("model"),
                         status="ok", returned_rows=len(rows),
                         elapsed_ms=round((time.monotonic() - started) * 1000))
        return rows

    try:
        rows = await _attempt(profile, mode)
    except Exception as first_exc:  # noqa: BLE001 —— 精排失败先试回退，再降级
        # reranker 档案存在但调用失败（网络/配额/模型不支持聊天端点）：
        # 用 memory_processing 再试一次，两个都失败才降级保守排序（§九）。
        rows = None
        if mode == "reranker":
            try:
                fallback_profile = get_chat_profile(settings, "memory_processing")
            except Exception:  # noqa: BLE001
                fallback_profile = None
            if fallback_profile is not None:
                try:
                    rows = await _attempt(fallback_profile, "memory_processing_fallback")
                    mode = "memory_processing_fallback"
                    # 换模型就换阈值：分数是备用模型给的，判据也得是它的。
                    threshold = _effective_threshold(fallback_profile)
                except Exception:  # noqa: BLE001
                    rows = None
        if rows is None:
            log.warning("精排失败，降级为 RRF 保守排序 error=%s", diagnostics.error_details(first_exc))
            return None, "rerank_failed", threshold

    scores: dict[int, float] = {}
    redundant: dict[int, list[int]] = {}
    invalid = Counter()
    for row in rows:
        if not isinstance(row, dict) or type(row.get("ref")) is not int:
            invalid["invalid_ref"] += 1
            continue
        ref = row["ref"]
        if not 1 <= ref <= len(pool):
            invalid["ref_out_of_range"] += 1
            continue
        score = row.get("score")
        if type(score) not in {int, float} or not math.isfinite(score):
            invalid["invalid_score"] += 1
            continue
        if ref in scores:
            invalid["duplicate_ref"] += 1
        scores[ref] = max(0.0, min(1.0, float(score)))
        refs = row.get("redundant_with")
        if isinstance(refs, list):
            cleaned = []
            for other in refs:
                if type(other) is int and other != ref and 1 <= other <= len(pool):
                    cleaned.append(other)
            if cleaned:
                redundant[ref] = cleaned

    for index, cand in enumerate(pool, 1):
        cand["score"] = scores.get(index, 0.0)
        cand["score_valid"] = index in scores
        cand["redundant_refs"] = {
            pool[other - 1]["key"] for other in redundant.get(index, ())
        }
    diagnostics.emit("rerank_scores", role=mode, threshold=threshold,
                     prompt_revision=prompt_snapshot.revision,
                     invalid_rows=dict(invalid), missing_refs=[i for i in range(1, len(pool) + 1) if i not in scores],
                     candidates=diagnostics.candidates(pool))
    return sorted(
        pool,
        key=lambda c: (-c["score"], -c["rrf_score"], c["key"][1], c["key"][3]),
    ), mode, threshold


# ─────────────────────────────────────────────────────────────
# 去重（§六 1/2/4/5；3 在检索层）
# ─────────────────────────────────────────────────────────────


def dedupe(scored: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """对已打分候选去重，返回 ``(kept, dropped)``。输入按分数降序。

    dropped 每项 ``{"candidate", "reason"}``，reason ∈
    ``duplicate_position``（同实体/revision/段号，见 ``_position_key``）/
    ``redundant``（精排标记的语义重复组，组内只留最高分项）。**正文相同
    不在这里删**：主题摘要一张里可以有多件事，措辞碰巧一样；同来源不同
    段落、跨来源都是如此，只有精排按上下文能判是否同一件事。
    """
    ordered = sorted(
        scored, key=lambda c: (-c["score"], -c["rrf_score"], c["key"][1], c["key"][3]))
    kept: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    seen_keys: set[tuple] = set()
    for cand in ordered:
        key = cand["key"]
        if key in seen_keys:
            dropped.append({"candidate": cand, "reason": "duplicate_position"})
            continue
        # 语义重复组：双向判定——我标了已保留项，或已保留项标了我。
        if any(key in other.get("redundant_refs", set())
               or other["key"] in cand.get("redundant_refs", set()) for other in kept):
            dropped.append({"candidate": cand, "reason": "redundant"})
            continue
        kept.append(cand)
        seen_keys.add(key)
    return kept, dropped


def select(
    kept: list[dict[str, Any]],
    *,
    threshold: float = RERANK_THRESHOLD,
    max_units: int = MAX_INJECTED_UNITS,
) -> list[dict[str, Any]]:
    """按精排阈值与注入单元数选出最终候选（kept 已按分数降序）。

    **入选要同时满足"评分有效"与"达到阈值"。** 专用精排按下标回填分数，
    接口漏评的候选会被标成 ``score_valid=False``、分数留 0；只比分数的话，
    阈值一旦被配成 0（校准后可能合法）就会把"模型根本没评"的候选全放进来，
    等于按 0 分当成"相关"（审计 P2-6）。缺这个标记的旧调用按有效处理。
    """
    return [
        c for c in kept
        if c.get("score_valid", True) and c["score"] >= threshold
    ][:max_units]


#: 单路兜底门槛：按通道取原检索分，不共用精排阈值（§九）。
_SINGLE_PATH_GATE = {
    "keyword": "recall_fallback_min_keyword_score",
    "vector": "recall_fallback_min_vector_score",
}


def _single_path_threshold(settings: Settings, path: str) -> float | None:
    """原通道兜底门槛；未配置/无效一律 None（= 未校准，本轮不注入）。"""
    value = getattr(settings, _SINGLE_PATH_GATE[path], None)
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if 0.0 <= number <= 1.0 else None


def conservative_fallback(
    settings: Settings,
    fused: list[dict[str, Any]],
    retrieval: dict[str, Any],
    *,
    max_units: int | None = MAX_INJECTED_UNITS,
) -> list[dict[str, Any]]:
    """精排不可用时的 §九 保守选择（在 rrf_merge_paths 的输出上执行）。

    - 有两条以上路都有命中：只保留被至少两路共同命中的候选，按 RRF 序优先
      共同命中第一项，最多 max_units 个（打 ``conservative_rrf`` 标记）；
      无共同命中 → 空。
    - 只剩单路：该通道最高分项可作兜底候选（打 ``single_path_fallback``
      标记，**最多 1 个**），但必须过**原通道相关性门槛**——
      ``recall_fallback_min_keyword_score`` / ``recall_fallback_min_vector_score``。
      门槛未校准（None）就不注入：RRF 名次分只说明"在这一路里排第一"，
      单路第一永远拿满分，拿它当门槛等于把最不相关的那条也放进来。
      Cue/实体路没有校准过的门槛，单路时一律不注入（宁缺不噪）。
    """
    active = [path for path in MERGE_PATHS if retrieval.get(path)]
    if len(active) >= 2:
        common = [c for c in fused if len(c["paths"]) >= 2]
        if not common:
            return []
        sliced = common if max_units is None else common[:max_units]
        return [{**c, "selection": "conservative_rrf"} for c in sliced]
    if not fused:
        return []
    # 只剩单路时，"哪条进 fused"完全由那一路决定，所以门槛也必须用那一路
    # 自己的分数（关键词词面分 / 向量相似度），不能用融合后的名次分。
    path = next((name for name in ("vector", "keyword") if retrieval.get(name)), None)
    if path is None:
        return []
    gate = _single_path_threshold(settings, path)
    top = fused[0]
    if gate is None:
        return []
    native = top.get(f"{path}_score")
    if native is None or float(native) < gate:
        return []
    return [{**top, "selection": "single_path_fallback"}]


# ─────────────────────────────────────────────────────────────
# 顶层编排
# ─────────────────────────────────────────────────────────────


async def rank(
    request_model: RequestModel,
    settings: Settings,
    *,
    message: str,
    retrieval: dict[str, Any],
    threshold: float | None = None,
    max_units: int = MAX_INJECTED_UNITS,
) -> dict[str, Any]:
    """``retrieve`` 输出 → RRF → 精排池 → 精排 → 去重 → 选择。

    ``threshold=None`` 时用**本次实际执行**的精排档案阈值（``rerank`` 的
    第三个返回值）；显式传入则覆盖，用于测试与外部固定判据。

    返回::

        {"fused_count", "rerank_mode", "mode",                # 观测
         "rerank_threshold",                                  # 实际使用的阈值
         "selected": [...],                                   # 本轮候选（≤ max_units）
         "candidates": [...],                                 # 交给注入侧复核的全序候选
         "kept": [...], "dropped": [...],                     # 去重观测
         "pool": [...]}                                       # 融合候选（精排成功时已带分）

    ``candidates`` 与 ``selected`` 的区别：注入前版本复核会丢弃失效候选并
    补下一名，只给 ``selected`` 就没有下一名可补。精排成功时 ``candidates``
    是去重后的全序（含低于阈值的，由装配侧按阈值再过一遍）；降级时就是
    兜底选出的那几个。
    任何失败都不抛出：精排失败走保守兜底，聊天不因召回中断。
    """
    fused = rrf_merge_paths({path: retrieval.get(path) or [] for path in MERGE_PATHS})
    explicit = threshold is not None
    # 调用前只能估算：真正的阈值由 rerank 按"这一次实际执行的档案"给出。
    estimated = threshold if explicit else resolve_threshold(settings)
    result: dict[str, Any] = {
        "fused_count": len(fused),
        "mode": retrieval["mode"],
        "rerank_mode": None,
        "rerank_threshold": estimated,
        "selected": [],
        "candidates": [],
        "kept": [],
        "dropped": [],
        "pool": fused,
    }
    if not fused:
        return result

    pool, pre_dropped = _rerank_pool(fused, retrieval)
    diagnostics.emit("rerank_pool", fused_count=len(fused), candidates=diagnostics.candidates(pool),
                     excluded_from_pool=[list(c["key"]) for c in fused if c not in pool][:40])
    scored, rerank_mode, used_threshold = await rerank(
        request_model, settings, message, pool)
    if explicit:
        used_threshold = threshold
    result["rerank_mode"] = rerank_mode
    result["rerank_threshold"] = used_threshold
    result["dropped"] = list(pre_dropped)
    if scored is not None:
        kept, dropped = dedupe(scored)
        result["kept"] = kept
        result["dropped"] = pre_dropped + dropped
        result["selected"] = select(kept, threshold=used_threshold, max_units=max_units)
        result["candidates"] = kept
        result["mode"] = f"{retrieval['mode']}+rerank"
    else:
        # 降级路径同样要过确定性去重（段号/正文 hash）：这两层不依赖精排
        # 输出，跳过会把一字不差的重复候选送进保守选择。语义层依赖精排
        # 标记，本分支自然不生效（score 用 RRF 分代替精排分排序）。注意
        # 降级对全量 fused 去重（不受精排池截断影响），已包含精排前的
        # hash 去重层，pre_dropped 不再重复计入。
        deduped, dd_dropped = dedupe(
            [{**c, "score": c["rrf_score"]} for c in fused])
        result["kept"] = deduped
        result["dropped"] = dd_dropped
        fallback_candidates = conservative_fallback(settings, deduped, retrieval, max_units=None)
        result["selected"] = fallback_candidates[:max_units]
        # 降级时兜底项自带 selection 标记，装配侧据此跳过阈值判断；
        # candidates 保留全量双路共同命中，供装配侧正文去重/复核后顺位补位（最终仍受 max_units 约束）。
        result["candidates"] = fallback_candidates
        result["mode"] = f"{retrieval['mode']}+degraded"
    diagnostics.emit("rank_result", mode=result["mode"], rerank_mode=rerank_mode,
                     threshold=used_threshold, candidates=diagnostics.candidates(result["candidates"]),
                     dropped=[{"key": list(row["candidate"]["key"]), "reason": row["reason"]}
                              for row in result["dropped"]][:40])
    return result
