"""提案起草模型的适配层。

**为什么单独一层，而不是复用日常区的 ``model_profiles``**

日常区那套是"五个角色 + 私有 JSON 文件存凭证"，面向长期聊天。工作区起草
只需要一件事：给定一段文本，拿回一个 JSON 字符串。两者需求不同，混用会带来
三个具体问题：

1. 改工作区配置就会改到日常区行为——本阶段明确禁止；
2. 日常区的凭证写在 ``data/model_profiles.json``，而本阶段要求起草凭证
   只从环境变量取、不落盘；
3. 起草只需要一个模型，硬塞进五角色体系会让"到底在用哪个模型"变模糊。

所以这里是**完全独立**的一层，只认 ``AEVORA_DRAFTER_*`` 四个环境变量。

**凭证的处理纪律（三条，都不许破）**

- 只从 ``settings`` 读取，不写回任何文件、数据库、事件或日志；
- 任何异常消息里**不得拼接 api_key**——上游报错体也不回传，因为报错体
  可能回显请求头；
- 对外只暴露 ``model`` 名字，不暴露 ``base_url`` 与凭证是否存在。

**这一层不做的事**

不组装 prompt、不校验输出、不碰数据库。它只负责"把两段文本发出去，
把返回的一段文本拿回来"，失败时抛分类清晰的异常。业务判断全在
:mod:`app.services.proposal_drafts`，这样测试可以直接换掉这一层。
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlparse

from .. import drafter_profile
from ..config import Settings


class DraftProviderError(Exception):
    """适配层异常基类。消息可直接展示给用户，**不得含凭证**。"""


class DraftProviderNotConfigured(DraftProviderError):
    """三要素（base_url / model / api_key）没配齐。"""


class DraftProviderTimeout(DraftProviderError):
    """连接或读取超时。"""


class DraftProviderUnavailable(DraftProviderError):
    """连不上、HTTP 非 2xx、响应不是合法 JSON。"""


class DraftProviderEmpty(DraftProviderError):
    """调用成功但模型返回了空内容。"""


@dataclass(frozen=True)
class DraftPrompt:
    """一次起草请求的输入。纯文本，不含任何路径或凭证。"""

    system: str
    user: str


class DraftProvider(Protocol):
    """适配层契约。测试用它注入 mock，生产用它接 OpenAI 兼容接口。"""

    model: str

    def complete(self, prompt: DraftPrompt) -> str:
        """返回模型输出的原始文本。失败抛 :class:`DraftProviderError`。"""
        ...

    def converse(self, system: str, messages: list[dict[str, str]]) -> str:
        """多轮对话：``messages`` 是 ``[{"role": "user"|"assistant", "content": ...}]``。

        与 :meth:`complete` 的区别只是"输入是对话而不是两段文本"，
        以及温度更高（讨论要像人说话，不是要结构稳定）。
        """
        ...


# 工具能力探测用的一次性玩具：无参数、无副作用、不需要模型理解业务。
# 名字刻意取得直白——模型漏调用时，多半是把"调用工具"当成"介绍工具"。
PROBE_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "get_server_time",
        "description": "读取服务器当前时间。",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
}

PROBE_PROMPT = (
    "请调用 get_server_time 工具获取当前时间。"
    "只发起工具调用，不要用文字回答，也不要解释。"
)


def _validated_base_url(raw: str) -> str:
    """校验接口地址并返回去掉尾部斜杠的版本。

    规则与日常区那套保持一致，但独立实现——不 import 那边的模块，
    免得将来改日常区时把工作区一起带崩。
    """
    base_url = (raw or "").strip().rstrip("/")
    if not base_url or len(base_url) > 500:
        raise DraftProviderNotConfigured(
            "草案模型接口地址为空或超过 500 字符（AEVORA_DRAFTER_BASE_URL）"
        )
    parsed = urlparse(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise DraftProviderNotConfigured("AEVORA_DRAFTER_BASE_URL 必须是有效的 HTTP 或 HTTPS 地址")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise DraftProviderNotConfigured(
            "AEVORA_DRAFTER_BASE_URL 不得包含凭据、查询参数或片段"
        )
    if parsed.scheme != "https" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise DraftProviderNotConfigured("非本机模型服务必须使用 HTTPS")
    return base_url


def _convert_http_error(exc: urllib.error.HTTPError) -> DraftProviderUnavailable:
    """把 ``HTTPError`` 翻成对外异常，并**关闭它自带的响应体**。

    ``HTTPError`` 不只是一个错误码，它是个**带未读 ``fp`` 的响应对象**。
    直接 ``raise ... from None`` 把它扔掉，socket 要等 GC 才回收；上游持续
    报错（key 错、5xx、限流）时这些连接会攒着，最终把本机 fd 吃满。
    这里显式 close，不依赖回收时机。

    响应体既不读也不回传：它可能回显请求内容，甚至回显 ``Authorization``。
    所以对外只说状态码。
    """
    status = exc.code
    try:
        exc.close()
    except OSError:  # pragma: no cover - 关闭失败不该盖住真正的上游错误
        pass
    return DraftProviderUnavailable(f"草案模型返回 HTTP {status}")


def _message_content(body: dict[str, Any]) -> str:
    """从 ``chat/completions`` 响应里取出正文。

    起草与讨论共用：这两条路对"什么算有效回复"的判定必须一致，
    否则会出现"起草能过、讨论报空"这种只有换模型才暴露的错位。
    """
    try:
        choice = body["choices"][0]
        content = choice["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise DraftProviderUnavailable("草案模型响应缺少 choices[0].message.content") from exc

    if not isinstance(content, str) or not content.strip():
        # 有些推理模型会先回一段 `reasoning_content` 而把 content 留空；
        # 那种情况按"没说话"处理，不能把推理过程当成回复显示给用户。
        raise DraftProviderEmpty("草案模型返回了空内容")
    return content


class OpenAICompatibleDraftProvider:
    """OpenAI ``/chat/completions`` 兼容实现。

    只用标准库 ``urllib``：这台机器是 2 核 3.6G，为了一个 HTTP 请求再引
    ``httpx``/``openai`` 不划算，也扩大依赖面。
    """

    def __init__(self, *, base_url: str, model: str, api_key: str, timeout: int = 60) -> None:
        self.base_url = _validated_base_url(base_url)
        self.model = (model or "").strip()
        if not self.model or len(self.model) > 200:
            raise DraftProviderNotConfigured(
                "草案模型名称为空或超过 200 字符（AEVORA_DRAFTER_MODEL）"
            )
        if not (api_key or "").strip():
            raise DraftProviderNotConfigured("草案模型缺少 API Key（AEVORA_DRAFTER_API_KEY）")
        # 凭证只存在这个私有属性里，不参与 repr、不进日志。
        self._api_key = api_key.strip()
        self.timeout = int(timeout)

    def __repr__(self) -> str:  # pragma: no cover - 只为防止调试时意外打印凭证
        return f"OpenAICompatibleDraftProvider(model={self.model!r}, timeout={self.timeout})"

    def _endpoint(self) -> str:
        if self.base_url.endswith("/chat/completions"):
            return self.base_url
        return f"{self.base_url}/chat/completions"

    def _post(self, payload: dict[str, Any], *, timeout: int | None = None) -> dict[str, Any]:
        """发一次 ``chat/completions``，返回解析后的 JSON 体。

        起草与工具探测共用这一条路径：HTTP 细节（不跟随重定向、1 MiB 上限、
        错误归类）只写一遍，免得探测那条悄悄漏掉某项保护。
        """
        request = urllib.request.Request(
            self._endpoint(),
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Authorization": f"Bearer {self._api_key}",
            },
        )

        effective_timeout = int(timeout or self.timeout)

        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            """不跟随重定向。

            跟随重定向会把 ``Authorization`` 头带去新的主机，而新主机由
            上游决定——等于把凭证交给了对方指定的地址。
            """

            def redirect_request(self, req, fp, code, msg, response_headers, new_url):
                return None

        try:
            opener = urllib.request.build_opener(_NoRedirect)
            with opener.open(request, timeout=effective_timeout) as response:
                # 上限 1 MiB：正常响应几 KB，超过就是对方在灌垃圾。
                raw = response.read(1_048_577)
        except urllib.error.HTTPError as exc:
            # 翻成对外异常时顺手 close（见 _convert_http_error）；不回传响应体。
            raise _convert_http_error(exc) from None
        except TimeoutError as exc:
            raise DraftProviderTimeout(
                f"草案模型在 {effective_timeout} 秒内没有返回"
            ) from exc
        except (urllib.error.URLError, OSError) as exc:
            # URLError.reason 可能是 timeout，归一到超时语义。
            if isinstance(getattr(exc, "reason", None), TimeoutError):
                raise DraftProviderTimeout(
                    f"草案模型在 {effective_timeout} 秒内没有返回"
                ) from exc
            raise DraftProviderUnavailable("无法连接草案模型服务") from exc

        if len(raw) > 1_048_576:
            raise DraftProviderUnavailable("草案模型响应超过 1 MiB，已拒绝")

        try:
            body = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise DraftProviderUnavailable("草案模型返回了非 JSON 响应") from exc
        if not isinstance(body, dict):
            raise DraftProviderUnavailable("草案模型返回了非对象 JSON")
        return body

    def complete(self, prompt: DraftPrompt) -> str:
        body = self._post(
            {
                "model": self.model,
                "messages": [
                    {"role": "system", "content": prompt.system},
                    {"role": "user", "content": prompt.user},
                ],
                # 低温度：起草要的是稳定结构，不是创意。
                "temperature": 0.2,
                "stream": False,
            }
        )
        return _message_content(body)

    def converse(self, system: str, messages: list[dict[str, str]]) -> str:
        """多轮对话回复（讨论区用）。

        三条刻意的差别：

        1. 温度 0.7——讨论要像人在说话，"结构稳定"在这里是缺点；
        2. ``max_tokens`` 1200——防止一次回复刷满几十 KB 写进库；
        3. **不带 tools**。讨论回合不给模型任何工具，它只能说话。
           所以"讨论里模型说的要做什么"永远不等于"它做了什么"。
        """
        payload = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, *messages],
            "temperature": 0.7,
            "max_tokens": 1200,
            "stream": False,
        }
        return _message_content(self._post(payload))

    def probe_tool_calling(self) -> dict[str, Any]:
        """探测这个模型/接口**是否会返回 tool_calls**。

        做法是最小有害的一次调用：给一个无参数、无副作用的玩具工具，
        让模型"调用它"。模型真的回了 ``tool_calls`` 就算支持。

        三点必须说清楚：

        1. 这里**不执行**工具，只看模型有没有发出调用意图；
        2. 探测结果与起草流程无关——起草时根本没给模型任何工具，
           所以"支持工具调用"不代表草稿会用到它；
        3. 有些兼容接口收到 ``tools`` 会直接 400，那说明不支持，
           但那会以 502 ``unavailable`` 呈现，不会伪装成"不支持"——
           两者对排障意义不同。
        """
        started = time.monotonic()
        # 探测给 30 秒上限：用户点按钮在等，不该跟着 180 秒的起草超时一起等。
        body = self._post(
            {
                "model": self.model,
                "messages": [{"role": "user", "content": PROBE_PROMPT}],
                "tools": [PROBE_TOOL],
                "tool_choice": "auto",
                "temperature": 0,
                "stream": False,
            },
            timeout=min(self.timeout, 30),
        )
        latency_ms = int((time.monotonic() - started) * 1000)

        try:
            choice = body["choices"][0]
        except (KeyError, IndexError, TypeError) as exc:
            raise DraftProviderUnavailable("草案模型响应缺少 choices[0]") from exc
        if not isinstance(choice, dict):
            raise DraftProviderUnavailable("草案模型响应格式异常")

        message = choice.get("message")
        message = message if isinstance(message, dict) else {}
        raw_calls = message.get("tool_calls")
        names: list[str] = []
        if isinstance(raw_calls, list):
            for call in raw_calls:
                if not isinstance(call, dict):
                    continue
                function = call.get("function")
                if isinstance(function, dict):
                    name = function.get("name")
                    if isinstance(name, str) and name.strip():
                        names.append(name.strip())
                    elif isinstance(name, str):
                        names.append("（空名称）")

        content = message.get("content")
        finish_reason = choice.get("finish_reason")
        return {
            "supported": bool(names),
            "latency_ms": latency_ms,
            "finish_reason": finish_reason if isinstance(finish_reason, str) else None,
            "tool_calls": names,
            # 预览只为让人判断"是没支持，还是答非所问"，截断到 200 字符。
            "content_preview": content[:200] if isinstance(content, str) else "",
        }


def build_provider(settings: Settings) -> DraftProvider:
    """按**当前生效**配置构造适配器（界面配置优先，环境变量兜底）。

    刻意**不提供**"回退到日常区配置"的分支：那会让"配了没配"变得不可预测，
    也会在无人察觉的情况下用日常区的凭证替工作区付账。
    """
    current = drafter_profile.effective(settings)
    if current["source"] == "none":
        missing = [
            name
            for name, value in (
                ("AEVORA_DRAFTER_BASE_URL", current["base_url"]),
                ("AEVORA_DRAFTER_MODEL", current["model"]),
                ("AEVORA_DRAFTER_API_KEY", current["api_key"]),
            )
            if not (value or "").strip()
        ]
        raise DraftProviderNotConfigured(
            "提案起草模型尚未配置，缺少：" + "、".join(missing)
            + "；可在工作区「模型配置」里保存，或设置上述环境变量"
        )
    return OpenAICompatibleDraftProvider(
        base_url=current["base_url"],
        model=current["model"],
        api_key=current["api_key"],
        timeout=current["timeout_seconds"],
    )
