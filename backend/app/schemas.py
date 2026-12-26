"""请求/响应模型。

输入模型做基础校验；深层业务规则（授权、阶段流转、路径）在服务层，
因为那些规则需要读数据库，不能靠字段校验完成。
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


# ───────────────────────────── 项目 ─────────────────────────────
class ProjectCreate(BaseModel):
    name: str = Field(min_length=1, max_length=63, description="项目名，同时作为目录名")
    goal: str = Field(default="", max_length=4000)


class ProjectUpdate(BaseModel):
    goal: str | None = Field(default=None, max_length=4000)
    current_summary: str | None = Field(default=None, max_length=8000)
    status: Literal["active", "archived"] | None = None


# ───────────────────────────── 任务 ─────────────────────────────
class TaskCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    goal: str = Field(default="", max_length=8000)
    done_criteria: str = Field(default="", max_length=4000)


# ───────────────────────────── 消息 ─────────────────────────────
class EventPage(BaseModel):
    events: list[dict]
    next_cursor: int
    has_more: bool


# ───────────────────────────── 日常区 ─────────────────────────────
class DailyPersonaCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    home_card: Literal["soren", "astar"] | None = None
    label: str = Field(min_length=1, max_length=120)
    ai_persona: str = Field(default="", max_length=12000)
    user_persona: str = Field(default="", max_length=6000)


class DailyHomeCardBind(BaseModel):
    persona_id: str = Field(min_length=1, max_length=80)


class DailyPersonaUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str | None = Field(default=None, min_length=1, max_length=120)
    ai_persona: str | None = Field(default=None, max_length=12000)
    user_persona: str | None = Field(default=None, max_length=6000)
    expected_revision: int = Field(ge=1)


class DailyPersonaChatModelRoleUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    chat_model_role: Literal["assistant_primary", "assistant_secondary"]


class DailyPersonaCoreUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str | None = Field(default=None, min_length=1, max_length=120)
    ai_persona: str | None = Field(default=None, max_length=12000)
    user_persona: str | None = Field(default=None, max_length=6000)
    expected_revision: int = Field(ge=1)


class DailyWorldbookBlockCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=80)
    content: str = Field(min_length=1, max_length=5000)
    mode: Literal["active", "on_demand", "disabled"] = "active"
    idempotency_key: str | None = Field(default=None, max_length=120)


class DailyWorldbookBlockUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str | None = Field(default=None, min_length=1, max_length=80)
    content: str | None = Field(default=None, min_length=1, max_length=5000)
    mode: Literal["active", "on_demand", "disabled"] | None = None
    expected_revision: int = Field(ge=1)


class DailyWorldbookBlockMove(BaseModel):
    model_config = ConfigDict(extra="forbid")
    direction: Literal["up", "down"]
    expected_revision: int = Field(ge=1)


class DailyConversationCreate(BaseModel):
    persona_id: str = Field(min_length=1, max_length=80)
    title: str = Field(default="", max_length=200)
    # 新建窗口先选整理模式。缺省 retain = 现有模式，老客户端行为不变。
    distill_mode: str = Field(default="retain", pattern="^(retain|idle|manual)$")
    # 空闲模式参数；不传用默认值（20 分钟 / 10 条）。
    distill_idle_minutes: int | None = Field(default=None, ge=10, le=50)
    distill_idle_min_messages: int | None = Field(default=None, ge=5, le=100)


class DailyConversationRename(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=200)


class DailyConversationSettingsUpdate(BaseModel):
    """PATCH 会话配置：只改显式传入的字段。

    用 ``model_dump(exclude_unset=True)`` 区分"没传"与"传了 null"——
    ``retain_count=null`` 是"恢复默认"，不传是"别动"。
    """

    model_config = ConfigDict(extra="forbid")

    # 蒸馏后保留消息数（**现有模式**用）；null 恢复默认。单位是单条可见聊天消息。
    # 上限与 daily_conversations.retain_count 的 CHECK（v119 放宽）及前端校验一致。
    retain_count: int | None = Field(default=None, ge=10, le=500)
    distill_mode: str | None = Field(default=None, pattern="^(retain|idle|manual)$")
    distill_idle_minutes: int | None = Field(default=None, ge=10, le=50)
    distill_idle_min_messages: int | None = Field(default=None, ge=5, le=100)


class DailyDistillationRun(BaseModel):
    """整理一次会话。

    ``auto`` = 按当前模式的自动条件执行（现有模式的阈值 / 空闲模式的空闲资格）；
    ``manual`` = 用户点了"整理当前记忆"，跳过自动门槛，但仍受会话锁、完整
    轮次范围与容量限制。**不是**无条件 force：没有任何入口能绕过这些校验。
    """

    model_config = ConfigDict(extra="forbid")

    intent: str = Field(default="auto", pattern="^(auto|manual)$")


class DailyMessageRef(BaseModel):
    id: str = Field(min_length=1, max_length=128)
    role: Literal["user", "assistant"]
    fingerprint: str = Field(pattern="^[0-9a-f]{64}$")


class DailyTurnCreate(BaseModel):
    quote: DailyMessageRef | None = None
    # 纯附件消息允许 content 为空串；文字、附件不能同时为空（服务层校验）。
    content: str = Field(default="", max_length=20000)
    idempotency_key: str = Field(min_length=8, max_length=128)
    # "本次暂时继续聊天"：跳过蒸馏触发检查直接提交；不改变蒸馏进度。
    skip_distillation_check: bool = False
    # 有序附件 ID；重复项在服务层拒绝，数量上限 MAX_TURN_ASSETS=10。
    asset_ids: list[str] = Field(default_factory=list)
    # @主题：用户显式选择的主题 ID；重复项在服务层拒绝，数量上限 5。
    topic_ids: list[str] = Field(default_factory=list)


class DailyMessageAction(DailyTurnCreate):
    turn_id: str = Field(min_length=1, max_length=128)
    turn_version: str = Field(pattern="^[0-9a-f]{64}$")
    action: Literal["retry", "regenerate", "edit_resend"]


class DailyToolPackageCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=120)
    summary: str = Field(min_length=1, max_length=500)
    instructions: str = Field(default="", max_length=4000)
    # 远程包用 endpoint/token；本地 stdio 包用 command/args/env，二者互斥。
    transport: str = Field(default="remote_mcp", max_length=20)
    endpoint: str = Field(default="", max_length=500)
    token: str = Field(default="", max_length=4000)
    command: str | None = Field(default=None, max_length=300)
    args: list[str] | None = Field(default=None, max_length=64)
    env: dict[str, str] | None = None
    timeout: int | None = Field(default=None, ge=1, le=900)


class DailyToolPackageUpdate(BaseModel):
    """部分更新。只传要改的字段；`token` 传空串表示清除凭据。"""

    model_config = ConfigDict(extra="forbid")

    label: str | None = Field(default=None, min_length=1, max_length=120)
    summary: str | None = Field(default=None, min_length=1, max_length=500)
    instructions: str | None = Field(default=None, max_length=4000)
    endpoint: str | None = Field(default=None, min_length=1, max_length=500)
    token: str | None = Field(default=None, max_length=4000)
    command: str | None = Field(default=None, max_length=300)
    args: list[str] | None = Field(default=None, max_length=64)
    env: dict[str, str] | None = None
    timeout: int | None = Field(default=None, ge=1, le=900)
    expected_config_revision: int | None = Field(default=None, ge=1)


class DailyToolPackagePreferenceUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
    fixed_injection: bool
    on_demand: bool = False
    allowed_tools: list[str] = Field(max_length=100)
    expected_policy_revision: int | None = Field(default=None, ge=1)


class DailyToolGuidePropose(BaseModel):
    """提议一版指南。

    ``publish_now`` 留 ``None`` 表示「按作者默认」：人写的自审自发，AI 写的只能是提议。
    显式给 AI 传 ``True`` 会被服务层拒——不给调用方留「忘了传」的口子。
    """

    model_config = ConfigDict(extra="forbid")

    body: str = Field(min_length=1, max_length=4000)
    author: str = Field(default="user", pattern="^(user|ai|system)$")
    publish_now: bool | None = None


class DailyToolExperiencePropose(BaseModel):
    """新增或提议一条经验。``tool_key`` 指到具体工具，服务层会记下该工具当前的 Schema 摘要。"""

    model_config = ConfigDict(extra="forbid")

    body: str = Field(min_length=1, max_length=600)
    tool_key: str | None = Field(default=None, max_length=120)
    author: str = Field(default="user", pattern="^(user|ai|system)$")
    evidence_execution_id: str | None = Field(default=None, max_length=80)
    publish_now: bool | None = None
    scope: str = Field(default="shared", pattern="^(personal|shared)$")
    persona_id: str | None = Field(default=None, max_length=80)
    suggest_share: bool = False
    idempotency_key: str | None = Field(default=None, max_length=128)


class DailyToolExperienceRevise(BaseModel):
    model_config = ConfigDict(extra="forbid")

    body: str = Field(min_length=1, max_length=600)
    expected_revision: int = Field(ge=1)


class DailyToolExperienceRetire(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int | None = Field(default=None, ge=1)
    reason: str = Field(default="", max_length=300)


class DailyToolExperienceRollback(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1)


class DailyToolExperiencePublishShared(BaseModel):
    model_config = ConfigDict(extra="forbid")

    body: str | None = Field(default=None, min_length=1, max_length=600)
    tool_key: str | None = Field(default=None, max_length=120)
    package_level: bool = False
    actor: str = Field(default="owner", max_length=60)


class DailyToolExperienceUnshare(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(default="用户撤销共享", max_length=300)
    actor: str = Field(default="owner", max_length=60)


class DailyToolKnowledgeReview(BaseModel):
    """审核结论。``expected_sha256`` 是审核者看到的那一版正文摘要，必须与库内一致。"""

    model_config = ConfigDict(extra="forbid")

    publish: bool = True
    expected_sha256: str = Field(min_length=64, max_length=64)
    actor: str = Field(default="owner", max_length=60)


class DailyToolApprovalDecision(BaseModel):
    """确认卡的裁决。只有"同意/拒绝"两种结果，不接受附言扩权。"""

    model_config = ConfigDict(extra="forbid")

    approved: bool


class DailyDomainCreate(BaseModel):
    """人工新建一个域。撞名直接报错，不静默并入已有的。"""

    name: str = Field(min_length=1, max_length=24)
    scope: str | None = Field(default=None, max_length=200)
    # 单主域之后别名不参与判定，保留字段只为兼容旧客户端。
    aliases: list[str] = Field(default_factory=list, max_length=8)


class DailyDomainUpdate(BaseModel):
    """维护域：改名、改范围说明。ID 不变，引用按 ID 不受影响。"""

    name: str | None = Field(default=None, min_length=1, max_length=24)
    scope: str | None = Field(default=None, max_length=200)
    aliases: list[str] | None = Field(default=None, max_length=8)


class DailySelfAwarenessCreate(BaseModel):
    """人工创建一条 curated 渠道的 T3 自我觉察。"""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=100_000)
    idempotency_key: str = Field(min_length=8, max_length=128)


class DailySelfAwarenessRevision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=100_000)
    expected_revision_id: str = Field(min_length=1, max_length=128)
    idempotency_key: str = Field(min_length=8, max_length=128)


class DailySelfAwarenessMerge(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_t3_ids: list[str] = Field(min_length=1, max_length=20)
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=100_000)
    expected_revision_id: str = Field(min_length=1, max_length=128)
    idempotency_key: str = Field(min_length=8, max_length=128)


class DailySelfAwarenessStatusUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["active", "inactive"]


class DailyReflectionReviewCreate(BaseModel):
    """用户整理：提交一批反思心语卡给模型判断。"""
    model_config = ConfigDict(extra="forbid")

    card_ids: list[str] = Field(min_length=1, max_length=10)


class DailyCoreMemoryCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=100_000, description="第一人称核心记忆正文")
    t3_ids: list[str] = Field(default_factory=list)
    idempotency_key: str = Field(min_length=8, max_length=128)


class DailyCoreMemoryRevision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=100_000, description="第一人称核心记忆正文")
    expected_revision_id: str = Field(min_length=1, max_length=128)
    idempotency_key: str = Field(min_length=8, max_length=128)


class DailyCoreMemoryMerge(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_t4_ids: list[str] = Field(min_length=1, max_length=20)
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=100_000, description="第一人称核心记忆正文")
    expected_revision_id: str = Field(min_length=1, max_length=128)
    idempotency_key: str = Field(min_length=8, max_length=128)


class DailyCoreMemoryT3Links(BaseModel):
    model_config = ConfigDict(extra="forbid")

    t3_ids: list[str] = Field(min_length=1)


class ModelProfileUpdate(BaseModel):
    temperature: float | None = Field(default=None, ge=0, le=2, allow_inf_nan=False, strict=True)
    reasoning_effort: str | None = Field(default=None, max_length=16)
    background_reasoning_effort: str | None = Field(default=None, max_length=16)
    model_config = ConfigDict(extra="forbid")

    account_id: str | None = Field(default=None, max_length=100)
    provider: str = "openai_compatible"
    base_url: str = Field(min_length=1, max_length=500)
    model: str = Field(default="", max_length=200)
    api_key: str | None = Field(default=None, max_length=2000)
    preset_id: str | None = Field(default=None, max_length=64)
    clear_credential: bool = False
    # 日常区输入工作窗口与硬墙（tokens）。
    max_input_tokens: int | None = Field(default=None, gt=0)
    hard_input_tokens: int | None = Field(default=None, gt=0)
    # 手动模型上下文窗口（阶段三 0b）：优先于 /models 返回值；null 表示清除，
    # 由服务端自动解析（解析失败按硬墙兜底，不拒绝保存/启动）。
    model_context_tokens: int | None = Field(default=None, gt=0)
    # 可选精排阈值（0–1，目前仅 reranker 消费）；None 表示清除，清除后
    # 消费方回退代码常量。阈值跟档案走：换模型时一起改。
    threshold: float | None = Field(default=None, ge=0.0, le=1.0)
    # 精排协议（仅 reranker 消费）：chat = 复用聊天模型打分，api = 专用
    # /v1/rerank 接口。**必须在这里声明**——本模型 extra="forbid"，少一个
    # 字段前端就整条请求 422，界面上的开关根本存不下去（审计 P1-2）。
    protocol: str | None = Field(default=None, max_length=16)


class SearchApiUpdate(BaseModel):
    """搜索 API 配置。

    刻意不进 ``ModelProfileUpdate``：那个模型带 ``base_url`` 必填、模型名、
    工作窗口与硬墙，全部属于"对话模型"的概念。搜索来源单独配置。
    """

    model_config = ConfigDict(extra="forbid")

    mode: Literal["deepseek", "hybrid", "alternative"] = "deepseek"
    source: Literal["tavily", "searxng"] = "tavily"
    tavily_key: str | None = Field(default=None, max_length=2000)
    clear_tavily: bool = False
    searxng_url: str = Field(default="", max_length=500)
    base_url: str = Field(default="", max_length=500)
    api_key: str | None = Field(default=None, max_length=2000)
    clear_credential: bool = False
    count: int | None = Field(default=None, ge=1, le=50)
