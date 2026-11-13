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
    lease_seconds: int
    max_attempts: int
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
    sandbox_executor_enabled: bool = False
    sandbox_timeout_seconds: int = 300
    sandbox_memory: str = "256M"
    sandbox_pids: int = 256
    sandbox_disk_gate_gib: float = 10.0
    sandbox_disk_limit_mib: int = 2048
    sandbox_disk_sample_interval: float = 2.0
    sandbox_artifact_limit_bytes: int = 256 * 1024 * 1024
    # ── 提案起草模型（工作区专用）────────────────────────────────
    # 与日常区的 ``model_profiles.json`` **完全无关**：不读那个文件，也不用
    # 它的五个角色。三个理由：
    #   1. 起草只需要一个"结构化输出"的模型，不需要角色体系；
    #   2. 动日常区的配置就等于改变日常区行为，本阶段明确禁止；
    #   3. 这里的凭证只从环境变量取，不落盘，泄露面更小。
    # 三项都为空时，起草接口返回 503 并明确要求配置，不会静默降级。
    drafter_base_url: str = ""
    drafter_model: str = ""
    drafter_api_key: str = field(default="", repr=False)
    drafter_timeout_seconds: int = 60
    # T4 常驻名额与上下文预算，均可经环境变量调整；按人格分别生效。
    core_memory_resident_limit: int = 5
    core_memory_review_batch_size: int = 3
    core_memory_pending_soft_limit: int = 3
    core_memory_pending_hard_limit: int = 6
    core_memory_resident_chars: int = 6000
    core_memory_entry_chars: int = 1500
    # ── 主题材料池（第一步：判定试验）────────────────────────────
    # 后台判定只在显式启用的实例上跑：默认关闭，谁想开谁在 unit/env 里写
    # AEVORA_MATERIAL_JUDGE=1。不开时登记与面板照常工作，判定不发起任何模型调用。
    material_judge_enabled: bool = False
    # 判定循环的间隔（秒）。判定是网络调用，间隔太短只会把失败的批次反复重投。
    material_judge_interval_seconds: int = 60
    # 一次判定最多带多少份材料。真正的上限是下面那个字符预算，这里只是防止
    # 一次塞进几百份小材料把提示词撑成"检索题"。
    material_judge_batch_materials: int = 10
    # 单次判定的输入字符预算（按实际段落正文累加，**不截断正文**）。
    # 超出就少放几份；单份就超预算的，单独成批；超过两倍的标错误不送。
    material_judge_batch_chars: int = 12_000
    # 首次一次 + 最多两次补判。耗尽后停止自动调用，标 stalled 交人工看。
    material_judge_topup_rounds: int = 2
    # 领取后的有效期：超过这个时长还停在 judging，视为执行者已死，可被重新领取。
    material_judge_lease_seconds: int = 300

    # ── 主题摘要与候选综合（第二步）──────────────────────────────
    # 与判定分开开关：判定能跑、综合照样可以停（比如还没想清楚阈值）。
    # 只在显式启用的实例上跑，默认关闭。
    topic_digest_enabled: bool = False
    # 扫描间隔（秒）：到期扫描与综合触发放同一个 tick 里，顺序固定（先到期后综合）。
    topic_digest_interval_seconds: int = 60
    # 候选"数量达标"阈值：≥2 份材料，或单份 ≥3 段，且总段 ≥3。达标只是**有资格去问**。
    topic_digest_min_materials: int = 2
    topic_digest_min_paragraphs: int = 3
    # 候选轮次期限（天）：本轮首次积累起算，新增材料不延期。
    material_candidate_ttl_days: int = 14
    # 摘要正文上限（字）。超限判"输出不可用"，**不截断冒充完整结果**。
    topic_digest_body_chars: int = 8_000
    # 综合租约（秒）：不续期，超时即视为执行者已死，由扫描回收。
    topic_digest_lease_seconds: int = 300
    # 同一冻结输入最多自动调用几次。耗尽后 blocked，等人工恢复。
    topic_digest_attempts: int = 3
    # 聊天注入批次 T1 的总预算（tokens）。最新一份无论多长都完整注入；
    # 更早的从新往旧装入，装不下就不装、不截断（阶段三 3）。
    daily_t1_inject_tokens: int = 12_000

    # ── 已有摘要的增量更新（v107）────────────────────────────────
    # 与建档分开开关：可以让建档停、更新走，也可以反过来。
    # 默认关闭——本批只落地结构、迁移与积压接入，后台更新循环还没接。
    topic_update_enabled: bool = False
    # 更新轮的**最长等待触发线**（天）：攒不到数量阈值也至少看一次。
    # 按连续小时算，不是自然日。它是上限，不是频率：材料一天来两批、两批都
    # 达标，就是两次更新，当前没有"每日最多一次"的限制。
    topic_update_wait_days: int = 7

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

    # ── 召回底座（v110，docs/26）────────────────────────────────
    # 索引构建是本地拆段 + embedding 小模型调用，独立开关、默认关闭。
    # 不开时任务照常登记（同事务），只是没有 worker 去构建段落索引。
    recall_index_enabled: bool = False
    # 索引循环间隔（秒）。embedding 是网络调用，太短只会空转。
    recall_index_interval_seconds: int = 30
    # 自动召回引擎：v2 = 双来源检索 + RRF + 精排 + 注入前版本复核（docs/26），
    # v1 = 旧加权检索 + 冷却，只作回退开关。默认 v2：新链路接进聊天入口即
    # 生效，v1 留着是为了出问题能一条环境变量退回去，不是"还没接好"。
    recall_engine: str = "v2"
    # 单路兜底（精排不可用、只剩一条检索路径）的门槛，**用原检索通道的相关
    # 性分数**：关键词词面分（0–1，按 query token 覆盖率算）/ 向量相似度
    # （0–1，已从余弦映射）。不用 RRF 名次分——单路第一名必然拿满分，证明
    # 不了相关性。None = 未校准：本轮不注入（宁缺不噪，docs/26 §九）。
    recall_fallback_min_keyword_score: float | None = None
    recall_fallback_min_vector_score: float | None = None

    # ── 月度认知整理（v112）──────────────────────────────────────
    # 每月 1 号对全部活跃 T3 做一次批次整理（合并/连线/升格/保留/沉淀）。
    # 默认关闭：开关打开也只是"到期才跑"，不会立刻动数据。
    cognition_review_enabled: bool = False
    # 单批规划输入预算（字符）。装不下就封批，上一批 done 后再开下一批。
    # 实际取本值与模型 token 窗口的保守字符折算预算中的较小者。
    cognition_review_batch_chars: int = 16000
    # 常驻线程多久看一次"是否到期"（秒）。不是整理频率：到期与否由
    # daily_cognition_review_state.next_due_at 决定（每月 1 号）。
    cognition_review_interval_seconds: int = 3600

    def __post_init__(self) -> None:
        if not 1 <= self.sandbox_timeout_seconds <= 900:
            raise ValueError("AEVORA_JOB_TIMEOUT_SECONDS 必须在 1 到 900 秒之间")
        if self.sandbox_pids < 1:
            raise ValueError("AEVORA_JOB_PIDS 必须大于 0")
        if self.sandbox_disk_gate_gib < 0 or self.sandbox_disk_limit_mib < 1:
            raise ValueError("沙盒磁盘闸门不能为负数，watchdog 上限必须大于 0")
        if self.sandbox_disk_sample_interval < 0.2:
            raise ValueError("AEVORA_JOB_DISK_SAMPLE_SECONDS 不得小于 0.2 秒")
        if self.sandbox_artifact_limit_bytes < 1:
            raise ValueError("AEVORA_JOB_ARTIFACT_LIMIT_MIB 必须大于 0")
        if not 5 <= self.drafter_timeout_seconds <= 180:
            raise ValueError("AEVORA_DRAFTER_TIMEOUT_SECONDS 必须在 5 到 180 秒之间")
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
        if not 5 <= self.material_judge_interval_seconds <= 3600:
            raise ValueError("AEVORA_MATERIAL_JUDGE_INTERVAL 必须在 5 到 3600 秒之间")
        if not 1 <= self.material_judge_batch_materials <= 100:
            raise ValueError("AEVORA_MATERIAL_JUDGE_BATCH 必须在 1 到 100 份之间")
        if not 500 <= self.material_judge_batch_chars <= 200_000:
            raise ValueError("AEVORA_MATERIAL_JUDGE_CHARS 必须在 500 到 200000 之间")
        if not 0 <= self.material_judge_topup_rounds <= 5:
            raise ValueError("AEVORA_MATERIAL_JUDGE_TOPUP 必须在 0 到 5 之间")
        if not 30 <= self.material_judge_lease_seconds <= 3600:
            raise ValueError("AEVORA_MATERIAL_JUDGE_LEASE 必须在 30 到 3600 秒之间")
        if not 5 <= self.topic_digest_interval_seconds <= 3600:
            raise ValueError("AEVORA_TOPIC_DIGEST_INTERVAL 必须在 5 到 3600 秒之间")
        if not 1 <= self.topic_digest_min_materials <= 20:
            raise ValueError("AEVORA_TOPIC_DIGEST_MIN_MATERIALS 必须在 1 到 20 份之间")
        if not 1 <= self.topic_digest_min_paragraphs <= 50:
            raise ValueError("AEVORA_TOPIC_DIGEST_MIN_PARAGRAPHS 必须在 1 到 50 段之间")
        if not 1 <= self.material_candidate_ttl_days <= 90:
            raise ValueError("AEVORA_MATERIAL_CANDIDATE_TTL_DAYS 必须在 1 到 90 天之间")
        if not 200 <= self.topic_digest_body_chars <= 40_000:
            raise ValueError("AEVORA_TOPIC_DIGEST_BODY_CHARS 必须在 200 到 40000 之间")
        if not 30 <= self.topic_digest_lease_seconds <= 3600:
            raise ValueError("AEVORA_TOPIC_DIGEST_LEASE 必须在 30 到 3600 秒之间")
        if not 1 <= self.topic_digest_attempts <= 10:
            raise ValueError("AEVORA_TOPIC_DIGEST_ATTEMPTS 必须在 1 到 10 次之间")
        if not 2_000 <= self.daily_t1_inject_tokens <= 200_000:
            raise ValueError("AEVORA_T1_INJECT_TOKENS 必须在 2000 到 200000 之间")
        if not 1 <= self.topic_update_wait_days <= 30:
            raise ValueError("AEVORA_TOPIC_UPDATE_WAIT_DAYS 必须在 1 到 30 天之间")
        if self.recall_engine not in {"v1", "v2"}:
            raise ValueError("AEVORA_RECALL_ENGINE 只能是 v1 或 v2")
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

    def ensure_dirs(self) -> None:
        for path in (self.root, self.db_path.parent, self.projects_dir,
                     self.artifacts_dir, self.daily_media_dir):
            path.mkdir(parents=True, exist_ok=True)


