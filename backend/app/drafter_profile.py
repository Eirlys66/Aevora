"""工作区「提案起草模型」的配置：界面可改，凭证只落在服务端私有文件里。

**为什么单独一个文件，不复用日常区的 ``model_profiles.json``**

那份是日常聊天用的（五个角色），这份只有一个"提案起草"配置。共用会让
"改工作区配置"改到日常区聊天，反过来也一样——本阶段明确禁止改动日常区行为。
写入方式沿用同一套规矩（``0600`` + 临时文件 + 原子替换），但文件、字段、
校验各自独立。

**优先级：界面保存的配置 > 环境变量**

用户要能在界面上随时换模型，所以界面配置优先。``AEVORA_DRAFTER_*`` 仍然有效，
作用有两个：

1. 全新机器上不必先进界面就能用（部署脚本可以直接预制）；
2. 界面配置被删掉时的兜底。

``effective()`` 是起草与工具探测的唯一解析入口，否则会出现"列表按界面配置拉、
起草按环境变量发"这种错位，且极难发现。

**唯一的例外是拉模型列表**（``listing_target()``）：它不能要求"模型已选"。
拉列表本来就是"还不知道模型叫什么"的时候用的，若也要求模型齐备，界面会陷入
死循环——没模型 → 拉不到列表 → 仍然没模型。所以那一处只解析地址与密钥，
且同样**只认界面保存 > 环境变量**这一条优先序。

**凭证**

``api_key`` 只写 ``data/drafter_profile.json``（``0600``），对外一律只报
``credential_configured: true/false``。不回显、不进日志、不进异常消息——
``errors`` 里的文案只说"哪个字段有问题"，不说值。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .config import Settings
from .errors import InvalidRequest, UpstreamFailure
# 复用日常区那个原子写入器：0600 + fsync + os.replace 这套细节重复实现容易走样。
# 它只做"把 dict 写成私有文件"，与业务无关，共用不会让两边行为互相影响。
from .model_profiles import _write_private

FILENAME = "drafter_profile.json"
DEFAULT_TIMEOUT = 60
MIN_TIMEOUT = 5
MAX_TIMEOUT = 180


def _path(settings: Settings) -> Path:
    return settings.db_path.parent / FILENAME


def _read(settings: Settings) -> dict[str, Any]:
    path = _path(settings)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError("起草模型配置文件无法读取") from exc
    return value if isinstance(value, dict) else {}


def _validated_base_url(raw: str) -> str:
    base_url = (raw or "").strip().rstrip("/")
    if not base_url or len(base_url) > 500:
        raise InvalidRequest("接口地址不能为空，且不得超过 500 字符")
    parsed = urlparse(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise InvalidRequest("接口地址必须是有效的 HTTP 或 HTTPS 地址")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise InvalidRequest("接口地址不得包含凭据、查询参数或片段")
    if parsed.scheme != "https" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise InvalidRequest("非本机模型服务必须使用 HTTPS")
    return base_url


def _validated_timeout(value: Any) -> int:
    try:
        timeout = int(value)
    except (TypeError, ValueError):
        raise InvalidRequest("超时必须是整数秒") from None
    if not MIN_TIMEOUT <= timeout <= MAX_TIMEOUT:
        raise InvalidRequest(f"超时必须在 {MIN_TIMEOUT} 到 {MAX_TIMEOUT} 秒之间")
    return timeout


def effective(settings: Settings) -> dict[str, Any]:
    """解析"现在到底用哪套配置"。**所有调用方都必须走这里。**

    ``source`` 只有三种：``file``（界面保存的）、``env``（环境变量）、
    ``none``（都没配齐）。``key_source`` 说明密钥来自哪一层：界面里可能只换了
    模型名而没重填密钥，那时密钥仍取自文件；文件里没有才回落到环境变量。
    """
    stored = _read(settings)
    file_url = str(stored.get("base_url") or "").strip()
    file_model = str(stored.get("model") or "").strip()

    if file_url and file_model:
        api_key = str(stored.get("api_key") or "").strip()
        key_source = "file" if api_key else ""
        if not api_key:
            api_key = (settings.drafter_api_key or "").strip()
            key_source = "env" if api_key else ""
        return {
            "base_url": file_url,
            "model": file_model,
            "api_key": api_key,
            "timeout_seconds": int(stored.get("timeout_seconds") or DEFAULT_TIMEOUT),
            "source": "file",
            "key_source": key_source,
        }

    env_url = (settings.drafter_base_url or "").strip()
    env_model = (settings.drafter_model or "").strip()
    env_key = (settings.drafter_api_key or "").strip()
    complete = bool(env_url and env_model and env_key)
    return {
        "base_url": env_url,
        "model": env_model,
        "api_key": env_key,
        "timeout_seconds": settings.drafter_timeout_seconds,
        "source": "env" if complete else "none",
        "key_source": "env" if env_key else "",
    }


def listing_target(settings: Settings) -> dict[str, Any]:
    """拉模型列表用的「地址 + 密钥」。**与 ``effective()`` 的差别只有一条：不要求已选模型。**

    为什么不能直接用 ``effective()``：界面上的正常顺序恰恰是
    「先填地址与密钥 → 拉列表 → 再选模型」，这时模型字段还是空的。
    ``effective()`` 会把这种"地址齐了、模型没选"的状态判成 ``none``，
    于是列表接口只能报"请先保存接口地址"——地址明明刚存进去，
    用户看到的就是一句自相矛盾的话。

    优先序与 ``effective()`` 保持一致：界面保存的 > 环境变量。但要**按地址走**，
    不按 ``effective().source`` 走——否则"界面填了新地址、环境变量另有一套完整配置"
    时，用户点「拉取模型」拿到的会是环境变量那家的列表，跟他眼前看到的地址对不上。
    密钥同理：界面里有就用界面的，没有才回落到环境变量（界面允许只换地址/模型、
    不重填密钥）。
    """
    stored = _read(settings)
    file_url = str(stored.get("base_url") or "").strip()
    file_key = str(stored.get("api_key") or "").strip()
    env_url = (settings.drafter_base_url or "").strip()
    env_key = (settings.drafter_api_key or "").strip()

    if file_url:
        return {"base_url": file_url, "api_key": file_key or env_key, "source": "file"}
    if env_url:
        return {"base_url": env_url, "api_key": env_key, "source": "env"}
    return {"base_url": "", "api_key": "", "source": "none"}


def public_config(settings: Settings) -> dict[str, Any]:
    """给界面看的配置。**不含任何密钥明文。**"""
    stored = _read(settings)
    current = effective(settings)
    return {
        "saved": {
            "base_url": str(stored.get("base_url") or ""),
            "model": str(stored.get("model") or ""),
            "timeout_seconds": int(stored.get("timeout_seconds") or DEFAULT_TIMEOUT),
            "credential_configured": bool(str(stored.get("api_key") or "").strip()),
        },
        "env": {
            "base_url": (settings.drafter_base_url or "").strip(),
            "model": (settings.drafter_model or "").strip(),
            "credential_configured": bool((settings.drafter_api_key or "").strip()),
        },
        "effective": {
            "base_url": current["base_url"],
            "model": current["model"],
            "timeout_seconds": current["timeout_seconds"],
            "credential_configured": bool(current["api_key"]),
            "source": current["source"],
            "key_source": current["key_source"],
        },
    }


def save_config(settings: Settings, payload: dict[str, Any]) -> dict[str, Any]:
    """保存界面配置。``api_key`` 留空表示"沿用已保存的那把"。

    ``model`` 允许为空，因为界面的正常流程是"先存地址与密钥 → 拉模型列表 →
    选定后再存一次"。空模型的配置**不会生效**（``effective()`` 要求地址与模型
    齐备），所以它只是草稿，不会造成"以为配好了其实没配"的假象——
    界面会把这种情况标出来。
    """
    base_url = _validated_base_url(str(payload.get("base_url") or ""))
    model = str(payload.get("model") or "").strip()
    if len(model) > 200:
        raise InvalidRequest("模型名称不得超过 200 字符")
    timeout = _validated_timeout(payload.get("timeout_seconds", DEFAULT_TIMEOUT))

    stored = _read(settings)
    api_key = str(payload.get("api_key") or "").strip() or str(stored.get("api_key") or "")
    if payload.get("clear_credential") is True:
        api_key = ""

    _write_private(
        _path(settings),
        {
            "base_url": base_url,
            "model": model,
            "api_key": api_key,
            "timeout_seconds": timeout,
        },
    )
    return public_config(settings)


def clear_config(settings: Settings) -> None:
    """删掉界面配置，回到环境变量。没有文件时也当成功。"""
    _path(settings).unlink(missing_ok=True)


def _models_endpoint(base_url: str) -> str:
    parsed = urlparse(base_url)
    path = parsed.path.rstrip("/")
    if path.endswith("/chat/completions"):
        path = path[: -len("/chat/completions")]
    if not path.endswith("/models"):
        path += "/models"
    return parsed._replace(path=path).geturl()


def available_models(settings: Settings) -> list[str]:
    """按**当前生效的地址与密钥**拉模型列表；绝不返回或记录凭证。

    注意这里用的是 ``listing_target()`` 而不是 ``effective()``：拉列表发生在
    "还没选模型"的时候，见 ``listing_target()`` 的说明。
    """
    target = listing_target(settings)
    base_url = str(target["base_url"] or "").strip()
    if not base_url:
        raise InvalidRequest("请先在「接口地址」里填上模型服务地址，保存后再拉取模型")
    endpoint = _models_endpoint(_validated_base_url(base_url))

    headers = {"Accept": "application/json"}
    if target["api_key"]:
        headers["Authorization"] = f"Bearer {target['api_key']}"
    request = urllib.request.Request(endpoint, headers=headers, method="GET")

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        """不跟随重定向：跟随会把 Authorization 交给上游指定的主机。"""

        def redirect_request(self, req, fp, code, msg, response_headers, new_url):
            return None

    try:
        opener = urllib.request.build_opener(_NoRedirect)
        with opener.open(request, timeout=20) as response:
            data = json.loads(response.read(1_000_001).decode("utf-8"))
    except urllib.error.HTTPError as exc:
        # 不回传上游报错体：它可能回显请求头。
        status = exc.code
        exc.close()
        raise UpstreamFailure(
            f"拉取模型列表失败（HTTP {status}）", detail={"provider_status": status}
        ) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise UpstreamFailure("无法连接模型服务或请求超时") from exc
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise UpstreamFailure("模型服务返回了无效的模型列表") from exc

    if not isinstance(data, dict) or not isinstance(data.get("data"), list):
        raise UpstreamFailure("模型服务返回了不支持的模型列表格式")

    models: list[str] = []
    seen: set[str] = set()
    for item in data["data"]:
        if not isinstance(item, dict):
            continue
        model_id = item.get("id")
        if isinstance(model_id, str) and model_id.strip():
            model_id = model_id.strip()
            if model_id not in seen:
                seen.add(model_id)
                models.append(model_id)
        if len(models) >= 500:
            break
    return models
