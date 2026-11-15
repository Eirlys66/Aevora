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
class MessageCreate(BaseModel):
    content: str = Field(min_length=1, max_length=20000)

    # 公共接口**只接受 user**。首版没有身份认证，若允许客户端自选角色，
    # 传 role="assistant" 就能绕过每日确认（只有 user 消息才触发确认）。
    # assistant / system 消息由服务端内部写入（messages.create_internal_message），
    # 不经过这个模型。保留字段是为了让传 role="user" 的老客户端不报错。
    role: Literal["user"] = "user"

    attachments: list[str] = Field(default_factory=list)

    # 每日首次确认的凭据：前端弹窗确认后，把服务端返回的授权行 id 带回来。
    # 不带 → 服务端返回 409 requires_daily_ack；带了但无效 → 403。
    daily_ack_authorization_id: str | None = None


class DiscussionReplyRequest(BaseModel):
    """让模型就当前讨论回一句。

    只有一个旋钮，且**不允许**客户端指定模型、系统提示或上下文条数以外的
    任何东西：讨论回复不该成为"借工作区配置调任意模型"的入口。
    """

    model_config = ConfigDict(extra="forbid")

    message_limit: int = Field(default=20, ge=1, le=50)


# ───────────────────────────── 提案 ─────────────────────────────
class ProposalCreate(BaseModel):
    goal: str = Field(min_length=1, max_length=8000)
    scope: str = Field(default="", max_length=8000)
    command_argv: list[str] = Field(default_factory=list, max_length=64)
    capabilities: list[str] = Field(default_factory=list)
    done_criteria: str = Field(default="", max_length=4000)
    risk_notes: str = Field(default="", max_length=4000)

    @field_validator("command_argv")
    @classmethod
    def validate_command_argv(cls, value: list[str]) -> list[str]:
        if not value:
            return []
        if any(not part or "\x00" in part or len(part) > 4096 for part in value):
            raise ValueError("command_argv 每个参数必须非空、无 NUL 且不超过 4096 字符")
        if sum(len(part.encode("utf-8")) for part in value) > 16384:
            raise ValueError("command_argv 总长度不得超过 16 KiB")
        return value


class ProposalDraftRequest(BaseModel):
    """起草请求。

    **只允许调一个参数：取多少条讨论消息。**

    刻意不接收自由文本"额外指示"，也不接收文件路径或工具列表——模型能看到的
    信息面必须由服务端固定（任务目标 + 完成条件 + 最近讨论），否则"只读任务信息"
    这条边界就形同虚设，也会给 prompt 注入留一个直接入口。

    也**不接收** goal / capabilities 之类的预填：草稿是模型独立产出，
    预填会让"这份草稿到底是谁写的"变得说不清。
    """

    # 未知字段直接 422，不静默忽略。两个理由：
    # 1. 可诊断：把 ``message_limit`` 拼成 ``limit`` 时不报错、直接按 20 跑，
    #    用户只会觉得"我设的 5 条为什么没生效"，现场却毫无线索；
    # 2. 边界可验证：上面那句"不接收预填字段"原先靠"多传也没人读"成立，
    #    有了 forbid 才是服务端真的拒。
    model_config = ConfigDict(extra="forbid")

    message_limit: int = Field(default=20, ge=1, le=50)


# ─────────────────────── 起草模型配置（工作区）───────────────────────
class DrafterConfigUpdate(BaseModel):
    """工作区起草模型的界面配置。

    ``api_key`` 留空表示"沿用已保存的那把"，不是"清空"——清空要显式传
    ``clear_credential: true``。这样"只换模型名、不重填密钥"才走得通，
    也避免一次手滑把密钥抹掉。

    未知字段一律拒：这个模型直接落盘成凭证文件，多一个字段就多一种
    "不知道自己存了什么"的可能。
    """

    model_config = ConfigDict(extra="forbid")

    base_url: str = Field(min_length=1, max_length=500)
    # 允许暂空：界面要能"先把地址和密钥存下来，再拉模型列表挑选"。
    # 地址与模型两者齐备才算生效，见 drafter_profile.effective()。
    model: str = Field(default="", max_length=200)
    api_key: str = Field(default="", max_length=1000)
    timeout_seconds: int = Field(default=60, ge=5, le=180)
    clear_credential: bool = False


# ───────────────────────────── 核实 ─────────────────────────────
class VerificationCreate(BaseModel):
    """一条核实结论。

    ``verdict`` 三档就是全部语义：ok→succeeded / not_ok→failed / void→cancelled。
    不接受自由文本状态——那会让前端各自发明一套说法。

    ``note`` 在模型层先 strip 再查长度，Service 层会再查一遍，数据库还有 CHECK：
    三层都查是故意的，因为入口不止路由一个（脚本也能直接调服务层）。
    """

    verdict: Literal["ok", "not_ok", "void"]
    note: str = Field(default="", max_length=4000)
    evidence: list[dict[str, str]] = Field(default_factory=list, max_length=50)

    @field_validator("note")
    @classmethod
    def _strip_note(cls, value: str) -> str:
        text = value.strip()
        if len(text) < 4:
            raise ValueError("核实备注去掉首尾空白后至少 4 个字符；空备注等于没有核实")
        return text


