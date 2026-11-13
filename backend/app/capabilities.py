"""能力注册表（后端工具注册骨架）。

设计文档 §7 要求：
- 讨论和执行使用不同的服务端能力集；
- 每次工具调用都由后端复核授权版本、参数 schema、风险级别和目标路径；
- 高风险工具首版**不注册**。

这里是首版的静态注册表：能力名 → 风险级别 → 说明。
「默认同意」只能覆盖 low 风险能力；high 风险永远需要单独确认。
未登记的能力名一律拒绝，避免拼写错误被当成新能力放行。
"""

from __future__ import annotations

from typing import Literal

RiskLevel = Literal["low", "high"]

# 首版登记的能力。key 是稳定标识，前端只展示 label。
CAPABILITIES: dict[str, dict[str, str]] = {
    "read_project_files": {
        "risk": "low",
        "label": "读取项目目录内文件",
        "note": "限定在项目授权根内，跟随路径校验",
    },
    "write_project_files": {
        "risk": "low",
        "label": "在项目目录内创建/修改文件",
        "note": "限定在项目授权根内；不覆盖授权根之外的任何路径",
    },
    "run_project_command": {
        "risk": "low",
        "label": "在项目目录内运行构建/测试/检查命令",
        "note": "需操作系统级沙盒；首版执行器未接入，仅登记不执行",
    },
    # ── 高风险：首版不注册为可执行能力，仅用于明确"默认同意不覆盖" ──
    "delete_files": {
        "risk": "high",
        "label": "删除文件",
        "note": "首版不开放",
    },
    "read_credentials": {
        "risk": "high",
        "label": "读取凭据",
        "note": "首版不开放",
    },
    "network_access": {
        "risk": "high",
        "label": "任意网络访问",
        "note": "首版不开放",
    },
    "privilege_escalation": {
        "risk": "high",
        "label": "提权",
        "note": "首版不开放",
    },
    "deploy": {
        "risk": "high",
        "label": "部署 / 重启服务",
        "note": "首版不开放",
    },
    "manage_system_service": {
        "risk": "high",
        "label": "管理服务器服务",
        "note": "首版不开放",
    },
}

LOW_RISK = tuple(name for name, meta in CAPABILITIES.items() if meta["risk"] == "low")
HIGH_RISK = tuple(name for name, meta in CAPABILITIES.items() if meta["risk"] == "high")

# 首版执行器尚未接入，任何能力都不会真正被执行。
EXECUTABLE_IN_RELEASE_1 = frozenset()  # 空集：一条也不执行


class UnknownCapability(ValueError):
    pass


def risk_of(name: str) -> RiskLevel:
    meta = CAPABILITIES.get(name)
    if meta is None:
        raise UnknownCapability(f"未登记的能力：{name!r}")
    return meta["risk"]  # type: ignore[return-value]


def validate_capabilities(names: list[str]) -> list[str]:
    """去重 + 校验全部已登记。未登记即拒绝（不做静默忽略）。"""
    seen: list[str] = []
    for name in names:
        clean = name.strip()
        if not clean:
            continue
        if clean not in CAPABILITIES:
            raise UnknownCapability(f"未登记的能力：{clean!r}")
        if clean not in seen:
            seen.append(clean)
    return seen


def low_risk_subset(names: list[str]) -> list[str]:
    return [n for n in names if CAPABILITIES[n]["risk"] == "low"]


def high_risk_subset(names: list[str]) -> list[str]:
    return [n for n in names if CAPABILITIES[n]["risk"] == "high"]


def describe(*, sandbox_executor_enabled: bool = False) -> dict:
    capabilities = {name: dict(meta) for name, meta in CAPABILITIES.items()}
    if sandbox_executor_enabled:
        capabilities["run_project_command"]["note"] = (
            "仅执行提案中逐字确认的 argv；通过 SandboxExecutor 严格隔离，结果仍需人工核实"
        )
    return {
        "capabilities": capabilities,
        "low_risk": list(LOW_RISK),
        "high_risk": list(HIGH_RISK),
        "executable_in_release_1": (
            ["run_project_command"] if sandbox_executor_enabled else sorted(EXECUTABLE_IN_RELEASE_1)
        ),
    }
