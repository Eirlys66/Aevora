"""运行时配置。

设计约束：
1. 全部来自环境变量，前缀 ``AEVORA_``，不读取任何第三方项目的配置或凭据；
2. 路径默认值一律落在 ``AEVORA_ROOT`` 之内，避免误写系统目录；
3. 默认只监听回环地址——反向代理才对外。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path


def _text(name: str, default: str) -> str:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip()


def _integer(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:  # pragma: no cover - 配置错误直接炸出来
        raise ValueError(f"环境变量 {name} 需要整数，实际收到 {raw!r}") from exc


def _float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"环境变量 {name} 需要数字，实际收到 {raw!r}") from exc


def _optional_float(name: str) -> float | None:
    """可缺省的数字配置：未设置返回 None（语义是"未校准"，不是 0）。"""
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return None
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"环境变量 {name} 需要数字，实际收到 {raw!r}") from exc


def _boolean(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    root: Path
    db_path: Path
    projects_dir: Path
    artifacts_dir: Path
    # 日常区附件原件（图片/文件）。独立于 artifacts：不与工作区产物混放。
    daily_media_dir: Path
    owner_id: str
    owner_display_name: str
    owner_timezone: str
    api_host: str
    api_port: int
    worker_id: str
    frontend_dist: Path
    debug: bool
    # 凭据字段一律 repr=False。目前全仓没有人打印 settings，但这条防线不能
    # 靠"没人这么写"维持——一次 log.debug("%r", settings) 就够把 key 写进
    # journal，而 journal 是长期留存、还会被 journalctl 整段导出的。
    api_token: str = field(repr=False)
    # 单个产物上传上限。默认 25 MiB：够传文档与图片，又不至于让 2 核 / 3.6 G
    # 的机器被一次上传拖垮；按需用 AEVORA_MAX_UPLOAD_BYTES 调整。
    max_upload_bytes: int
    # 媒体预算（方案 §12）：单次模型请求允许携带的媒体总字节（原始字节口径，
    # 非 base64），以及每张图片折算进文本字符预算的估算字符数。
    daily_media_max_request_bytes: int
    daily_media_image_estimated_tokens: int
    # P1：只注册 SandboxExecutor，不默认派发任何作业给它。
    codex_socket: str = ""
    studio_codex_enabled: bool = True
    studio_codex_daily_limit: int = 3
    studio_codex_bin: str = ""
    studio_codex_home: str = ""
    studio_codex_timeout_seconds: int = 300
    studio_preview_browsers_path: str = ""
    studio_preview_socket: str = ""
    studio_preview_exchange_dir: str = ""
    studio_preview_group: str = ""
    studio_preview_max_memory_mb: int = 512
    studio_sandbox_origin: str = ""
    # ── 提案起草模型（工作区专用）────────────────────────────────
    # 与日常区的 ``model_profiles.json`` **完全无关**：不读那个文件，也不用
    # 它的五个角色。三个理由：
    #   1. 起草只需要一个"结构化输出"的模型，不需要角色体系；
    #   2. 动日常区的配置就等于改变日常区行为，本阶段明确禁止；
    #   3. 这里的凭证只从环境变量取，不落盘，泄露面更小。
    # 三项都为空时，起草接口返回 503 并明确要求配置，不会静默降级。
    # T4 常驻名额与上下文预算，均可经环境变量调整；按人格分别生效。
    core_memory_resident_limit: int = 5
    core_memory_review_batch_size: int = 3
    core_memory_pending_soft_limit: int = 3
    core_memory_pending_hard_limit: int = 6
    core_memory_resident_chars: int = 6000
    core_memory_entry_chars: int = 1500

    # 外部记忆只读源根；缺省使用数据库父目录下的 memory_imports。
    memory_imports_root: Path | None = None
    # 摘要正文上限（字）。超限判"输出不可用"，**不截断冒充完整结果**。
    topic_digest_body_chars: int = 8_000


    # ── 记忆整理模式（v115）──────────────────────────────────────
    # 空闲模式的后台调度开关。默认关闭：打开也只是"够格的窗口才会被整理"，
    # 不会立刻动数据。关闭时空闲模式的窗口照常聊天，只是没人替它自动整理，
    # 用户仍可点"整理当前记忆"。
    distill_idle_enabled: bool = False
    # 调度线程多久看一次（秒）。这不是整理频率——够不够格由窗口的空闲锚点
    # 与参数决定，这里只决定"多久检查一次"。门槛最少 10 分钟，扫太勤没意义。
    distill_idle_scan_seconds: int = 60
    # 一轮最多整理几个窗口。整理要调大模型，几十个窗口一起排队会互相拖；
    # 剩下的下一轮继续（下一轮的锚点判断照旧）。
    distill_idle_max_per_round: int = 3
    # ── 原子记忆整理（v126 Phase 1）──────────────────────────────
    distill_atomic_target_tokens: int = 7_000
    distill_atomic_max_messages: int = 50

    # ── 模型输出留痕 ─────────────────────────────────────────────
    # 按天目录留模型原始输出，便于事后核对“模型到底写了什么”。
    # 保留天数到期由 worker 的清理循环删除；设 0 表示关闭清理（不是删光）。
    model_log_enabled: bool = True
    model_log_retention_days: int = 7
    model_log_max_chars: int = 400_000
    model_log_cleanup_seconds: int = 3600

    # ── 召回底座（v110，docs/26）────────────────────────────────
    # 索引构建是本地拆段 + embedding 小模型调用，独立开关、默认关闭。
    # 不开时任务照常登记（同事务），只是没有 worker 去构建段落索引。
    recall_index_enabled: bool = False
    # 索引循环间隔（秒）。embedding 是网络调用，太短只会空转。
    recall_index_interval_seconds: int = 30
    # 单路兜底（精排不可用、只剩一条检索路径）的门槛，**用原检索通道的相关
    # 性分数**：关键词词面分（0–1，按 query token 覆盖率算）/ 向量相似度
    # （原始余弦，−1–1）。不用 RRF 名次分——单路第一名必然拿满分，证明
    # 不了相关性。None = 未校准：本轮不注入（宁缺不噪，docs/26 §九）。
    recall_fallback_min_keyword_score: float | None = None
    recall_fallback_min_vector_score: float | None = None

    # ── 召回 v3（Phase 3，docs/proposals）────────────────────────
    # [背景浮现] 常驻层：弱关联旧记忆的弱浮现，宁缺毋滥（允许 0 条）。
    # 0.55 是实验初值，须用真实正负例校准；与精排 0–1 分数各自独立。
    # 2026-12-05 提到 0.65：现有样本中 83% 的弱命中落在 0.55–0.65 区间。
    recall_surface_min_cosine: float = 0.65
    # 近 N 天高重要度补充：除 importance 与时间窗外，仍需满足最低原始余弦下限（防止闲聊误塞无关近事）。
    recall_surface_recent_days: int = 3
    recall_surface_recent_importance: float = 0.9
    recall_surface_recent_min_cosine: float = 0.55
    # 常驻层整块预算（token）：规格书 §6.2 上限 1200。
    recall_surface_max_tokens: int = 1200
    # 背景浮现质量门控 V2（Phase 1：区分正文/线索支持与短句语境双支撑；设为 false 可独立回退至 V1）。
    recall_surface_filter_v2: bool = False
    # 背景浮现 V1/V2 在线影子评测开关（仅对照记录，绝不改变实际上下文或召回状态；默认 false）。
    recall_surface_shadow_v2: bool = False
    # Cue 短线索提名门槛（§6.3 第 2 路）：同样是**原始余弦**实验初值。
    recall_cue_min_cosine: float = 0.55
    # 每周主题回顾分通道相似度门槛（原始余弦 [-1, 1]）：普通重复门槛低一些便于提名，
    # 超长主题（>3200字）关联/重复门槛更高，避免把泛相关短篇硬塞进大长篇。
    topic_review_duplicate_min_cosine: float = 0.80
    topic_review_idle_related_min_cosine: float = 0.78
    topic_review_long_min_cosine: float = 0.85

    # ── 月度认知整理（v112）──────────────────────────────────────
    # 每月 1 号对全部活跃 T3 做一次批次整理（合并/连线/升格/保留/沉淀）。
    # 默认关闭：开关打开也只是"到期才跑"，不会立刻动数据。
    cognition_review_enabled: bool = False
    # 单批规划输入预算（字符）。装不下就封批，上一批 done 后再开下一批。
    # 实际取本值与模型 token 窗口的保守字符折算预算中的较小者。
    cognition_review_batch_chars: int = 16000
    replacement_keep_tools: bool = True
    # 常驻线程多久看一次"是否到期"（秒）。不是整理频率：到期与否由
    # daily_cognition_review_state.next_due_at 决定（每月 1 号）。
    cognition_review_interval_seconds: int = 3600

    # ── 夜间主题巩固（Phase 2 / v127）─────────────────────────────
    # 凌晨 05:00 本地时区切日触发，主对话模型自主翻抽屉规划 + Worker 单主题沉淀摘要。
    # 默认关闭：开关打开也只是"到期才跑"，不会立刻动数据。
    nightly_consolidation_enabled: bool = False
    # 常驻线程多久看一次"是否到 05:00 切日 / 是否有未终结历史任务"（秒）。
    nightly_consolidation_interval_seconds: int = 300
    autonomous_wake_enabled: bool = False
    # run_shell 默认在隔离工作区内免确认执行（含自主唤醒）；设为 True 可恢复单次审批与唤醒拦截。
    run_shell_require_approval: bool = False
    autonomous_wake_interval_seconds: int = 60
    autonomous_wake_api_base: str = ""
    # 列车读书室数据目录；缺省使用数据库父目录下的 reading。
    reading_data_dir: Path | None = None

    def __post_init__(self) -> None:
        if not 1 <= self.core_memory_resident_limit <= 20:
            raise ValueError("AEVORA_T4_RESIDENT_LIMIT 必须在 1 到 20 之间")
        if not 1 <= self.core_memory_review_batch_size <= 20:
            raise ValueError("AEVORA_T4_REVIEW_BATCH_SIZE 必须在 1 到 20 之间")
        if self.distill_idle_scan_seconds < 5:
            raise ValueError("AEVORA_DISTILL_IDLE_SCAN_SECONDS 不得小于 5 秒")
        if self.distill_idle_max_per_round < 1:
            raise ValueError("AEVORA_DISTILL_IDLE_MAX_PER_ROUND 必须大于 0")
        if not 1 <= self.core_memory_pending_soft_limit <= 40:
            raise ValueError("AEVORA_T4_PENDING_SOFT_LIMIT 必须在 1 到 40 之间")
        if not self.core_memory_pending_soft_limit < self.core_memory_pending_hard_limit <= 80:
            raise ValueError("AEVORA_T4_PENDING_HARD_LIMIT 必须大于软线且不超过 80")
        if not 100 <= self.core_memory_resident_chars <= 12000:
            raise ValueError("AEVORA_T4_RESIDENT_CHARS 必须在 100 到 12000 之间")
        if not 100 <= self.core_memory_entry_chars <= self.core_memory_resident_chars:
            raise ValueError("AEVORA_T4_ENTRY_CHARS 必须在 100 到常驻总字符预算之间")
        if self.memory_imports_root is not None and not self.memory_imports_root.is_absolute():
            raise ValueError('AEVORA_MEMORY_IMPORTS_ROOT 必须是绝对路径')
        if not 200 <= self.topic_digest_body_chars <= 40_000:
            raise ValueError("AEVORA_TOPIC_DIGEST_BODY_CHARS 必须在 200 到 40000 之间")
        # v3 的余弦阈值是**原始余弦**（[-1, 1]），不能按旧映射尺度的 0–1 校验。
        if not -1.0 <= self.recall_surface_min_cosine <= 1.0:
            raise ValueError("AEVORA_RECALL_SURFACE_MIN_COSINE 必须在 -1 到 1 之间（原始余弦）")
        if not 1 <= self.recall_surface_recent_days <= 30:
            raise ValueError("AEVORA_RECALL_SURFACE_RECENT_DAYS 必须在 1 到 30 之间")
        if not 0.0 <= self.recall_surface_recent_importance <= 1.0:
            raise ValueError("AEVORA_RECALL_SURFACE_RECENT_IMPORTANCE 必须在 0 到 1 之间")
        if not -1.0 <= self.recall_surface_recent_min_cosine <= 1.0:
            raise ValueError("AEVORA_RECALL_SURFACE_RECENT_MIN_COSINE 必须在 -1 到 1 之间（原始余弦）")
        if not 200 <= self.recall_surface_max_tokens <= 4000:
            raise ValueError("AEVORA_RECALL_SURFACE_MAX_TOKENS 必须在 200 到 4000 之间")
        if not -1.0 <= self.recall_cue_min_cosine <= 1.0:
            raise ValueError("AEVORA_RECALL_CUE_MIN_COSINE 必须在 -1 到 1 之间（原始余弦）")
        for env_name, val in (
            ("AEVORA_TOPIC_REVIEW_DUPLICATE_MIN_COSINE", self.topic_review_duplicate_min_cosine),
            ("AEVORA_TOPIC_REVIEW_IDLE_RELATED_MIN_COSINE", self.topic_review_idle_related_min_cosine),
            ("AEVORA_TOPIC_REVIEW_LONG_MIN_COSINE", self.topic_review_long_min_cosine),
        ):
            if not -1.0 <= val <= 1.0:
                raise ValueError(f"{env_name} 必须在 -1 到 1 之间（原始余弦）")
        for name, value in (
            ("AEVORA_RECALL_FALLBACK_KEYWORD", self.recall_fallback_min_keyword_score),
            ("AEVORA_RECALL_FALLBACK_VECTOR", self.recall_fallback_min_vector_score),
        ):
            if value is not None and not 0.0 <= value <= 1.0:
                raise ValueError(f"{name} 必须在 0 到 1 之间（不设则留空）")
        if not 2000 <= self.cognition_review_batch_chars <= 200_000:
            raise ValueError("AEVORA_COGNITION_BATCH_CHARS 必须在 2000 到 200000 之间")
        if not 60 <= self.cognition_review_interval_seconds <= 86400:
            raise ValueError("AEVORA_COGNITION_INTERVAL_SECONDS 必须在 60 到 86400 秒之间")
        if not 10 <= self.autonomous_wake_interval_seconds <= 3600:
            raise ValueError('AEVORA_AUTONOMOUS_WAKE_INTERVAL_SECONDS 必须在 10 到 3600 之间')
        if not 60 <= self.nightly_consolidation_interval_seconds <= 86400:
            raise ValueError("AEVORA_NIGHTLY_CONSOLIDATION_INTERVAL_SECONDS 必须在 60 到 86400 秒之间")

    def ensure_dirs(self) -> None:
        for path in (self.root, self.db_path.parent, self.projects_dir,
                     self.artifacts_dir, self.daily_media_dir):
            path.mkdir(parents=True, exist_ok=True)


def load_settings() -> Settings:
    root = Path(_text("AEVORA_ROOT", "/opt/Aevora")).expanduser().resolve()
    db_path = Path(_text("AEVORA_DB_PATH", str(root / "data" / "aevora.db"))).expanduser().resolve()
    projects_dir = Path(_text("AEVORA_PROJECTS_DIR", str(root / "projects"))).expanduser().resolve()
    artifacts_dir = Path(_text("AEVORA_ARTIFACTS_DIR", str(root / "artifacts"))).expanduser().resolve()
    daily_media_dir = Path(
        _text("AEVORA_DAILY_MEDIA_DIR", str(root / "data" / "daily" / "media"))
    ).expanduser().resolve()
    frontend_dist = Path(
        _text("AEVORA_FRONTEND_DIST", str(root / "frontend" / "dist"))
    ).expanduser().resolve()

    return Settings(
        root=root,
        db_path=db_path,
        projects_dir=projects_dir,
        artifacts_dir=artifacts_dir,
        daily_media_dir=daily_media_dir,
        owner_id=_text("AEVORA_OWNER_ID", "owner"),
        owner_display_name=_text("AEVORA_OWNER_DISPLAY_NAME", "所有者"),
        owner_timezone=_text("AEVORA_OWNER_TIMEZONE", "Asia/Shanghai"),
        api_host=_text("AEVORA_API_HOST", "127.0.0.1"),
        api_port=_integer("AEVORA_API_PORT", 8081),
        worker_id=_text("AEVORA_WORKER_ID", "worker-1"),
        frontend_dist=frontend_dist,
        debug=_boolean("AEVORA_DEBUG", False),
        api_token=_text("AEVORA_API_TOKEN", ""),
        max_upload_bytes=_integer("AEVORA_MAX_UPLOAD_BYTES", 25 * 1024 * 1024),
        # 媒体预算（方案 §12）：base64 不计入文本字符预算，按原始字节单独限制。
        # 媒体原始字节与输入 token 分开核算；图片默认按 1024 tokens/图估算。
        daily_media_max_request_bytes=_integer(
            "AEVORA_DAILY_MEDIA_MAX_REQUEST_BYTES", 40 * 1024 * 1024),
        daily_media_image_estimated_tokens=_integer(
            "AEVORA_DAILY_MEDIA_IMAGE_ESTIMATED_TOKENS", 1024),
        codex_socket=_text("AEVORA_CODEX_SOCKET", ""),
        studio_codex_enabled=_boolean("AEVORA_STUDIO_CODEX_ENABLED", True),
        studio_codex_daily_limit=max(1, int(os.environ.get("AEVORA_STUDIO_CODEX_DAILY_LIMIT", "3"))),
        studio_codex_bin=os.environ.get("AEVORA_STUDIO_CODEX_BIN", "").strip(),
        studio_codex_home=os.environ.get("AEVORA_STUDIO_CODEX_HOME", "").strip(),
        studio_codex_timeout_seconds=max(10, int(os.environ.get("AEVORA_STUDIO_CODEX_TIMEOUT_SECONDS", "300"))),
        studio_preview_browsers_path=os.environ.get("AEVORA_STUDIO_PREVIEW_BROWSERS_PATH", "").strip(),
        studio_preview_socket=os.environ.get("AEVORA_STUDIO_PREVIEW_SOCKET", "").strip(),
        studio_preview_exchange_dir=os.environ.get("AEVORA_STUDIO_PREVIEW_EXCHANGE_DIR", "").strip(),
        studio_preview_group=os.environ.get("AEVORA_STUDIO_PREVIEW_GROUP", "").strip(),
        studio_preview_max_memory_mb=max(128, int(os.environ.get("AEVORA_STUDIO_PREVIEW_MAX_MEMORY_MB", "512"))),
        studio_sandbox_origin=os.environ.get("AEVORA_STUDIO_SANDBOX_ORIGIN", "").strip().rstrip("/"),
        core_memory_resident_limit=_integer("AEVORA_T4_RESIDENT_LIMIT", 5),
        core_memory_review_batch_size=_integer("AEVORA_T4_REVIEW_BATCH_SIZE", 3),
        core_memory_pending_soft_limit=_integer("AEVORA_T4_PENDING_SOFT_LIMIT", 3),
        core_memory_pending_hard_limit=_integer("AEVORA_T4_PENDING_HARD_LIMIT", 6),
        core_memory_resident_chars=_integer("AEVORA_T4_RESIDENT_CHARS", 6000),
        core_memory_entry_chars=_integer("AEVORA_T4_ENTRY_CHARS", 1500),
        recall_index_enabled=_boolean("AEVORA_RECALL_INDEX", False),
        recall_index_interval_seconds=_integer("AEVORA_RECALL_INDEX_INTERVAL", 30),
        distill_idle_enabled=_boolean("AEVORA_DISTILL_IDLE", False),
        distill_idle_scan_seconds=int(_text("AEVORA_DISTILL_IDLE_SCAN_SECONDS", "60")),
        distill_idle_max_per_round=int(_text("AEVORA_DISTILL_IDLE_MAX_PER_ROUND", "3")),
        distill_atomic_target_tokens=_integer("AEVORA_DISTILL_ATOMIC_TARGET_TOKENS", 7_000),
        distill_atomic_max_messages=_integer("AEVORA_DISTILL_ATOMIC_MAX_MESSAGES", 50),
        model_log_enabled=_boolean("AEVORA_MODEL_LOG", True),
        model_log_retention_days=_integer("AEVORA_MODEL_LOG_RETENTION_DAYS", 7),
        model_log_max_chars=_integer("AEVORA_MODEL_LOG_MAX_CHARS", 400_000),
        model_log_cleanup_seconds=_integer("AEVORA_MODEL_LOG_CLEANUP_SECONDS", 3600),
        recall_fallback_min_keyword_score=_optional_float("AEVORA_RECALL_FALLBACK_KEYWORD"),
        recall_fallback_min_vector_score=_optional_float("AEVORA_RECALL_FALLBACK_VECTOR"),
        recall_surface_min_cosine=_float("AEVORA_RECALL_SURFACE_MIN_COSINE", 0.65),
        recall_surface_recent_days=_integer("AEVORA_RECALL_SURFACE_RECENT_DAYS", 3),
        recall_surface_recent_importance=_float("AEVORA_RECALL_SURFACE_RECENT_IMPORTANCE", 0.9),
        recall_surface_recent_min_cosine=_float("AEVORA_RECALL_SURFACE_RECENT_MIN_COSINE", 0.55),
        recall_surface_max_tokens=_integer("AEVORA_RECALL_SURFACE_MAX_TOKENS", 1200),
        recall_surface_filter_v2=_boolean("AEVORA_RECALL_SURFACE_FILTER_V2", False),
        recall_surface_shadow_v2=_boolean("AEVORA_RECALL_SURFACE_SHADOW_V2", False),
        recall_cue_min_cosine=_float("AEVORA_RECALL_CUE_MIN_COSINE", 0.55),
        topic_review_duplicate_min_cosine=_float("AEVORA_TOPIC_REVIEW_DUPLICATE_MIN_COSINE", 0.80),
        topic_review_idle_related_min_cosine=_float("AEVORA_TOPIC_REVIEW_IDLE_RELATED_MIN_COSINE", 0.78),
        topic_review_long_min_cosine=_float("AEVORA_TOPIC_REVIEW_LONG_MIN_COSINE", 0.85),
        memory_imports_root=Path(os.environ['AEVORA_MEMORY_IMPORTS_ROOT']) if os.getenv('AEVORA_MEMORY_IMPORTS_ROOT') else None,
        topic_digest_body_chars=_integer("AEVORA_TOPIC_DIGEST_BODY_CHARS", 8_000),
        cognition_review_enabled=_boolean("AEVORA_COGNITION_REVIEW", False),
        cognition_review_batch_chars=_integer("AEVORA_COGNITION_BATCH_CHARS", 16000),
        replacement_keep_tools=_boolean("AEVORA_REPLACEMENT_KEEP_TOOLS", True),
        cognition_review_interval_seconds=_integer("AEVORA_COGNITION_INTERVAL_SECONDS", 3600),
        nightly_consolidation_enabled=_boolean("AEVORA_NIGHTLY_CONSOLIDATION", False),
        autonomous_wake_enabled=_boolean("AEVORA_AUTONOMOUS_WAKE", False),
        run_shell_require_approval=_boolean("AEVORA_RUN_SHELL_REQUIRE_APPROVAL", False),
        autonomous_wake_interval_seconds=_integer("AEVORA_AUTONOMOUS_WAKE_INTERVAL_SECONDS", 60),
        autonomous_wake_api_base=_text("AEVORA_AUTONOMOUS_WAKE_API_BASE", ""),
        reading_data_dir=(Path(os.environ["AEVORA_READING_DATA_DIR"]).expanduser().resolve() if os.getenv("AEVORA_READING_DATA_DIR", "").strip() else None),
        nightly_consolidation_interval_seconds=_integer(
            "AEVORA_NIGHTLY_CONSOLIDATION_INTERVAL_SECONDS", 300
        ),
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return load_settings()


def effective_reading_dir(settings: Settings) -> Path:
    """返回读书室数据根目录。默认落在数据库父目录下，保障测试 tmp_path 隔离。"""
    if settings.reading_data_dir is not None:
        return settings.reading_data_dir
    return settings.db_path.parent / "reading"