def load_settings() -> Settings:
    root = Path(_text("AEVORA_ROOT", "/opt/aevora")).expanduser().resolve()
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
        lease_seconds=_integer("AEVORA_LEASE_SECONDS", 60),
        max_attempts=_integer("AEVORA_MAX_ATTEMPTS", 3),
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
        # 批次 T1 注入预算（阶段三 3）：多份 T1 从新往旧装入的总 tokens 上限。
        daily_t1_inject_tokens=_integer("AEVORA_T1_INJECT_TOKENS", 12_000),
        sandbox_executor_enabled=_boolean("AEVORA_SANDBOX_EXECUTOR_ENABLED", False),
        sandbox_timeout_seconds=_integer("AEVORA_JOB_TIMEOUT_SECONDS", 300),
        sandbox_memory=_text("AEVORA_JOB_MEMORY", "256M"),
        sandbox_pids=_integer("AEVORA_JOB_PIDS", 256),
        sandbox_disk_gate_gib=_float("AEVORA_JOB_DISK_GATE_GIB", 10.0),
        sandbox_disk_limit_mib=_integer("AEVORA_JOB_DISK_LIMIT_MIB", 2048),
        sandbox_disk_sample_interval=_float("AEVORA_JOB_DISK_SAMPLE_SECONDS", 2.0),
        sandbox_artifact_limit_bytes=_integer("AEVORA_JOB_ARTIFACT_LIMIT_MIB", 256) * 1024 * 1024,
        drafter_base_url=_text("AEVORA_DRAFTER_BASE_URL", ""),
        drafter_model=_text("AEVORA_DRAFTER_MODEL", ""),
        drafter_api_key=_text("AEVORA_DRAFTER_API_KEY", ""),
        drafter_timeout_seconds=_integer("AEVORA_DRAFTER_TIMEOUT_SECONDS", 60),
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
        recall_engine=_text("AEVORA_RECALL_ENGINE", "v2"),
        recall_fallback_min_keyword_score=_optional_float("AEVORA_RECALL_FALLBACK_KEYWORD"),
        recall_fallback_min_vector_score=_optional_float("AEVORA_RECALL_FALLBACK_VECTOR"),
        material_judge_enabled=_boolean("AEVORA_MATERIAL_JUDGE", False),
        material_judge_interval_seconds=_integer("AEVORA_MATERIAL_JUDGE_INTERVAL", 60),
        material_judge_batch_materials=_integer("AEVORA_MATERIAL_JUDGE_BATCH", 10),
        material_judge_batch_chars=_integer("AEVORA_MATERIAL_JUDGE_CHARS", 12_000),
        material_judge_topup_rounds=_integer("AEVORA_MATERIAL_JUDGE_TOPUP", 2),
        material_judge_lease_seconds=_integer("AEVORA_MATERIAL_JUDGE_LEASE", 300),
        topic_digest_enabled=_boolean("AEVORA_TOPIC_DIGEST", False),
        topic_digest_interval_seconds=_integer("AEVORA_TOPIC_DIGEST_INTERVAL", 60),
        topic_digest_min_materials=_integer("AEVORA_TOPIC_DIGEST_MIN_MATERIALS", 2),
        topic_digest_min_paragraphs=_integer("AEVORA_TOPIC_DIGEST_MIN_PARAGRAPHS", 3),
        material_candidate_ttl_days=_integer("AEVORA_MATERIAL_CANDIDATE_TTL_DAYS", 14),
        topic_digest_body_chars=_integer("AEVORA_TOPIC_DIGEST_BODY_CHARS", 8_000),
        topic_digest_lease_seconds=_integer("AEVORA_TOPIC_DIGEST_LEASE", 300),
        topic_digest_attempts=_integer("AEVORA_TOPIC_DIGEST_ATTEMPTS", 3),
        topic_update_enabled=_boolean("AEVORA_TOPIC_UPDATE", False),
        topic_update_wait_days=_integer("AEVORA_TOPIC_UPDATE_WAIT_DAYS", 7),
        cognition_review_enabled=_boolean("AEVORA_COGNITION_REVIEW", False),
        cognition_review_batch_chars=_integer("AEVORA_COGNITION_BATCH_CHARS", 16000),
        cognition_review_interval_seconds=_integer("AEVORA_COGNITION_INTERVAL_SECONDS", 3600),
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return load_settings()
