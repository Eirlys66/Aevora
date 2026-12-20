"""专用精排模型（rerank 协议）客户端。

与"让聊天模型给候选打分"是两条完全不同的路：专用 reranker 是交叉编码器，
一次请求收一对 (query, document) 列表、回一组 relevance_score，不需要提示
词、不产生输出 token、分数尺度由模型自己定。所以这里**不复用聊天适配器**，
也不做 0–1 的裁剪——裁剪会把原生尺度压扁，"阈值"就再也校准不了了。

协议按实际在用的平台核对过（硅基流动 `/v1/rerank`，与现有 embedding 同一
供应商、同一把 key）：

    请求  {"model": ..., "query": ..., "documents": [str, ...],
           "top_n": n, "return_documents": false}
    响应  {"results": [{"index": 0, "relevance_score": 0.95}, ...]}

``index`` 是请求 ``documents`` 列表的下标，``relevance_score`` 越大越相关。
所有失败都向上抛 ``RuntimeError``，由调用方决定降级——这里不猜、不兜底。
"""

from __future__ import annotations

import json
import logging
import math
import urllib.error
import urllib.request

log = logging.getLogger(__name__)

#: 单次精排请求超时：候选池最多 40 条短段，20s 足够。
DEFAULT_TIMEOUT = 20
#: 单条文档最多送多少字。交叉编码器的开销随长度线性增长，1200 字已能覆盖
#: 一段记忆正文；超长部分对相关性判断的边际贡献很低，却会成倍拉高延迟。
MAX_DOCUMENT_CHARS = 1200
#: 响应体上限：只有 id/index/score，正常不到 10KB。
MAX_RESPONSE_BYTES = 1_000_000


def endpoint(base_url: str) -> str:
    """兼容 ``.../v1``、``.../v1/chat/completions`` 与直接写 ``.../rerank``。"""
    base = str(base_url or "").rstrip("/")
    if base.endswith("/rerank"):
        return base
    if base.endswith("/chat/completions"):
        base = base[: -len("/chat/completions")]
    return base + "/rerank"


def rerank_documents(
    profile: dict[str, str],
    query: str,
    documents: list[str],
    *,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict[int, float]:
    """请求专用 reranker，返回 ``{文档下标: relevance_score}``。

    下标以**请求的 documents 顺序**为准（响应里的 ``index`` 直接就是这个
    下标，不做任何重排推断）。缺项不补 0：调用方据此判断"这个候选模型没评
    到"，和"评了 0 分"必须能区分开。
    """
    if not documents:
        return {}
    body = json.dumps({
        "model": profile["model"],
        "query": str(query or "")[:MAX_DOCUMENT_CHARS * 2],
        "documents": [str(text or "")[:MAX_DOCUMENT_CHARS] for text in documents],
        "top_n": len(documents),
        "return_documents": False,
    }, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if profile.get("api_key"):
        headers["Authorization"] = f"Bearer {profile['api_key']}"
    request = urllib.request.Request(
        endpoint(profile.get("base_url") or ""), data=body, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read(MAX_RESPONSE_BYTES).decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"重排模型返回 HTTP {exc.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError("无法连接重排模型或请求超时") from exc
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise RuntimeError("重排模型返回了无效响应") from exc

    rows = data.get("results") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise RuntimeError("重排模型返回缺少 results 数组")
    scores: dict[int, float] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        index = row.get("index")
        score = row.get("relevance_score")
        if type(index) is not int or not 0 <= index < len(documents):
            continue
        if type(score) not in {int, float} or not math.isfinite(float(score)):
            continue
        scores[index] = float(score)
    if not scores:
        raise RuntimeError("重排模型没有返回任何有效分数")
    return scores