# ───────────────────────────── 事件流 ─────────────────────────────
class EventPage(BaseModel):
    events: list[dict]
    next_cursor: int
    has_more: bool


# ───────────────────────────── 日常区 ─────────────────────────────
class DailyPersonaCreate(BaseModel):
    home_card: Literal["soren", "astar"] | None = None
    label: str = Field(min_length=1, max_length=120)
    ai_persona: str = Field(default="", max_length=12000)
    user_persona: str = Field(default="", max_length=12000)
    ai_persona_sections: dict[str, str] = Field(default_factory=dict)
    user_persona_sections: dict[str, str] = Field(default_factory=dict)
    ai_persona_resident: dict[str, bool] = Field(default_factory=dict)
    user_persona_resident: dict[str, bool] = Field(default_factory=dict)
    system_prompt: str = Field(default="", max_length=12000)
    prompt_enabled: bool = True

    @field_validator("ai_persona_sections", "user_persona_sections")
    @classmethod
    def validate_sections(cls, value: dict[str, str]) -> dict[str, str]:
        if sum(len(text) for text in value.values()) > 12000 or any(len(key) > 80 for key in value):
            raise ValueError("世界书分节总长度不得超过 12000 个字符")
        return value


class DailyHomeCardBind(BaseModel):
    persona_id: str = Field(min_length=1, max_length=80)


class DailyPersonaUpdate(BaseModel):
    label: str | None = Field(default=None, min_length=1, max_length=120)
    ai_persona: str | None = Field(default=None, max_length=12000)
    user_persona: str | None = Field(default=None, max_length=12000)
    ai_persona_sections: dict[str, str] | None = None
    user_persona_sections: dict[str, str] | None = None
    ai_persona_resident: dict[str, bool] | None = None
    user_persona_resident: dict[str, bool] | None = None
    system_prompt: str | None = Field(default=None, max_length=12000)
    prompt_enabled: bool | None = None

    @field_validator("ai_persona_sections", "user_persona_sections")
    @classmethod
    def validate_sections(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        if value is not None and (sum(len(text) for text in value.values()) > 12000 or any(len(key) > 80 for key in value)):
            raise ValueError("世界书分节总长度不得超过 12000 个字符")
        return value


class DailyConversationCreate(BaseModel):
    persona_id: str = Field(min_length=1, max_length=80)
    title: str = Field(default="", max_length=200)
    # 新建窗口先选整理模式。缺省 retain = 现有模式，老客户端行为不变。
    distill_mode: str = Field(default="retain", pattern="^(retain|idle|manual)$")
    # 空闲模式参数；不传用默认值（20 分钟 / 10 条）。
    distill_idle_minutes: int | None = Field(default=None, ge=10, le=50)
    distill_idle_min_messages: int | None = Field(default=None, ge=5, le=100)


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


class DailyTurnCreate(BaseModel):
    # 纯附件消息允许 content 为空串；文字、附件不能同时为空（服务层校验）。
    content: str = Field(default="", max_length=20000)
    idempotency_key: str = Field(min_length=8, max_length=128)
    # "本次暂时继续聊天"：跳过蒸馏触发检查直接提交；不改变蒸馏进度。
    skip_distillation_check: bool = False
    # 有序附件 ID；重复项在服务层拒绝，数量上限 MAX_TURN_ASSETS=10。
    asset_ids: list[str] = Field(default_factory=list)
    # @主题：用户显式选择的主题 ID；重复项在服务层拒绝，数量上限 5。
    topic_ids: list[str] = Field(default_factory=list)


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
    """提议一条经验。``tool_key`` 指到具体工具，服务层会记下该工具当前的 Schema 摘要。"""

    model_config = ConfigDict(extra="forbid")

    body: str = Field(min_length=1, max_length=600)
    tool_key: str | None = Field(default=None, max_length=120)
    author: str = Field(default="user", pattern="^(user|ai|system)$")
    evidence_execution_id: str | None = Field(default=None, max_length=80)
    publish_now: bool | None = None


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
    """创建一条由至少两个 T2 来源支撑的 T3 自我觉察。"""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=100_000)
    source_memory_ids: list[str] = Field(min_length=2, max_length=100)
    idempotency_key: str = Field(min_length=8, max_length=128)


class DailySelfAwarenessRevision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=100_000)
    add_memory_ids: list[str] = Field(default_factory=list, max_length=100)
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
    model_config = ConfigDict(extra="forbid")

    account_id: str | None = Field(default=None, max_length=100)
    provider: str = "openai_compatible"
    base_url: str = Field(min_length=1, max_length=500)
    model: str = Field(default="", max_length=200)
    api_key: str | None = Field(default=None, max_length=2000)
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
