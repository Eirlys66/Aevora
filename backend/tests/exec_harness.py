"""测试替身：把文件工具的执行路由到沙箱实现本身。

七个文件工具已经下沉到受限 broker，单元测试不可能为每次调用起 transient
unit。这里在进程内加载 ``scripts/aevora-fs-exec.py``，用临时目录当工作区、
不挂任何只读源码树——测到的仍是真正会跑在沙箱里的那份路径逻辑，而不是另写
一套仿制品。

只替 ``_broker_request`` 的 fs 分支；shell/stdio 仍由各用例自己打桩。
"""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path

from app.services import daily_executor

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
_MODULE = None


def sandbox_module():
    global _MODULE
    if _MODULE is None:
        spec = importlib.util.spec_from_file_location(
            "aevora_fs_exec_under_test", _SCRIPTS / "aevora-fs-exec.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _MODULE = module
    return _MODULE


def install(monkeypatch) -> None:
    """把 fs 请求接到沙箱模块；WORKSPACE 跟着请求里的 env 走。"""
    module = sandbox_module()
    real = daily_executor._broker_request

    def request(payload, *, timeout):
        action = payload.get("action")
        if action != "fs":
            # shell/stdio 仍走真实客户端：它们各自的用例负责打桩或验证失败路径。
            return real(payload, timeout=timeout)
        module.WORKSPACE = os.path.realpath(payload["env"])
        module.RO_CONF = "/nonexistent/exec-ro-mounts.conf"
        try:
            return module.OPERATIONS[payload["op"]](payload.get("args") or {})
        except module.Fail as exc:
            return {"ok": False, "error": str(exc)}

    monkeypatch.setattr(daily_executor, "_broker_request", request)
