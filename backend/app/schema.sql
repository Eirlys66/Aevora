-- v133: atomic-only memory schema; explicit snapshot import/reset via upgrade_v133.py.
-- 完整基线；新库直接建表，既有库由显式升级／快照导入工具转换。
-- 源库、文件及配置的保全与实际切换边界见 docs/部署与恢复.md。
-- 设计原则：
--   1. 数据库是任务状态的唯一权威来源，进程内状态不承担队列或恢复职责；
--   2. 授权不是聊天文本推导出来的，必须是以提案版本为锚的结构化记录；
--   3. 事件表只追加、只追加单调序号，供客户端按游标补读；
--   4. 状态流转由服务层在事务内完成，事件与状态写在同一事务里。

PRAGMA foreign_keys = ON;

-- ─────────────────────────────── 元信息 ───────────────────────────────
CREATE TABLE IF NOT EXISTS meta (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- ─────────────────────────────── 项目 ───────────────────────────────
-- work_root 必须是 AEVORA_PROJECTS_DIR 下的真实目录；创建时由服务层校验。
CREATE TABLE IF NOT EXISTS projects (
    id              TEXT PRIMARY KEY,
    name            TEXT NOT NULL,
    goal            TEXT NOT NULL DEFAULT '',
    work_root       TEXT NOT NULL,
    current_summary TEXT NOT NULL DEFAULT '',
    status          TEXT NOT NULL DEFAULT 'active'
                    CHECK (status IN ('active', 'archived')),
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    UNIQUE (name),
    UNIQUE (work_root)
);

-- ─────────────────────────────── 任务 ───────────────────────────────
-- phase 是任务的业务阶段；只有 authorized 及之后的阶段才允许存在作业。
CREATE TABLE IF NOT EXISTS tasks (
    id                  TEXT PRIMARY KEY,
    project_id          TEXT NOT NULL REFERENCES projects (id) ON DELETE CASCADE,
    title               TEXT NOT NULL,
    goal                TEXT NOT NULL DEFAULT '',
    done_criteria       TEXT NOT NULL DEFAULT '',
    phase               TEXT NOT NULL DEFAULT 'discussion'
                        CHECK (phase IN (
                            'discussion',        -- 讨论/调查，服务端不提供写类工具
                            'proposal',          -- 已有待确认提案
                            'authorized',        -- 已授权，作业已创建
                            'executing',         -- 作业执行中
                            'awaiting_review',   -- 执行完成，待验收
                            'accepted',          -- 已验收
                            'failed',            -- 执行失败
                            'needs_verification',-- 副作用不确定，待核实
                            'cancelled'
                        )),
    current_proposal_id TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tasks_project ON tasks (project_id, created_at);

-- ─────────────────────────────── 消息 ───────────────────────────────
-- daily_ack_event: 若该条消息发送前触发了"每日首次确认"，记录对应的授权行，
-- 便于审计"这条消息是在哪次勾选确认下发出的"。
CREATE TABLE IF NOT EXISTS messages (
    id              TEXT PRIMARY KEY,
    task_id         TEXT NOT NULL REFERENCES tasks (id) ON DELETE CASCADE,
    role            TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'system')),
    author          TEXT NOT NULL,
    content         TEXT NOT NULL,
    attachments     TEXT NOT NULL DEFAULT '[]',
    daily_ack_auth  TEXT,
    created_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_messages_task ON messages (task_id, created_at);

-- ─────────────────────────────── 提案 ───────────────────────────────
-- 一个任务内版本号自增。project_root 与 capabilities 是授权绑定的两个关键维度：
-- 目录或能力清单任何变化都必须产生新版本，旧授权随之失效。
CREATE TABLE IF NOT EXISTS proposals (
    id            TEXT PRIMARY KEY,
    task_id       TEXT NOT NULL REFERENCES tasks (id) ON DELETE CASCADE,
    version       INTEGER NOT NULL,
    goal          TEXT NOT NULL,
    scope         TEXT NOT NULL DEFAULT '',
    command_argv  TEXT NOT NULL DEFAULT '[]',     -- JSON 数组；仅单条 argv，不经 shell
    capabilities  TEXT NOT NULL DEFAULT '[]',   -- JSON 数组：明确列出的低风险能力
    done_criteria TEXT NOT NULL DEFAULT '',
    risk_notes    TEXT NOT NULL DEFAULT '',
    project_root  TEXT NOT NULL,
    digest        TEXT NOT NULL,                -- 上述内容的规范化摘要哈希
    status        TEXT NOT NULL DEFAULT 'pending'
                  CHECK (status IN ('pending', 'confirmed', 'superseded')),
    created_at    TEXT NOT NULL,
    UNIQUE (task_id, version)
);

CREATE INDEX IF NOT EXISTS idx_proposals_task ON proposals (task_id, version DESC);

-- ─────────────────────────────── 授权 ───────────────────────────────
-- kind:
--   proposal_confirm  —— 用户点「按此方案执行」，一次性授权
--   default_consent   —— 用户勾选「同范围后续操作默认同意」，范围受 proposal_id 约束
-- 失效方式：invalidated_reason 非空即视为失效（提案换版、目录变更、能力变更、手动撤销）。
--
-- 注（2026-10-21 修订）：原 `last_daily_prompt_on` 列已删除。
-- 每日确认是**全局**语义（整个 Aevora 每个自然日一次），不该挂在任务级授权行上，
-- 现由 daily_acks 表按日期记录，见下。
CREATE TABLE IF NOT EXISTS authorizations (
    id                   TEXT PRIMARY KEY,
    task_id              TEXT NOT NULL REFERENCES tasks (id) ON DELETE CASCADE,
    proposal_id          TEXT NOT NULL REFERENCES proposals (id) ON DELETE CASCADE,
    proposal_version     INTEGER NOT NULL,
    proposal_digest      TEXT NOT NULL,
    kind                 TEXT NOT NULL CHECK (kind IN ('proposal_confirm', 'default_consent')),
    project_root         TEXT NOT NULL,
    capabilities         TEXT NOT NULL DEFAULT '[]',  -- JSON：实际授予的能力清单
    source               TEXT NOT NULL,               -- ui_button / ui_checkbox / api
    confirmed_by         TEXT NOT NULL,
    confirmed_at         TEXT NOT NULL,
    invalidated_at       TEXT,
    invalidated_reason   TEXT
);

CREATE INDEX IF NOT EXISTS idx_auth_task ON authorizations (task_id, kind, invalidated_at);

-- ─────────────────────── 每日确认（全局 · 按自然日） ───────────────────────
-- 为什么独立成表而不是 authorization 上的一个字段：
--   授权是**任务级**对象，而「今天是否已确认」是**系统级**状态。
--   两者混在一起会导致同一自然日里每个任务各弹一次确认框，与「每天最多打扰一次」冲突。
-- day 作主键：天然全局唯一，同样的日期插第二次必然是 no-op（INSERT OR IGNORE），
-- 并发请求不会把同一天记成两次，也不会各弹一次。
CREATE TABLE IF NOT EXISTS daily_acks (
    day              TEXT PRIMARY KEY,           -- 所有者时区下的自然日 YYYY-MM-DD
    authorization_id TEXT,                       -- 触发当次确认的默认同意（审计用，可空）
    task_id          TEXT,                       -- 当时所在任务（审计用）
    project_id       TEXT,                       -- 当时所在项目（审计用）
    source           TEXT NOT NULL DEFAULT 'ui_dialog',
    confirmed_by     TEXT NOT NULL,
    confirmed_at     TEXT NOT NULL
);


-- ─────────────────────────────── 作业 ───────────────────────────────
-- 幂等键唯一，防止同一提案被重复排入执行。
-- 租约字段（lease_owner / lease_until / heartbeat_at）是 Worker 崩溃后恢复的依据。
CREATE TABLE IF NOT EXISTS jobs (
    id                TEXT PRIMARY KEY,
    task_id           TEXT NOT NULL REFERENCES tasks (id) ON DELETE CASCADE,
    authorization_id  TEXT NOT NULL REFERENCES authorizations (id) ON DELETE RESTRICT,
    proposal_id       TEXT NOT NULL REFERENCES proposals (id) ON DELETE RESTRICT,
    executor          TEXT NOT NULL DEFAULT 'null',
    status            TEXT NOT NULL DEFAULT 'queued'
                      CHECK (status IN (
                          'queued',
                          'leased',
                          'running',
                          'succeeded',
                          'failed',
                          'cancelled',
                          'needs_verification',
                          'not_implemented'
                      )),
    idempotency_key   TEXT NOT NULL UNIQUE,
    attempt           INTEGER NOT NULL DEFAULT 0,
    max_attempts      INTEGER NOT NULL DEFAULT 3,
    lease_owner       TEXT,
    lease_token       TEXT,
    lease_until       TEXT,
    heartbeat_at      TEXT,
    recovery_point    TEXT NOT NULL DEFAULT '{}',  -- JSON：恢复点
    cancel_requested  INTEGER NOT NULL DEFAULT 0,
    result_summary    TEXT NOT NULL DEFAULT '',
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_lease_until ON jobs(lease_until);


CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs (status, created_at);
CREATE INDEX IF NOT EXISTS idx_jobs_task ON jobs (task_id, created_at DESC);

-- ────────────────────────── 核实记录（v5）──────────────────────────
-- needs_verification 的出口。P0-5 关死了「改写终态」，所以「待核实」必须有一条
-- 独立通道才能结案，否则作业会永远卡在那里——那是另一种形式的骗人。
--
-- 三条刻意的设计，别顺手改掉：
--
-- 1. **没有 UNIQUE(job_id)**。上一版有，理由是"允许反复核实 = 允许按到通过为止"。
--    在能识别身份的前提下这个理由成立；在首版（无鉴权、只绑回环）它只带来一个后果：
--    一次误调或一次抢跑就把作业永久钉死，人再也纠正不回来。
--    所以改成"留痕而非禁止"：每次改判追加一条不可变记录 + 一条事件，
--    界面固定显示「已改判 N 次」——可见性解决问题，不靠不可逆。
-- 2. **记录不可改、不可删**：没有 UPDATE/DELETE 的代码路径。
--    jobs.status 永远等于最新一条记录（按 created_at, rowid 取最后一条）。
-- 3. **note 去空白后 ≥ 4 字符**：空备注的核实记录等于没有记录。
--    数据库 CHECK 是最后一道闸；服务层与模型层各有一道，三道都有意为之。
CREATE TABLE IF NOT EXISTS job_verifications (
    id          TEXT PRIMARY KEY,
    job_id      TEXT NOT NULL REFERENCES jobs (id) ON DELETE CASCADE,
    from_status TEXT NOT NULL,               -- needs_verification，或改判前的由核实产生的终态
    to_status   TEXT NOT NULL CHECK (to_status IN ('succeeded', 'failed', 'cancelled')),
    verdict     TEXT NOT NULL CHECK (verdict IN ('ok', 'not_ok', 'void')),
    verifier    TEXT NOT NULL,               -- 首版恒 local-unverified：不写 owner，因为证明不了
    note        TEXT NOT NULL,
    evidence    TEXT NOT NULL DEFAULT '[]',  -- JSON 数组：产物 id / rel_path / 输出摘要
    created_at  TEXT NOT NULL,
    CHECK (length(trim(note)) >= 4)
);

CREATE INDEX IF NOT EXISTS ix_job_verifications_job
    ON job_verifications (job_id, created_at);

-- ─────────────────────────────── 产物 ───────────────────────────────
-- v3（2026-10-22）：工作区文件与产物登记。
--
-- 存储策略：文件本体放在 AEVORA_ARTIFACTS_DIR 下，路径**全部由服务端生成**，
-- 客户端只能提供文件名（还要过 security.sanitize_filename 的白名单）。
-- 目录形状：<artifacts>/<项目名>/<任务 id 或 _unassigned>/<YYYY>/<MM>/<DD>/<产物 id>__<文件名>
--
-- rel_path  = 相对**该项目产物根**（<artifacts>/<项目名>/）的 POSIX 路径，
--             也就是"项目内相对路径"，给界面展示与审计用。
-- storage_path = 服务端绝对路径。只用于自己拼盘，**任何接口都不返回**；
--             下载时会再对它做一次 realpath 校验（防库被改后越界读文件）。
--
-- task_id / job_id 可空：允许不属于任何任务的项目级文件；首版执行器未接入，
-- job_id 实际恒为空，字段是为将来"执行器产出物自动登记"预留。
CREATE TABLE IF NOT EXISTS artifacts (
    id           TEXT PRIMARY KEY,
    project_id   TEXT NOT NULL REFERENCES projects (id) ON DELETE CASCADE,
    task_id      TEXT REFERENCES tasks (id) ON DELETE SET NULL,
    job_id       TEXT REFERENCES jobs (id) ON DELETE SET NULL,
    filename     TEXT NOT NULL,                     -- 展示用的原始文件名（已清洗）
    rel_path     TEXT NOT NULL,                     -- 项目内相对路径（posix）
    content_type TEXT NOT NULL DEFAULT 'application/octet-stream',
    kind         TEXT NOT NULL DEFAULT 'upload'
                 CHECK (kind IN ('upload', 'job_output')),
    size_bytes   INTEGER NOT NULL CHECK (size_bytes >= 0),
    sha256       TEXT NOT NULL,
    storage_path TEXT NOT NULL,                     -- 服务端绝对路径，不外发
    created_at   TEXT NOT NULL,
    UNIQUE (storage_path)
);

CREATE INDEX IF NOT EXISTS idx_artifacts_project ON artifacts (project_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_artifacts_task ON artifacts (task_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_artifacts_job ON artifacts (job_id);

-- ─────────────────────────────── 事件 ───────────────────────────────
-- seq 用 AUTOINCREMENT：单调递增且不复用（即使行被删除，序号也不回头），
-- 这是客户端游标补读的前提。事件表不设外键——审计记录不随业务对象删除而消失。
CREATE TABLE IF NOT EXISTS events (
    seq        INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT,
    task_id    TEXT,
    type       TEXT NOT NULL,
    payload    TEXT NOT NULL DEFAULT '{}',
    actor      TEXT NOT NULL DEFAULT 'system',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_task ON events (task_id, seq);
CREATE INDEX IF NOT EXISTS idx_events_project ON events (project_id, seq);

-- ───────────────────────────── 日常区 ─────────────────────────────
-- 人格内容与聊天模型角色只存通用 ID；人格记录不依赖工作区任务。
CREATE TABLE IF NOT EXISTS daily_personas (
    id             TEXT PRIMARY KEY,
    label          TEXT NOT NULL,
    ai_persona     TEXT NOT NULL DEFAULT '',
    user_persona   TEXT NOT NULL DEFAULT '',
    status         TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived')),
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    core_revision  INTEGER NOT NULL DEFAULT 1 CHECK (core_revision >= 1)
);

CREATE TABLE IF NOT EXISTS daily_conversations (
    id          TEXT PRIMARY KEY,
    persona_id  TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    title       TEXT NOT NULL DEFAULT '',
    -- 蒸馏后保留消息数（按会话保存）；NULL = 用默认值。这不是聊天窗口上限。
    retain_count INTEGER CHECK (retain_count IS NULL OR (retain_count >= 10 AND retain_count <= 500)),
    -- 会话级蒸馏互斥锁：running 且未过期时，同会话写入必须等待或明确重试。
    -- distill_owner 是租约持有者身份：提交/推进/放锁都必须核验持有权，
    -- 旧执行者租约过期被接管后不能再保存结果或释放新锁。
    distill_status TEXT CHECK (distill_status IS NULL OR distill_status = 'running'),
    distill_expires_at TEXT,
    distill_batch_id TEXT,
    distill_owner TEXT,
    -- 整理模式（按窗口保存）：retain=现有模式（保留 N 条 + 数量/字数触发），
    -- idle=空闲模式（空闲时长 + 未整理条数双条件），manual=只在用户点击时整理。
    -- 模式只决定"何时可以整理、本批保留多少"，不改写上面的 retain_count。
    distill_mode TEXT NOT NULL DEFAULT 'retain'
                 CHECK (distill_mode IN ('retain','idle','manual')),
    -- 空闲模式参数；NULL = 用默认值（20 分钟 / 10 条）。
    distill_idle_minutes      INTEGER
        CHECK (distill_idle_minutes IS NULL OR (distill_idle_minutes >= 10 AND distill_idle_minutes <= 50)),
    distill_idle_min_messages INTEGER
        CHECK (distill_idle_min_messages IS NULL OR (distill_idle_min_messages >= 5 AND distill_idle_min_messages <= 100)),
    -- 空闲计时锚点（专用列，不用 updated_at：发消息/改配置/蒸馏都会动 updated_at）。
    -- NULL = 当前没有空闲资格（有消息被接受、或正在回复）。回复与工具全部结束后写入。
    distill_idle_anchor_at TEXT,
    -- 自动蒸馏失败后的暂停位：置 1 后后台不再自动重试，只有用户明确重试才清。
    -- 新消息与改参数都不清它——否则"失败后继续聊两句"就悄悄恢复自动重试了。
    distill_auto_paused INTEGER NOT NULL DEFAULT 0 CHECK (distill_auto_paused IN (0,1)),
    distill_auto_error  TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    archived_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_daily_conversations_persona
    ON daily_conversations (persona_id, archived_at, updated_at DESC);

CREATE TABLE IF NOT EXISTS daily_turns (
    id                  TEXT PRIMARY KEY,
    conversation_id     TEXT NOT NULL REFERENCES daily_conversations (id) ON DELETE RESTRICT,
    idempotency_key     TEXT NOT NULL,
    request_digest      TEXT NOT NULL,
    status              TEXT NOT NULL CHECK (status IN ('pending', 'failed', 'completed')),
    attempt_count       INTEGER NOT NULL DEFAULT 1 CHECK (attempt_count > 0),
    -- 会话内递增序号：蒸馏范围按 turn 切分、批次进度定序都靠它。
    seq                 INTEGER,
    user_message_id     TEXT NOT NULL REFERENCES daily_source_messages (id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED,
    assistant_message_id TEXT REFERENCES daily_messages (id) ON DELETE RESTRICT,
    error_code          TEXT,
    -- @主题显式选择：JSON 字符串数组（保序去重，上限 5）；NULL = 未选择。
    -- 随回合持久化，重试沿用并重新解析当前有效版本；不参加原子整理。
    topic_ids           TEXT,
    turn_kind           TEXT NOT NULL DEFAULT 'user' CHECK (turn_kind IN ('user', 'autonomous_wake', 'cognition_introspect')),
    wake_meta_json      TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    UNIQUE (conversation_id, idempotency_key)
);

CREATE INDEX IF NOT EXISTS idx_daily_turns_conversation
    ON daily_turns (conversation_id, created_at);

CREATE UNIQUE INDEX IF NOT EXISTS idx_daily_turns_one_pending
    ON daily_turns (conversation_id) WHERE status = 'pending';

CREATE UNIQUE INDEX IF NOT EXISTS idx_daily_turns_conversation_seq
    ON daily_turns (conversation_id, seq) WHERE seq IS NOT NULL;

CREATE TABLE IF NOT EXISTS daily_source_messages (
    id              TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES daily_conversations (id) ON DELETE RESTRICT,
    turn_id         TEXT NOT NULL REFERENCES daily_turns (id) ON DELETE RESTRICT,
    content         TEXT NOT NULL,
    attachments     TEXT NOT NULL DEFAULT '[]',
    origin          TEXT NOT NULL DEFAULT 'chat_input',
    created_at      TEXT NOT NULL,
    UNIQUE (turn_id)
);

-- 助手输出与原始用户来源分表保存；正式记忆可追溯到 source message ID。
CREATE TABLE IF NOT EXISTS daily_messages (
    id              TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES daily_conversations (id) ON DELETE RESTRICT,
    turn_id         TEXT NOT NULL REFERENCES daily_turns (id) ON DELETE RESTRICT,
    role            TEXT NOT NULL DEFAULT 'assistant' CHECK (role = 'assistant'),
    content         TEXT NOT NULL,
    source_kind     TEXT NOT NULL DEFAULT 'model_output' CHECK (source_kind = 'model_output'),
    model_role      TEXT,
    model_name      TEXT,
    created_at      TEXT NOT NULL,
    UNIQUE (turn_id)
);

CREATE INDEX IF NOT EXISTS idx_daily_source_messages_conversation
    ON daily_source_messages (conversation_id, created_at, id);
CREATE INDEX IF NOT EXISTS idx_daily_messages_conversation
    ON daily_messages (conversation_id, created_at, id);

CREATE TABLE IF NOT EXISTS daily_events (
    seq             INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL REFERENCES daily_conversations (id) ON DELETE RESTRICT,
    turn_id         TEXT REFERENCES daily_turns (id) ON DELETE RESTRICT,
    type            TEXT NOT NULL,
    payload         TEXT NOT NULL DEFAULT '{}',
    created_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_daily_events_conversation
    ON daily_events (conversation_id, seq);
CREATE TABLE IF NOT EXISTS daily_distillations (
    id              TEXT PRIMARY KEY,
    operation_id    TEXT,
    conversation_id TEXT NOT NULL REFERENCES daily_conversations (id) ON DELETE RESTRICT,
    persona_id      TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    status          TEXT NOT NULL CHECK (status IN ('running', 'staged', 'succeeded', 'failed')),
    retain_count    INTEGER NOT NULL CHECK (retain_count >= 0 AND retain_count <= 500),
    trigger_source  TEXT NOT NULL DEFAULT 'existing_auto'
                    CHECK (trigger_source IN ('existing_auto','idle_auto','manual','recovery')),
    pending_before     INTEGER,
    remainder_messages INTEGER,
    first_turn_seq  INTEGER NOT NULL,
    last_turn_seq   INTEGER NOT NULL,
    message_count   INTEGER NOT NULL CHECK (message_count > 0),
    char_count      INTEGER NOT NULL CHECK (char_count > 0),
    digest          TEXT NOT NULL,
    scope_json      TEXT NOT NULL,
    owner_token     TEXT,
    attempt_count   INTEGER NOT NULL DEFAULT 1 CHECK (attempt_count > 0),
    error_code      TEXT,
    output_kind     TEXT NOT NULL DEFAULT 'atomic'
                    CHECK (output_kind = 'atomic'),
    staged_items_json TEXT CHECK (staged_items_json IS NULL OR json_valid(staged_items_json)),
    snapshot_path   TEXT,
    snapshot_sha256 TEXT CHECK (snapshot_sha256 IS NULL OR length(snapshot_sha256) = 64),
    atomic_count    INTEGER CHECK (atomic_count IS NULL OR atomic_count >= 0),
    is_empty_ok     INTEGER NOT NULL DEFAULT 0 CHECK (is_empty_ok IN (0, 1)),
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    finished_at     TEXT
);

CREATE INDEX IF NOT EXISTS idx_daily_distillations_conversation
    ON daily_distillations (conversation_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_daily_distillations_operation
    ON daily_distillations (conversation_id, operation_id, last_turn_seq);
-- 同一会话同一范围：至多一个进行中批次、至多一份成功原子批次。
CREATE UNIQUE INDEX IF NOT EXISTS idx_daily_distillations_active_digest
    ON daily_distillations (conversation_id, digest) WHERE status IN ('running', 'succeeded');

-- One invocation can produce several independent atomic batches. Legacy rows have no
-- provable operation identity and are treated as singleton groups when reading.
-- Kept separate from digest: a digest identifies source content, not an invocation.

-- 空闲调度只关心 idle 模式的活跃会话；部分索引避免每次扫描全表。
CREATE INDEX IF NOT EXISTS idx_daily_conversations_idle_scan
    ON daily_conversations (distill_idle_anchor_at)
    WHERE distill_mode = 'idle' AND archived_at IS NULL;

CREATE TABLE IF NOT EXISTS daily_emotion_cards (
    id                  TEXT PRIMARY KEY,
    persona_id          TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    title               TEXT NOT NULL,
    -- 一级类型：expression（自由表达）不参与认知整理提醒；reflection（反思）
    -- 是后续认知形成的候选材料。反思不等于正式认知。
    card_type           TEXT NOT NULL DEFAULT 'expression'
                        CHECK (card_type IN ('expression', 'reflection')),
    status              TEXT NOT NULL DEFAULT 'writing'
                        CHECK (status IN ('writing', 'active', 'archived', 'delete_pending', 'deleted', 'inconsistent')),
    current_revision_id TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    delete_requested_at TEXT,
    deleted_at          TEXT,
    UNIQUE (id, persona_id),
    FOREIGN KEY (id, current_revision_id)
        REFERENCES daily_emotion_card_revisions (card_id, id)
        ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED
);

CREATE TABLE IF NOT EXISTS daily_emotion_card_revisions (
    edit_actor TEXT CHECK(edit_actor IS NULL OR edit_actor IN ('owner','assistant','nightly')),
    id              TEXT PRIMARY KEY,
    card_id         TEXT NOT NULL,
    persona_id      TEXT NOT NULL,
    revision_no     INTEGER NOT NULL CHECK (revision_no > 0),
    title           TEXT NOT NULL,
    writer_role     TEXT NOT NULL DEFAULT 'assistant_primary'
                    CHECK (writer_role = 'assistant_primary'),
    relative_path   TEXT NOT NULL UNIQUE,
    sha256          TEXT NOT NULL CHECK (length(sha256) = 64),
    body_chars      INTEGER NOT NULL CHECK (body_chars >= 0),
    source_digest   TEXT NOT NULL,
    request_digest  TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    state           TEXT NOT NULL DEFAULT 'pending'
                    CHECK (state IN ('pending', 'current', 'superseded', 'inconsistent')),
    created_at      TEXT NOT NULL,
    UNIQUE (card_id, revision_no),
    UNIQUE (card_id, id),
    UNIQUE (persona_id, idempotency_key),
    FOREIGN KEY (card_id, persona_id)
        REFERENCES daily_emotion_cards (id, persona_id) ON DELETE RESTRICT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_daily_emotion_card_one_pending_revision
    ON daily_emotion_card_revisions (card_id) WHERE state = 'pending';
CREATE UNIQUE INDEX IF NOT EXISTS idx_daily_emotion_card_one_current_revision
    ON daily_emotion_card_revisions (card_id) WHERE state = 'current';
CREATE TRIGGER IF NOT EXISTS trg_daily_emotion_revision_metadata_immutable
BEFORE UPDATE OF id,card_id,persona_id,revision_no,title,writer_role,relative_path,sha256,
                 body_chars,source_digest,request_digest,idempotency_key,created_at
ON daily_emotion_card_revisions
BEGIN
    SELECT RAISE(ABORT, 'daily emotion revision metadata is immutable');
END;
CREATE TRIGGER IF NOT EXISTS trg_daily_emotion_revision_delete_guard
BEFORE DELETE ON daily_emotion_card_revisions
BEGIN
    SELECT RAISE(ABORT, 'daily emotion card revisions cannot be deleted');
END;
CREATE INDEX IF NOT EXISTS idx_daily_emotion_cards_persona_status_updated
    ON daily_emotion_cards (persona_id, status, updated_at DESC, id);

CREATE TABLE IF NOT EXISTS daily_emotion_card_sources (
    id                          INTEGER PRIMARY KEY AUTOINCREMENT,
    card_id                     TEXT NOT NULL,
    revision_id                 TEXT NOT NULL,
    persona_id                  TEXT NOT NULL,
    ordinal                     INTEGER NOT NULL CHECK (ordinal >= 0),
    source_user_message_id      TEXT REFERENCES daily_source_messages (id) ON DELETE RESTRICT,
    source_assistant_message_id TEXT REFERENCES daily_messages (id) ON DELETE RESTRICT,
    created_at                  TEXT NOT NULL,
    CHECK ((source_user_message_id IS NOT NULL) + (source_assistant_message_id IS NOT NULL) = 1),
    UNIQUE (revision_id, ordinal),
    FOREIGN KEY (card_id, revision_id)
        REFERENCES daily_emotion_card_revisions (card_id, id) ON DELETE RESTRICT,
    FOREIGN KEY (card_id, persona_id)
        REFERENCES daily_emotion_cards (id, persona_id) ON DELETE RESTRICT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_daily_emotion_source_user_unique
    ON daily_emotion_card_sources (revision_id, source_user_message_id)
    WHERE source_user_message_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_daily_emotion_source_assistant_unique
    ON daily_emotion_card_sources (revision_id, source_assistant_message_id)
    WHERE source_assistant_message_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_daily_emotion_sources_user
    ON daily_emotion_card_sources (source_user_message_id)
    WHERE source_user_message_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_daily_emotion_sources_assistant
    ON daily_emotion_card_sources (source_assistant_message_id)
    WHERE source_assistant_message_id IS NOT NULL;

-- 心语卡挂靠主题摘要，与原子挂靠互斥，由服务层同事务核验。
CREATE TABLE IF NOT EXISTS daily_topic_emotion_cards (
    persona_id     TEXT NOT NULL,
    topic_id       TEXT NOT NULL REFERENCES daily_topics (id) ON DELETE RESTRICT,
    card_id        TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    PRIMARY KEY (topic_id, card_id),
    FOREIGN KEY (card_id, persona_id)
        REFERENCES daily_emotion_cards (id, persona_id) ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS idx_daily_topic_emotion_cards_latest
    ON daily_topic_emotion_cards (topic_id, created_at DESC, card_id DESC);
CREATE INDEX IF NOT EXISTS idx_daily_topic_emotion_cards_card
    ON daily_topic_emotion_cards (card_id, topic_id);
CREATE TRIGGER IF NOT EXISTS trg_daily_topic_emotion_link_immutable_update
BEFORE UPDATE ON daily_topic_emotion_cards
BEGIN
    SELECT RAISE(ABORT, 'daily topic emotion links are immutable');
END;
CREATE TRIGGER IF NOT EXISTS trg_daily_topic_emotion_link_immutable_delete
BEFORE DELETE ON daily_topic_emotion_cards
BEGIN
    SELECT RAISE(ABORT, 'daily topic emotion links are immutable');
END;
CREATE TABLE IF NOT EXISTS daily_memory_events (
    seq                 INTEGER PRIMARY KEY AUTOINCREMENT,
    persona_id          TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    card_id             TEXT,
    card_revision_id    TEXT,
    type                TEXT NOT NULL,
    payload             TEXT NOT NULL DEFAULT '{}',
    created_at          TEXT NOT NULL,
    FOREIGN KEY (card_id, persona_id)
        REFERENCES daily_emotion_cards (id, persona_id) ON DELETE RESTRICT,
    FOREIGN KEY (card_id, card_revision_id)
        REFERENCES daily_emotion_card_revisions (card_id, id) ON DELETE RESTRICT,
    CHECK (card_revision_id IS NULL OR card_id IS NOT NULL)
);

CREATE INDEX IF NOT EXISTS idx_daily_memory_events_persona_seq
    ON daily_memory_events (persona_id, seq);

CREATE TRIGGER IF NOT EXISTS trg_daily_emotion_source_persona_insert
BEFORE INSERT ON daily_emotion_card_sources
BEGIN
    SELECT CASE
        WHEN NEW.source_user_message_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM daily_source_messages s
            JOIN daily_conversations c ON c.id=s.conversation_id
            WHERE s.id=NEW.source_user_message_id AND c.persona_id=NEW.persona_id
        ) THEN RAISE(ABORT, 'daily emotion source persona mismatch')
        WHEN NEW.source_assistant_message_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM daily_messages m
            JOIN daily_conversations c ON c.id=m.conversation_id
            WHERE m.id=NEW.source_assistant_message_id AND c.persona_id=NEW.persona_id
        ) THEN RAISE(ABORT, 'daily emotion source persona mismatch')
    END;
END;

CREATE TRIGGER IF NOT EXISTS trg_daily_emotion_source_immutable_update
BEFORE UPDATE ON daily_emotion_card_sources
BEGIN
    SELECT RAISE(ABORT, 'daily emotion source references are immutable');
END;
CREATE TRIGGER IF NOT EXISTS trg_daily_emotion_source_immutable_delete
BEFORE DELETE ON daily_emotion_card_sources
BEGIN
    SELECT RAISE(ABORT, 'daily emotion source references are immutable');
END;

CREATE TRIGGER IF NOT EXISTS trg_daily_memory_event_immutable_update
BEFORE UPDATE ON daily_memory_events
BEGIN
    SELECT RAISE(ABORT, 'daily memory events are immutable');
END;
CREATE TRIGGER IF NOT EXISTS trg_daily_memory_event_immutable_delete
BEFORE DELETE ON daily_memory_events
BEGIN
    SELECT RAISE(ABORT, 'daily memory events are immutable');
END;

CREATE UNIQUE INDEX IF NOT EXISTS idx_daily_conversations_id_persona
    ON daily_conversations (id, persona_id);

-- 认知实体、版本及冻结的聊天／反思卡来源。
CREATE TABLE IF NOT EXISTS daily_self_awareness (
    id                  TEXT PRIMARY KEY,
    persona_id          TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    title               TEXT NOT NULL,
    status              TEXT NOT NULL DEFAULT 'active'
                        CHECK (status IN ('active','inactive','archived','delete_pending','deleted','inconsistent')),
    -- 月度认知整理的连续未整理计数：整理到（合并/连线/升格/降级任一）即清零，
    -- 连续两次被放下自动降为 inactive。只在月度认知整理发生时推进；用户发起的
    -- 心语卡整理不计数。连线组共享组级计数（组内任一条被整理到 = 全组清零）。
    review_miss_count   INTEGER NOT NULL DEFAULT 0 CHECK (review_miss_count >= 0),
    -- 离开活跃区的去向附注（resolved_kind/resolved_into 成对出现，active 时为
    -- NULL）：merged = 内容已并入 resolved_into 指向的新条目；promoted = 本条
    -- 已升格为 resolved_into 指向的核心认知（T4）。两者都只是"为什么 inactive"
    -- 的痕迹，不是第三个状态。自动降级/模型判定降级不写去向。
    resolved_kind       TEXT CHECK (resolved_kind IS NULL OR resolved_kind IN ('merged','promoted')),
    resolved_into       TEXT,
    -- 产生渠道：curated = 月度整理（批次任务）产生或修订；chat = 对话中当场
    -- 形成（须附当时的对话原文）；reflection = 用户在「反思心语卡整理」里勾选
    -- 卡片后由模型形成（须附至少一张被选中的心语卡）。来源行照常登记，但不设
    -- 条数下限；只有 chat 渠道核验「至少一条对话原文」。
    origin              TEXT NOT NULL DEFAULT 'curated'
                        CHECK (origin IN ('chat','curated','reflection')),
    current_revision_id TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    UNIQUE (id, persona_id),
    FOREIGN KEY (id, current_revision_id)
        REFERENCES daily_self_awareness_revisions (self_awareness_id, id)
        ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED
);

CREATE TABLE IF NOT EXISTS daily_self_awareness_revisions (
    edit_actor TEXT CHECK(edit_actor IS NULL OR edit_actor IN ('owner','assistant','nightly')),
    id                  TEXT PRIMARY KEY,
    self_awareness_id   TEXT NOT NULL,
    persona_id          TEXT NOT NULL,
    revision_no         INTEGER NOT NULL CHECK (revision_no > 0),
    title               TEXT NOT NULL,
    relative_path       TEXT NOT NULL UNIQUE,
    sha256              TEXT NOT NULL CHECK (length(sha256) = 64),
    body_chars          INTEGER NOT NULL CHECK (body_chars > 0),
    request_digest      TEXT NOT NULL,
    idempotency_key     TEXT NOT NULL,
    state               TEXT NOT NULL DEFAULT 'pending'
                        CHECK (state IN ('pending','current','superseded','inconsistent')),
    created_at          TEXT NOT NULL,
    UNIQUE (self_awareness_id, revision_no),
    UNIQUE (self_awareness_id, id),
    UNIQUE (persona_id, idempotency_key),
    FOREIGN KEY (self_awareness_id, persona_id)
        REFERENCES daily_self_awareness (id, persona_id) ON DELETE RESTRICT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_daily_self_awareness_one_pending_revision
    ON daily_self_awareness_revisions (self_awareness_id) WHERE state = 'pending';
CREATE UNIQUE INDEX IF NOT EXISTS idx_daily_self_awareness_one_current_revision
    ON daily_self_awareness_revisions (self_awareness_id) WHERE state = 'current';
CREATE INDEX IF NOT EXISTS idx_daily_self_awareness_persona_status_updated
    ON daily_self_awareness (persona_id, status, updated_at DESC, id);

-- chat 渠道认知条目的对话原文出处：模型在日常交流中自主形成认知时，必须
-- 能追溯到当时的对话（用户原文）。curated 渠道不写这张表，前身版本依据登记在事件账本。
CREATE TABLE IF NOT EXISTS daily_self_awareness_chat_sources (
    revision_id            TEXT NOT NULL,
    self_awareness_id      TEXT NOT NULL,
    persona_id             TEXT NOT NULL,
    source_user_message_id TEXT NOT NULL REFERENCES daily_source_messages (id) ON DELETE RESTRICT,
    created_at             TEXT NOT NULL,
    PRIMARY KEY (revision_id, source_user_message_id),
    FOREIGN KEY (self_awareness_id, revision_id)
        REFERENCES daily_self_awareness_revisions (self_awareness_id, id) ON DELETE RESTRICT,
    FOREIGN KEY (self_awareness_id, persona_id)
        REFERENCES daily_self_awareness (id, persona_id) ON DELETE RESTRICT
);
CREATE INDEX IF NOT EXISTS idx_daily_sa_chat_sources_revision
    ON daily_self_awareness_chat_sources (self_awareness_id, revision_id);

-- 认知条目连线/合并痕迹（T3↔T3）：connected = 连线（对称，一行存一条边，
-- 查询双向展开；连线组共享整理状态）；merged_from = 本条由 related 指向的
-- 前身条目合并而来（前身不删除，标 inactive + resolved 附注指向本条）。
-- 合并后继是 T4 时不需要本表：daily_core_memory_t3_links 已承担该痕迹。
CREATE TABLE IF NOT EXISTS daily_cognition_links (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    persona_id       TEXT NOT NULL,
    entry_id         TEXT NOT NULL,
    related_entry_id TEXT NOT NULL,
    kind             TEXT NOT NULL CHECK (kind IN ('connected','merged_from')),
    created_at       TEXT NOT NULL,
    CHECK (entry_id <> related_entry_id),
    FOREIGN KEY (entry_id, persona_id)
        REFERENCES daily_self_awareness (id, persona_id) ON DELETE RESTRICT,
    FOREIGN KEY (related_entry_id, persona_id)
        REFERENCES daily_self_awareness (id, persona_id) ON DELETE RESTRICT,
    UNIQUE (entry_id, related_entry_id, kind)
);
CREATE INDEX IF NOT EXISTS idx_daily_cognition_links_entry
    ON daily_cognition_links (entry_id, kind);
CREATE INDEX IF NOT EXISTS idx_daily_cognition_links_related
    ON daily_cognition_links (related_entry_id, kind);

-- 来源门槛只约束 chat 渠道：每版须 ≥1 条对话原文。curated（月度整理）不设
-- 条数下限，来源行照常登记。来源行与 state 翻转同一事务写入，先插来源后
-- 翻 state 即可满足。
CREATE TRIGGER IF NOT EXISTS trg_daily_self_awareness_minimum_sources
BEFORE UPDATE OF state ON daily_self_awareness_revisions
WHEN NEW.state='current'
BEGIN
    SELECT RAISE(ABORT, 'chat T3 requires at least one conversation source')
    WHERE (SELECT origin FROM daily_self_awareness WHERE id=NEW.self_awareness_id) = 'chat'
      AND (SELECT COUNT(*) FROM daily_self_awareness_chat_sources source
           WHERE source.revision_id=NEW.id) < 1;
END;

CREATE TRIGGER IF NOT EXISTS trg_daily_self_awareness_revision_metadata_immutable
BEFORE UPDATE OF id,self_awareness_id,persona_id,revision_no,title,relative_path,sha256,
                 body_chars,request_digest,idempotency_key,created_at
ON daily_self_awareness_revisions
BEGIN
    SELECT RAISE(ABORT, 'daily self-awareness revision metadata is immutable');
END;
CREATE TRIGGER IF NOT EXISTS trg_daily_self_awareness_revision_delete_guard
BEFORE DELETE ON daily_self_awareness_revisions
BEGIN
    SELECT RAISE(ABORT, 'daily self-awareness revisions cannot be deleted');
END;

CREATE TABLE IF NOT EXISTS daily_self_awareness_events (
    seq                 INTEGER PRIMARY KEY AUTOINCREMENT,
    self_awareness_id   TEXT NOT NULL,
    revision_id         TEXT,
    persona_id          TEXT NOT NULL,
    type                TEXT NOT NULL,
    payload             TEXT NOT NULL DEFAULT '{}',
    created_at          TEXT NOT NULL,
    FOREIGN KEY (self_awareness_id, persona_id)
        REFERENCES daily_self_awareness (id, persona_id) ON DELETE RESTRICT,
    FOREIGN KEY (self_awareness_id, revision_id)
        REFERENCES daily_self_awareness_revisions (self_awareness_id, id) ON DELETE RESTRICT
);
CREATE INDEX IF NOT EXISTS idx_daily_self_awareness_events_persona_seq
    ON daily_self_awareness_events (persona_id, seq);
CREATE TRIGGER IF NOT EXISTS trg_daily_self_awareness_event_immutable_update
BEFORE UPDATE ON daily_self_awareness_events
BEGIN
    SELECT RAISE(ABORT, 'daily self-awareness events are immutable');
END;
CREATE TRIGGER IF NOT EXISTS trg_daily_self_awareness_event_immutable_delete
BEFORE DELETE ON daily_self_awareness_events
BEGIN
    SELECT RAISE(ABORT, 'daily self-awareness events are immutable');
END;

CREATE TABLE IF NOT EXISTS daily_core_memories (
    id                  TEXT PRIMARY KEY,
    persona_id          TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    title               TEXT NOT NULL,
    status              TEXT NOT NULL DEFAULT 'active'
                        CHECK (status IN ('active','archived','deleted','inconsistent')),
    residency_state     TEXT NOT NULL CHECK (residency_state IN ('resident','pending_review','nonresident')),
    current_revision_id TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    UNIQUE (id, persona_id),
    FOREIGN KEY (id, current_revision_id)
        REFERENCES daily_core_memory_revisions (core_memory_id, id)
        ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED
);

CREATE TABLE IF NOT EXISTS daily_core_memory_revisions (
    edit_actor TEXT CHECK(edit_actor IS NULL OR edit_actor IN ('owner','assistant','nightly')),
    id              TEXT PRIMARY KEY,
    core_memory_id  TEXT NOT NULL,
    persona_id      TEXT NOT NULL,
    revision_no     INTEGER NOT NULL CHECK (revision_no > 0),
    title           TEXT NOT NULL,
    relative_path   TEXT NOT NULL UNIQUE,
    sha256          TEXT NOT NULL CHECK (length(sha256) = 64),
    body_chars      INTEGER NOT NULL CHECK (body_chars > 0),
    request_digest  TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    state           TEXT NOT NULL DEFAULT 'pending'
                    CHECK (state IN ('pending','current','superseded','inconsistent')),
    created_at      TEXT NOT NULL,
    UNIQUE (core_memory_id, revision_no),
    UNIQUE (core_memory_id, id),
    UNIQUE (persona_id, idempotency_key),
    FOREIGN KEY (core_memory_id, persona_id)
        REFERENCES daily_core_memories (id, persona_id) ON DELETE RESTRICT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_daily_core_memory_one_pending_revision
    ON daily_core_memory_revisions (core_memory_id) WHERE state='pending';
CREATE UNIQUE INDEX IF NOT EXISTS idx_daily_core_memory_one_current_revision
    ON daily_core_memory_revisions (core_memory_id) WHERE state='current';
CREATE INDEX IF NOT EXISTS idx_daily_core_memories_persona_residency
    ON daily_core_memories (persona_id, status, residency_state, updated_at DESC);
CREATE TRIGGER IF NOT EXISTS trg_daily_core_memory_revision_metadata_immutable
BEFORE UPDATE OF id,core_memory_id,persona_id,revision_no,title,relative_path,sha256,body_chars,
                 request_digest,idempotency_key,created_at
ON daily_core_memory_revisions
BEGIN
    SELECT RAISE(ABORT, 'daily core memory revision metadata is immutable');
END;
CREATE TRIGGER IF NOT EXISTS trg_daily_core_memory_revision_delete_guard
BEFORE DELETE ON daily_core_memory_revisions
BEGIN
    SELECT RAISE(ABORT, 'daily core memory revisions cannot be deleted');
END;

CREATE TABLE IF NOT EXISTS daily_core_memory_t3_links (
    core_memory_id TEXT NOT NULL,
    t3_id          TEXT NOT NULL,
    persona_id     TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    PRIMARY KEY (core_memory_id, t3_id),
    FOREIGN KEY (core_memory_id, persona_id)
        REFERENCES daily_core_memories (id, persona_id) ON DELETE RESTRICT,
    FOREIGN KEY (t3_id, persona_id)
        REFERENCES daily_self_awareness (id, persona_id) ON DELETE RESTRICT
);
CREATE INDEX IF NOT EXISTS idx_daily_core_memory_t3_links_t3
    ON daily_core_memory_t3_links (t3_id, persona_id);

CREATE TABLE IF NOT EXISTS daily_core_residency_state (
    persona_id                          TEXT PRIMARY KEY REFERENCES daily_personas (id) ON DELETE RESTRICT,
    pending_generation                  INTEGER NOT NULL DEFAULT 0 CHECK (pending_generation >= 0),
    last_attempt_pending_generation     INTEGER NOT NULL DEFAULT 0 CHECK (last_attempt_pending_generation >= 0),
    updated_at                          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS daily_core_memory_events (
    seq             INTEGER PRIMARY KEY AUTOINCREMENT,
    core_memory_id  TEXT,
    persona_id      TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    type            TEXT NOT NULL,
    payload         TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(payload)),
    created_at      TEXT NOT NULL,
    FOREIGN KEY (core_memory_id, persona_id)
        REFERENCES daily_core_memories (id, persona_id) ON DELETE RESTRICT
);
CREATE INDEX IF NOT EXISTS idx_daily_core_memory_events_persona_seq
    ON daily_core_memory_events (persona_id, seq);
CREATE TRIGGER IF NOT EXISTS trg_daily_core_memory_event_immutable_update
BEFORE UPDATE ON daily_core_memory_events
BEGIN
    SELECT RAISE(ABORT, 'daily core memory events are immutable');
END;
CREATE TRIGGER IF NOT EXISTS trg_daily_core_memory_event_immutable_delete
BEFORE DELETE ON daily_core_memory_events
BEGIN
    SELECT RAISE(ABORT, 'daily core memory events are immutable');
END;


-- 域：宽泛分类，名称与 ID 分离，按人格隔离。近义域只提示不自动合并。
CREATE TABLE IF NOT EXISTS daily_domains (
    id                  TEXT PRIMARY KEY,
    persona_id          TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    system_key          TEXT,
    name                TEXT NOT NULL,
    normalized_name     TEXT NOT NULL,
    scope               TEXT,
    aliases_json        TEXT NOT NULL DEFAULT '[]'
                        CHECK (json_valid(aliases_json)),
    origin              TEXT NOT NULL DEFAULT 'model'
                        CHECK (origin IN ('model','human')),
    status              TEXT NOT NULL DEFAULT 'active'
                        CHECK (status IN ('active','archived')),
    -- 兜底身份挂在**这一行**上，不挂在名字上：改名之后它还是兜底域。
    is_fallback         INTEGER NOT NULL DEFAULT 0
                        CHECK (is_fallback IN (0,1)),
    merged_into         TEXT,
    last_used_at        TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    UNIQUE (id, persona_id),
    UNIQUE (persona_id, normalized_name)
);
CREATE INDEX IF NOT EXISTS idx_daily_domains_persona
    ON daily_domains (persona_id, status, last_used_at);
CREATE UNIQUE INDEX IF NOT EXISTS uq_daily_domains_system_key
    ON daily_domains (persona_id, system_key) WHERE system_key IS NOT NULL;

-- 列由 db.py 用 ALTER 补到既有库上（新库在建表时已含）。

-- 列由 db.py 用 ALTER 补到既有库上（新库在建表时已含）。

-- 列由 db.py 用 ALTER 补到既有库上（新库在建表时已含）。

-- 列由 db.py 用 ALTER 补到既有库上（新库在建表时已含）；历史行默认 pipeline。

-- 列由 db.py 用 ALTER 补到既有库上（新库在建表时已含）；
-- 已有人格在这里做**一次**明确的初始化，此后读面板与生成清单都不再建域。

-- 每个人格最多一个兜底域。靠标记而不是靠名字，改名不会多出一个。
CREATE UNIQUE INDEX IF NOT EXISTS uq_daily_domains_fallback
    ON daily_domains (persona_id) WHERE is_fallback = 1;

-- 记录种子版本与处理时间，不按用户已经改过的名称重建域。
CREATE TABLE IF NOT EXISTS daily_domain_seeds (
    persona_id      TEXT PRIMARY KEY REFERENCES daily_personas (id) ON DELETE CASCADE,
    seed_version    INTEGER NOT NULL DEFAULT 1,
    seeded_at       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS daily_topics (
    id                  TEXT PRIMARY KEY,
    persona_id          TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    domain_id           TEXT REFERENCES daily_domains (id) ON DELETE RESTRICT,
    name                TEXT NOT NULL,
    normalized_name     TEXT NOT NULL,
    status              TEXT NOT NULL DEFAULT 'active'
                        CHECK (status IN ('active', 'archived')),
    origin              TEXT NOT NULL DEFAULT 'model'
                        CHECK (origin IN ('model', 'human')),
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    aliases_json        TEXT NOT NULL DEFAULT '[]'
                        CHECK (aliases_json IS NULL OR json_valid(aliases_json)),
    scope_desc          TEXT CHECK (scope_desc IS NULL OR length(scope_desc) <= 40),
    topic_embedding     TEXT,
    nightly_locked INTEGER NOT NULL DEFAULT 0 CHECK(nightly_locked IN (0,1)),
    UNIQUE (persona_id, normalized_name)
);
CREATE INDEX IF NOT EXISTS idx_daily_topics_persona_status
    ON daily_topics (persona_id, status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_daily_topics_persona_domain
    ON daily_topics (persona_id, domain_id, status);

-- ─────────────────────────────────────────────────────────────
-- 第二步：主题摘要与候选综合（v105）
--
-- 六张表各承担一件别的表替代不了的事：
--   digests          主题只有一份摘要头（active ⟺ 有摘要）
--   digest_revisions 版本只增不改，路径含独立 revision_id，产物永不覆盖
--   digest_sources   某一版摘要消费了哪些材料的哪些段落（发布时冻结快照）
--   dispositions     一条材料对一个目标、一个轮次的一次处理结果
CREATE TABLE IF NOT EXISTS daily_topic_digests (
    id                  TEXT PRIMARY KEY,
    persona_id          TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    topic_id            TEXT NOT NULL UNIQUE REFERENCES daily_topics (id) ON DELETE RESTRICT,
    -- active 的必要条件就是这一列非空：没有"正式主题却没有摘要"的中间态。
    current_revision_id TEXT,
    status              TEXT NOT NULL DEFAULT 'ok'
                        CHECK (status IN ('ok', 'needs_recheck')),
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

-- 摘要的一个版本。正文写文件，路径由 revision_id 决定（见 10.1）。
CREATE TABLE IF NOT EXISTS daily_topic_digest_revisions (
    edit_actor TEXT CHECK(edit_actor IS NULL OR edit_actor IN ('owner','assistant','nightly')),
    id              TEXT PRIMARY KEY,
    digest_id       TEXT NOT NULL REFERENCES daily_topic_digests (id) ON DELETE RESTRICT,
    persona_id      TEXT NOT NULL,
    topic_id        TEXT NOT NULL,
    revision_no     INTEGER NOT NULL CHECK (revision_no >= 1),
    title           TEXT NOT NULL,
    -- personas/<pid>/topic-digests/<topic_id>/revisions/<revision_id>.md
    relative_path   TEXT NOT NULL UNIQUE,
    sha256          TEXT NOT NULL CHECK (length(sha256) = 64),
    body_chars      INTEGER NOT NULL CHECK (body_chars >= 0),
    state           TEXT NOT NULL DEFAULT 'current'
                    CHECK (state IN ('current', 'superseded')),
    model_role      TEXT NOT NULL DEFAULT 'topic_digest',
    prompt_version  TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL,
    UNIQUE (digest_id, revision_no)
);
CREATE INDEX IF NOT EXISTS idx_daily_topic_digest_revisions_topic
    ON daily_topic_digest_revisions (persona_id, topic_id, created_at DESC);


-- ─────────────────────────────────────────────────────────────
-- 召回任务、段落、向量与同轮预留都是派生数据。
-- daily_recall_index登记／领取／发布；检索时复核当前权威版本。
-- 旧全局冷却与整篇向量表已移除，不存在回退引擎。

CREATE TABLE IF NOT EXISTS daily_recall_index_jobs (
    id                 TEXT PRIMARY KEY,
    persona_id         TEXT NOT NULL,
    source_kind        TEXT NOT NULL CHECK (source_kind IN ('topic_digest', 'atomic_memory', 'self_awareness')),
    entity_id          TEXT NOT NULL,
    target_revision_id TEXT NOT NULL,
    body_sha256        TEXT NOT NULL CHECK (length(body_sha256) = 64),
    parser_version     TEXT NOT NULL,
    embedding_model    TEXT NOT NULL DEFAULT '',
    generation         INTEGER NOT NULL CHECK (generation >= 1),
    status             TEXT NOT NULL DEFAULT 'pending'
                       CHECK (status IN ('pending', 'running', 'retry',
                                         'succeeded', 'superseded', 'failed')),
    attempts           INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_retry_at      TEXT,
    lease_token        TEXT,
    lease_until        TEXT,
    last_error         TEXT NOT NULL DEFAULT '',
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    started_at         TEXT,
    finished_at        TEXT,
    -- 任务指纹（docs/26 §五）：同指纹重复登记返回已有任务。
    UNIQUE (source_kind, entity_id, target_revision_id, body_sha256,
            parser_version, embedding_model)
);
CREATE INDEX IF NOT EXISTS idx_daily_recall_index_jobs_claim
    ON daily_recall_index_jobs (status, next_retry_at, created_at);
CREATE INDEX IF NOT EXISTS idx_daily_recall_index_jobs_entity
    ON daily_recall_index_jobs (persona_id, source_kind, entity_id);
CREATE TABLE IF NOT EXISTS daily_recall_passages (
    id               TEXT PRIMARY KEY,
    persona_id       TEXT NOT NULL,
    source_kind      TEXT NOT NULL CHECK (source_kind IN ('topic_digest', 'atomic_memory', 'self_awareness')),
    topic_id         TEXT,
    digest_id        TEXT,
    atomic_memory_id TEXT,
    entity_id        TEXT NOT NULL,
    revision_id     TEXT NOT NULL,
    paragraph_no    INTEGER NOT NULL CHECK (paragraph_no >= 1),
    char_start      INTEGER NOT NULL CHECK (char_start >= 0),
    char_end        INTEGER NOT NULL CHECK (char_end >= char_start),
    parser_version  TEXT NOT NULL,
    generation      INTEGER NOT NULL CHECK (generation >= 1),
    body_sha256     TEXT NOT NULL CHECK (length(body_sha256) = 64),
    passage_sha256  TEXT NOT NULL CHECK (length(passage_sha256) = 64),
    content         TEXT NOT NULL,
    state           TEXT NOT NULL DEFAULT 'active'
                    CHECK (state IN ('active', 'superseded')),
    created_at      TEXT NOT NULL,
    UNIQUE (revision_id, parser_version, generation, paragraph_no),
    CHECK ((source_kind='topic_digest' AND topic_id IS NOT NULL AND digest_id IS NOT NULL AND atomic_memory_id IS NULL) OR (source_kind='atomic_memory' AND atomic_memory_id IS NOT NULL AND topic_id IS NULL AND digest_id IS NULL) OR (source_kind='self_awareness' AND topic_id IS NULL AND digest_id IS NULL AND atomic_memory_id IS NULL))
);
CREATE INDEX IF NOT EXISTS idx_daily_recall_passages_entity
    ON daily_recall_passages (persona_id, source_kind, entity_id, state);
CREATE INDEX IF NOT EXISTS idx_daily_recall_passages_passage_sha
    ON daily_recall_passages (passage_sha256);

-- 段落向量。同段落内容换版本后 passage_id 会变；向量复用走
-- passage_sha256 + model 的内容寻址（见 daily_recall_index._compute_vectors）。
CREATE TABLE IF NOT EXISTS daily_recall_passage_embeddings (
    passage_id      TEXT NOT NULL
                    REFERENCES daily_recall_passages (id) ON DELETE RESTRICT,
    model           TEXT NOT NULL,
    dimensions      INTEGER NOT NULL CHECK (dimensions > 0),
    vector_json     TEXT NOT NULL CHECK (json_valid(vector_json)),
    passage_sha256  TEXT NOT NULL CHECK (length(passage_sha256) = 64),
    created_at      TEXT NOT NULL,
    -- v128：向量配方版本。输入拼装方式（前缀、截断、归一化）一变就加一，
    -- 旧配方向量按 recipe_version 判定过期后可整体重建，不靠人工记忆。
    recipe_version  TEXT NOT NULL DEFAULT 'r1',
    PRIMARY KEY (passage_id, model)
);

-- 同轮预留与观测（docs/26 §四4）：**不保存也不执行全局冷却**——同一记忆
-- 后续轮次仍可召回，这里只防同一轮并发重复注入。旧表的 cooldown 列不迁移。
CREATE TABLE IF NOT EXISTS daily_recall_state (
    persona_id       TEXT NOT NULL,
    source_kind      TEXT NOT NULL CHECK (source_kind IN ('topic_digest', 'atomic_memory', 'self_awareness')),
    entity_id        TEXT NOT NULL,
    revision_id      TEXT NOT NULL,
    reserved_turn_id TEXT,
    reserved_until   TEXT,
    last_recalled_at TEXT,
    recall_count     INTEGER NOT NULL DEFAULT 0 CHECK (recall_count >= 0),
    updated_at       TEXT NOT NULL,
    PRIMARY KEY (persona_id, source_kind, entity_id),
    CHECK (reserved_until IS NULL OR reserved_turn_id IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS idx_daily_recall_state_reservation
    ON daily_recall_state (persona_id, reserved_until)
    WHERE reserved_turn_id IS NOT NULL;

-- ── v128（Phase 3）：关键词与线索派生索引 ────────────────────────
-- FTS5 存**预分词**后的正文（jieba + 中文 2-gram），替代每次请求现场
-- 重拆全部来源正文。UNINDEXED 列只用于回表与过滤，不参与打分；权威正文
-- 仍以 daily_recall_passages.content 为准。
-- 失效规则：段落被 superseded 或来源修订换代时按 passage_id /
-- revision_id 删除对应行；tokenizer_version 变化即整表重建。
CREATE VIRTUAL TABLE IF NOT EXISTS daily_recall_fts USING fts5(
    passage_id        UNINDEXED,
    persona_id        UNINDEXED,
    source_kind       UNINDEXED,
    entity_id         UNINDEXED,
    revision_id       UNINDEXED,
    paragraph_no      UNINDEXED,
    parser_version    UNINDEXED,
    generation        UNINDEXED,
    tokenizer_version UNINDEXED,
    tokens,
    tokenize = 'unicode61 remove_diacritics 2'
);

-- 线索向量（Phase 3 §6.3 第 2 路）：原子记忆修订的 cues_json 每条线索
-- 一条向量。与段落正文向量分开存，避免线索污染正文候选；同一修订的
-- 多条线索各自提名，命中后回落到所属原子记忆。
CREATE TABLE IF NOT EXISTS daily_recall_cue_embeddings (
    persona_id       TEXT NOT NULL,
    atomic_memory_id TEXT NOT NULL,
    revision_id      TEXT NOT NULL,
    cue_no           INTEGER NOT NULL CHECK (cue_no >= 1),
    cue_text_sha256  TEXT NOT NULL CHECK (length(cue_text_sha256) = 64),
    model            TEXT NOT NULL,
    dimensions       INTEGER NOT NULL CHECK (dimensions > 0),
    vector_json      TEXT NOT NULL CHECK (json_valid(vector_json)),
    recipe_version   TEXT NOT NULL DEFAULT 'r1',
    created_at       TEXT NOT NULL,
    PRIMARY KEY (atomic_memory_id, revision_id, cue_no, model)
);
CREATE INDEX IF NOT EXISTS idx_daily_recall_cue_embeddings_revision
    ON daily_recall_cue_embeddings (persona_id, revision_id);

-- ── v112：月度认知整理（批次任务）────────────────────────────────
-- 每月 1 号对全部活跃 T3 整理一次：合并（产新 T3）/ 连线 / 升格（产新 T4）/
-- 保留不动 / 沉淀。装不下就封批（batch_no+1），上一批 done 前不开下一批。

CREATE TABLE IF NOT EXISTS daily_cognition_review_runs (
    id               TEXT PRIMARY KEY,
    persona_id       TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    month            TEXT NOT NULL CHECK (length(month) = 7),
    batch_no         INTEGER NOT NULL CHECK (batch_no > 0),
    status           TEXT NOT NULL DEFAULT 'running'
                     CHECK (status IN ('running','planned','applied','done','aborted')),
    token            TEXT NOT NULL,
    lease_expires_at TEXT NOT NULL,
    batch_chars      INTEGER NOT NULL CHECK (batch_chars > 0),
    plan_digest      TEXT,
    summary          TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(summary)),
    started_at       TEXT NOT NULL,
    finished_at      TEXT,
    created_at       TEXT NOT NULL,
    UNIQUE (persona_id, month, batch_no),
    UNIQUE (id, persona_id)
);

CREATE INDEX IF NOT EXISTS idx_daily_cognition_review_runs_persona
    ON daily_cognition_review_runs (persona_id, month DESC, batch_no DESC);

-- 一行一条决策。开批时先按 'pending' 落行（本批范围就是这张表的行集合），
-- 写计划时改 action；未提到的行由服务层按 keep 收口。
CREATE TABLE IF NOT EXISTS daily_cognition_review_items (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id        TEXT NOT NULL,
    persona_id    TEXT NOT NULL,
    t3_id         TEXT NOT NULL,
    action        TEXT NOT NULL DEFAULT 'pending'
                  CHECK (action IN ('pending','merge','link','promote','keep','sink')),
    target_t3_id  TEXT,
    result_id     TEXT,
    reason        TEXT,
    created_at    TEXT NOT NULL,
    applied_at    TEXT,
    UNIQUE (run_id, t3_id),
    FOREIGN KEY (run_id, persona_id)
        REFERENCES daily_cognition_review_runs (id, persona_id) ON DELETE RESTRICT,
    FOREIGN KEY (t3_id, persona_id)
        REFERENCES daily_self_awareness (id, persona_id) ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS idx_daily_cognition_review_items_run
    ON daily_cognition_review_items (run_id, action);
CREATE INDEX IF NOT EXISTS idx_daily_cognition_review_items_t3
    ON daily_cognition_review_items (t3_id, persona_id);

-- 一轮整理的名单：第一批开批时把当时全部活跃认知一次性落库，之后的分批只处理
-- 这份名单。整理期间新增的条目、本轮产生的合并产物都不在名单上，留到下月。
CREATE TABLE IF NOT EXISTS daily_cognition_review_roster (
    persona_id TEXT NOT NULL,
    month      TEXT NOT NULL CHECK (length(month) = 7),
    t3_id      TEXT NOT NULL,
    added_at   TEXT NOT NULL,
    PRIMARY KEY (persona_id, month, t3_id),
    FOREIGN KEY (persona_id) REFERENCES daily_personas (id) ON DELETE RESTRICT,
    FOREIGN KEY (t3_id, persona_id)
        REFERENCES daily_self_awareness (id, persona_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS daily_cognition_review_state (
    persona_id    TEXT PRIMARY KEY REFERENCES daily_personas (id) ON DELETE RESTRICT,
    last_month    TEXT,
    next_due_at   TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);

CREATE TRIGGER IF NOT EXISTS trg_daily_cognition_review_item_identity_immutable
BEFORE UPDATE OF run_id, persona_id, t3_id, created_at ON daily_cognition_review_items
BEGIN
    SELECT RAISE(ABORT, 'daily cognition review item identity is immutable');
END;

-- ── 用户整理：反思心语卡 → 认知条目 ────────────────────────────────
-- 与月度整理并列的第二条整理线：用户攒够若干反思卡后勾选送模型，由模型判断
-- 这批卡能否形成认知。它不参与 review_miss 计数，也不会新建/改造月度名单。

-- 一轮用户整理：一次提交 = 一轮，模型只调用一次。
CREATE TABLE IF NOT EXISTS daily_reflection_reviews (
    id             TEXT PRIMARY KEY,
    persona_id     TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    status         TEXT NOT NULL DEFAULT 'running'
                   CHECK (status IN ('running','done','aborted')),
    card_count     INTEGER NOT NULL CHECK (card_count > 0),
    model          TEXT NOT NULL DEFAULT '',
    prompt_version TEXT NOT NULL DEFAULT '',
    error          TEXT,
    started_at     TEXT NOT NULL,
    finished_at    TEXT
);

CREATE INDEX IF NOT EXISTS idx_daily_reflection_reviews_persona
    ON daily_reflection_reviews (persona_id, started_at DESC);

-- 逐卡结论。action：new = 新建 T3；merge = 内容并入已有 T3（target_t3_id 指向
-- 被并入的条目，produced_t3_id 同值）；skip = 不值得形成认知。已整理判定按
-- (card_id, card_revision_id)：卡片改过之后重新进入待整理，不算整理过。
CREATE TABLE IF NOT EXISTS daily_reflection_review_items (
    review_id        TEXT NOT NULL,
    persona_id       TEXT NOT NULL,
    card_id          TEXT NOT NULL,
    card_revision_id TEXT NOT NULL,
    action           TEXT NOT NULL CHECK (action IN ('new','merge','skip')),
    target_t3_id     TEXT,
    produced_t3_id   TEXT,
    reason           TEXT NOT NULL DEFAULT '',
    created_at       TEXT NOT NULL,
    PRIMARY KEY (review_id, card_id),
    FOREIGN KEY (review_id) REFERENCES daily_reflection_reviews (id) ON DELETE RESTRICT,
    FOREIGN KEY (card_id, persona_id)
        REFERENCES daily_emotion_cards (id, persona_id) ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS idx_daily_reflection_items_card
    ON daily_reflection_review_items (persona_id, card_id, card_revision_id);

-- 认知条目的冻结反思卡来源，与聊天原文来源按创建渠道分别记录。
CREATE TABLE IF NOT EXISTS daily_self_awareness_card_sources (
    revision_id        TEXT NOT NULL,
    self_awareness_id  TEXT NOT NULL,
    persona_id         TEXT NOT NULL,
    source_no          INTEGER NOT NULL CHECK (source_no > 0),
    card_id            TEXT NOT NULL,
    card_revision_id   TEXT NOT NULL,
    created_at         TEXT NOT NULL,
    PRIMARY KEY (revision_id, source_no),
    UNIQUE (revision_id, card_id),
    FOREIGN KEY (self_awareness_id, revision_id)
        REFERENCES daily_self_awareness_revisions (self_awareness_id, id) ON DELETE RESTRICT,
    FOREIGN KEY (self_awareness_id, persona_id)
        REFERENCES daily_self_awareness (id, persona_id) ON DELETE RESTRICT,
    FOREIGN KEY (card_id, persona_id)
        REFERENCES daily_emotion_cards (id, persona_id) ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS idx_daily_sa_card_sources_revision
    ON daily_self_awareness_card_sources (self_awareness_id, revision_id);


-- ════════════════ v116：日常区附件资源、消息关联、回合尝试与上下文记录 ════════════════
-- 上下文组合批次一（纯增量）。语义依据：项目外《Aevora-上下文组合实施方案》v2 §4。
-- 三层分离：原件（daily_assets）、可见聊天记录（daily_messages / daily_source_messages）、
-- 每次模型输入（daily_turn_context_items）互不替代；退出窗口不删除任何一层。

-- 附件资源：用户上传与模型生成的图片/文件原件。staging 不是 status——上传完成即
-- ready，是否已被消息引用由 daily_message_assets 判定；未引用 = 未发送暂存，
-- 不进相册。extraction_* 同时承载文件文本提取与图片视觉描述，就绪前不进蒸馏。
CREATE TABLE IF NOT EXISTS daily_assets (
    id                    TEXT PRIMARY KEY,
    persona_id            TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    conversation_id       TEXT NOT NULL REFERENCES daily_conversations (id) ON DELETE RESTRICT,
    kind                  TEXT NOT NULL CHECK (kind IN ('image', 'file')),
    origin                TEXT NOT NULL CHECK (origin IN ('user_upload', 'model_generated')),
    original_filename     TEXT,
    mime_type             TEXT NOT NULL,
    size_bytes            INTEGER NOT NULL CHECK (size_bytes > 0),
    sha256                TEXT NOT NULL,
    -- data/daily/media/ 下的相对路径；客户端与模型只见 asset_id，不给路径。
    storage_relpath       TEXT NOT NULL,
    width                 INTEGER,
    height                INTEGER,
    status                TEXT NOT NULL DEFAULT 'ready'
                          CHECK (status IN ('uploading', 'ready', 'failed', 'unavailable')),
    extraction_status     TEXT NOT NULL DEFAULT 'not_required'
                          CHECK (extraction_status IN ('not_required', 'pending', 'ready', 'failed', 'unsupported')),
    extracted_relpath     TEXT,
    extraction_version    TEXT,
    extraction_error_code TEXT,
    created_at            TEXT NOT NULL,
    -- 同会话同内容只保留一份资源；跨会话不去重（权限按会话隔离）。
    UNIQUE (conversation_id, sha256)
);

CREATE INDEX IF NOT EXISTS idx_daily_assets_persona
    ON daily_assets (persona_id, kind, created_at DESC);

-- 消息附件关联：已提交的关联必须且只能指向一种消息；同一轮内按 ordinal 保序。
-- 生成图片先关联到 attempt（见上下文记录），最终回答落库时再绑助手消息；
-- 生成成功但回答失败的资源保留为生成记录，不伪造最终助手消息。
CREATE TABLE IF NOT EXISTS daily_message_assets (
    id                   TEXT PRIMARY KEY,
    turn_id              TEXT NOT NULL REFERENCES daily_turns (id) ON DELETE RESTRICT,
    source_message_id    TEXT REFERENCES daily_source_messages (id) ON DELETE RESTRICT,
    assistant_message_id TEXT REFERENCES daily_messages (id) ON DELETE RESTRICT,
    asset_id             TEXT NOT NULL REFERENCES daily_assets (id) ON DELETE RESTRICT,
    ordinal              INTEGER NOT NULL CHECK (ordinal >= 0),
    purpose              TEXT NOT NULL DEFAULT 'user_attachment'
                         CHECK (purpose IN ('user_attachment', 'generated_output')),
    created_at           TEXT NOT NULL,
    CHECK ((source_message_id IS NULL) <> (assistant_message_id IS NULL))
);

CREATE INDEX IF NOT EXISTS idx_daily_message_assets_turn
    ON daily_message_assets (turn_id, ordinal);
CREATE INDEX IF NOT EXISTS idx_daily_message_assets_asset
    ON daily_message_assets (asset_id);

-- 回合执行尝试：每次重试独立成行，不同尝试的调用与召回不混合。旧历史没有
-- attempt 行，按纯文字兼容路径加载，不虚构工具或召回记录。
CREATE TABLE IF NOT EXISTS daily_turn_attempts (
    id                     TEXT PRIMARY KEY,
    turn_id                TEXT NOT NULL REFERENCES daily_turns (id) ON DELETE RESTRICT,
    attempt_no             INTEGER NOT NULL CHECK (attempt_no > 0),
    status                 TEXT NOT NULL CHECK (status IN ('running', 'failed', 'completed')),
    context_schema_version TEXT NOT NULL DEFAULT '1',
    created_at             TEXT NOT NULL,
    finished_at            TEXT,
    error_code             TEXT,
    UNIQUE (turn_id, attempt_no)
);

CREATE INDEX IF NOT EXISTS idx_daily_turn_attempts_turn
    ON daily_turn_attempts (turn_id, attempt_no DESC);

-- 回合上下文记录：当时实际提供给模型的内容（不是事件定位）。请求发送前暂存与
-- 工具过程的 sent_at 在上游 HTTP 成功后确认原样快照出站；NULL = 未确认，
-- 中断时不据此断言从未发送。背景记录保留既有写入时点；不是模型完成证明。
-- material_role 由服务端按来源确定，不能由模型声明；它决定蒸馏投影。
CREATE TABLE IF NOT EXISTS daily_turn_context_items (
    id                TEXT PRIMARY KEY,
    turn_id           TEXT NOT NULL REFERENCES daily_turns (id) ON DELETE RESTRICT,
    attempt_id        TEXT NOT NULL REFERENCES daily_turn_attempts (id) ON DELETE RESTRICT,
    ordinal           INTEGER NOT NULL CHECK (ordinal >= 0),
    owner_message_id  TEXT,
    kind              TEXT NOT NULL CHECK (kind IN (
                          'recalled_memory', 'explicit_topic', 'assistant_intermediate',
                          'tool_call_batch', 'tool_result', 'generated_asset', 'recovery_status')),
    payload_json      TEXT NOT NULL,
    payload_sha256    TEXT NOT NULL,
    trust_class       TEXT NOT NULL CHECK (trust_class IN (
                          'recalled_background', 'tool_data', 'external_data', 'assistant_output')),
    material_role     TEXT NOT NULL CHECK (material_role IN (
                          'original_evidence', 'memory_background', 'execution_state',
                          'tool_metadata')),
    source_kind       TEXT,
    entity_id         TEXT,
    revision_id       TEXT,
    paragraph_no      INTEGER,
    call_id           TEXT,
    created_at        TEXT NOT NULL,
    sent_at           TEXT
);

CREATE INDEX IF NOT EXISTS idx_daily_turn_context_items_turn
    ON daily_turn_context_items (turn_id, attempt_id, ordinal);
CREATE INDEX IF NOT EXISTS idx_daily_turn_context_items_entity
    ON daily_turn_context_items (entity_id, revision_id, paragraph_no);

-- ============================================================================
-- v118：日常区工具箱治理层（目录、授权、执行账、执行段）
--
-- 九张表，全部为新增；旧表只在 daily_turn_context_items 的 material_role
-- CHECK 上扩了一个 'tool_metadata'（不重建表，列与索引不变）。
--
-- 设计要点：
--   * 目录按 catalog_revision 版本化，旧版本不覆盖；model_alias 只在
--     "当前有效版本"内唯一（部分索引），旧版本让位但保留。
--   * 授权绑 tool_id（具体版本）与 approved_sha256，不按名字继承；换版本
--     就是新 tool_id，必须重新授权。
--   * 暂停状态放 daily_tool_segments，daily_turns / daily_turn_attempts 的
--     主状态 CHECK 不动（仍为 pending|failed|completed / running|failed|completed）。
--   * 执行账主键即对外 execution_id：同一次模型调用稳定，恢复只读已有结果。
--   * 审批记录模型不可自行置 approved / published。
-- ============================================================================

CREATE TABLE IF NOT EXISTS daily_tool_packages (
        id                 TEXT PRIMARY KEY,
        name               TEXT NOT NULL,
        purpose            TEXT,
        transport          TEXT NOT NULL CHECK (transport IN (
                               'remote_mcp', 'local_stdio', 'local_code', 'builtin')),
        endpoint           TEXT,
        runtime_manifest   TEXT,
        secret_ref         TEXT,
        status             TEXT NOT NULL DEFAULT 'unchecked' CHECK (status IN (
                               'unchecked', 'checking', 'ready', 'auth_failed',
                               'unreachable', 'catalog_error', 'removed')),
        config_revision    INTEGER NOT NULL DEFAULT 1 CHECK (config_revision > 0),
        catalog_revision   INTEGER NOT NULL DEFAULT 0 CHECK (catalog_revision >= 0),
        catalog_restrictions TEXT,
        guide_revision     INTEGER NOT NULL DEFAULT 0 CHECK (guide_revision >= 0),
        last_check_status  TEXT,
        last_check_error   TEXT,
        last_checked_at    TEXT,
        removed_at         TEXT,
        created_at         TEXT NOT NULL,
        updated_at         TEXT NOT NULL
    );

CREATE UNIQUE INDEX IF NOT EXISTS uq_daily_tool_packages_name_live
        ON daily_tool_packages (name) WHERE removed_at IS NULL;

CREATE INDEX IF NOT EXISTS idx_daily_tool_packages_status
        ON daily_tool_packages (status, removed_at);

CREATE TABLE IF NOT EXISTS daily_package_tools (
        id                TEXT PRIMARY KEY,
        package_id        TEXT NOT NULL REFERENCES daily_tool_packages (id) ON DELETE RESTRICT,
        tool_key          TEXT NOT NULL,
        remote_name       TEXT NOT NULL,
        model_alias       TEXT NOT NULL,
        catalog_revision  INTEGER NOT NULL CHECK (catalog_revision > 0),
        description       TEXT,
        input_schema      TEXT NOT NULL,
        schema_sha256     TEXT NOT NULL,
        capability_meta   TEXT,
        retired_at        TEXT,
        created_at        TEXT NOT NULL,
        UNIQUE (package_id, tool_key, catalog_revision)
    );

CREATE UNIQUE INDEX IF NOT EXISTS uq_daily_package_tools_alias_live
        ON daily_package_tools (model_alias) WHERE retired_at IS NULL;

CREATE INDEX IF NOT EXISTS idx_daily_package_tools_package
        ON daily_package_tools (package_id, catalog_revision);

CREATE TABLE IF NOT EXISTS daily_persona_tool_preferences (
        id               TEXT PRIMARY KEY,
        persona_id       TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
        package_id       TEXT NOT NULL REFERENCES daily_tool_packages (id) ON DELETE RESTRICT,
        enabled          INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
        injection_mode   TEXT NOT NULL DEFAULT 'demand'
                         CHECK (injection_mode IN ('fixed', 'demand')),
        policy_revision  INTEGER NOT NULL DEFAULT 1 CHECK (policy_revision > 0),
        created_at       TEXT NOT NULL,
        updated_at       TEXT NOT NULL,
        UNIQUE (persona_id, package_id)
    );

CREATE INDEX IF NOT EXISTS idx_daily_persona_tool_preferences_persona
        ON daily_persona_tool_preferences (persona_id, enabled);

CREATE TABLE IF NOT EXISTS daily_tool_grants (
        id               TEXT PRIMARY KEY,
        persona_id       TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
        tool_id          TEXT NOT NULL REFERENCES daily_package_tools (id) ON DELETE RESTRICT,
        approved_sha256  TEXT NOT NULL,
        action_class     TEXT NOT NULL CHECK (action_class IN (
                             'read', 'write', 'destructive', 'unknown')),
        policy           TEXT NOT NULL DEFAULT 'allow'
                         CHECK (policy IN ('allow', 'ask', 'deny')),
        policy_revision  INTEGER NOT NULL DEFAULT 1 CHECK (policy_revision > 0),
        granted_at       TEXT NOT NULL,
        revoked_at       TEXT,
        UNIQUE (persona_id, tool_id)
    );

CREATE INDEX IF NOT EXISTS idx_daily_tool_grants_persona
        ON daily_tool_grants (persona_id, revoked_at);

CREATE TABLE IF NOT EXISTS daily_tool_guides (
        id           TEXT PRIMARY KEY,
        package_id   TEXT NOT NULL REFERENCES daily_tool_packages (id) ON DELETE RESTRICT,
        revision     INTEGER NOT NULL CHECK (revision > 0),
        body         TEXT NOT NULL,
        body_sha256  TEXT NOT NULL,
        author       TEXT NOT NULL CHECK (author IN ('user', 'ai', 'system')),
        status       TEXT NOT NULL DEFAULT 'draft' CHECK (status IN (
                         'draft', 'proposed', 'published', 'superseded', 'retired')),
        reviewed_at  TEXT,
        reviewed_by  TEXT,
        created_at   TEXT NOT NULL,
        UNIQUE (package_id, revision)
    );

CREATE INDEX IF NOT EXISTS idx_daily_tool_guides_live
        ON daily_tool_guides (package_id, status);

CREATE TABLE IF NOT EXISTS daily_tool_experiences (
        id                    TEXT PRIMARY KEY,
        package_id            TEXT NOT NULL REFERENCES daily_tool_packages (id) ON DELETE RESTRICT,
        tool_id               TEXT REFERENCES daily_package_tools (id) ON DELETE RESTRICT,
        applies_sha256        TEXT,
        body                  TEXT NOT NULL,
        body_sha256           TEXT NOT NULL,
        evidence_execution_id TEXT,
        status                TEXT NOT NULL DEFAULT 'draft' CHECK (status IN (
                                  'draft', 'proposed', 'published', 'superseded', 'retired')),
        reviewed_at           TEXT,
        reviewed_by           TEXT,
        created_at            TEXT NOT NULL,
        persona_id            TEXT,
        scope                 TEXT NOT NULL DEFAULT 'shared' CHECK (scope IN ('personal', 'shared')),
        author_kind           TEXT NOT NULL DEFAULT 'user' CHECK (author_kind IN ('user', 'ai', 'system')),
        author_persona_id     TEXT,
        source_experience_id  TEXT REFERENCES daily_tool_experiences (id) ON DELETE SET NULL,
        revision              INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
        updated_at            TEXT,
        retired_reason        TEXT,
        idempotency_key       TEXT,
        evidence_source       TEXT NOT NULL DEFAULT 'unverified' CHECK (evidence_source IN (
                                  'execution_verified', 'execution_failed', 'user_correction', 'unverified')),
        previous_body         TEXT,
        previous_body_sha256  TEXT,
        previous_revision     INTEGER,
        previous_updated_at   TEXT,
        previous_applies_sha256 TEXT,
        previous_evidence_execution_id TEXT,
        previous_evidence_source TEXT
    );

CREATE INDEX IF NOT EXISTS idx_daily_tool_experiences_tool
        ON daily_tool_experiences (tool_id, status);

CREATE INDEX IF NOT EXISTS idx_daily_tool_experiences_pkg_scope
        ON daily_tool_experiences (package_id, scope, status);

CREATE INDEX IF NOT EXISTS idx_daily_tool_experiences_persona
        ON daily_tool_experiences (persona_id, package_id, status);

CREATE UNIQUE INDEX IF NOT EXISTS uq_daily_tool_experiences_idempotency
        ON daily_tool_experiences (persona_id, package_id, idempotency_key)
        WHERE idempotency_key IS NOT NULL;

-- Tool selections are a convenience cache, never a grant or a cached credential.
-- Every restored selection is filtered through the current persona grants/catalog.
CREATE TABLE IF NOT EXISTS daily_conversation_tool_loads (
    conversation_id TEXT NOT NULL REFERENCES daily_conversations(id) ON DELETE CASCADE,
    package_id TEXT NOT NULL REFERENCES daily_tool_packages(id) ON DELETE CASCADE,
    tool_names TEXT NOT NULL CHECK(json_valid(tool_names) AND json_type(tool_names)='array'),
    updated_at TEXT NOT NULL,
    PRIMARY KEY(conversation_id,package_id)
);

CREATE TABLE IF NOT EXISTS daily_tool_segments (
        id                TEXT PRIMARY KEY,
        turn_id           TEXT NOT NULL REFERENCES daily_turns (id) ON DELETE RESTRICT,
        attempt_id        TEXT NOT NULL REFERENCES daily_turn_attempts (id) ON DELETE RESTRICT,
        segment_no        INTEGER NOT NULL CHECK (segment_no > 0),
        status            TEXT NOT NULL CHECK (status IN (
                              'running', 'paused', 'completed', 'failed', 'stopped')),
        pause_reason      TEXT CHECK (pause_reason IN (
                              'budget', 'approval', 'context_capacity',
                              'unknown_effect', 'interrupted')),
        calls_used        INTEGER NOT NULL DEFAULT 0 CHECK (calls_used >= 0),
        rounds_used       INTEGER NOT NULL DEFAULT 0 CHECK (rounds_used >= 0),
        deadline_at       TEXT,
        cancel_requested  INTEGER NOT NULL DEFAULT 0 CHECK (cancel_requested IN (0, 1)),
        owner_token       TEXT NOT NULL,
        lease_expires_at  TEXT,
        created_at        TEXT NOT NULL,
        updated_at        TEXT NOT NULL,
        UNIQUE (attempt_id, segment_no)
    );

CREATE INDEX IF NOT EXISTS idx_daily_tool_segments_turn
        ON daily_tool_segments (turn_id, status);

CREATE TABLE IF NOT EXISTS daily_tool_executions (
        id             TEXT PRIMARY KEY,
        turn_id        TEXT REFERENCES daily_turns (id) ON DELETE RESTRICT,
        attempt_id     TEXT REFERENCES daily_turn_attempts (id) ON DELETE RESTRICT,
        segment_id     TEXT REFERENCES daily_tool_segments (id) ON DELETE RESTRICT,
        model_call_id  TEXT,
        response_seq   INTEGER,
        persona_id     TEXT NOT NULL,
        tool_id        TEXT REFERENCES daily_package_tools (id) ON DELETE RESTRICT,
        tool_name      TEXT NOT NULL,
        args_json      TEXT NOT NULL,
        args_sha256    TEXT NOT NULL,
        grant_id       TEXT REFERENCES daily_tool_grants (id) ON DELETE RESTRICT,
        status         TEXT NOT NULL CHECK (status IN (
                           'pending', 'running', 'succeeded', 'failed', 'unknown', 'denied')),
        result_ref     TEXT,
        result_excerpt TEXT,
        truncated      INTEGER NOT NULL DEFAULT 0 CHECK (truncated IN (0, 1)),
        error_code     TEXT,
        error_message  TEXT,
        started_at     TEXT,
        finished_at    TEXT,
        created_at     TEXT NOT NULL
    );

CREATE INDEX IF NOT EXISTS idx_daily_tool_executions_turn
        ON daily_tool_executions (turn_id, created_at);

CREATE INDEX IF NOT EXISTS idx_daily_tool_executions_segment
        ON daily_tool_executions (segment_id, status);

CREATE INDEX IF NOT EXISTS idx_daily_tool_executions_replay
        ON daily_tool_executions (tool_name, args_sha256);

CREATE TABLE IF NOT EXISTS daily_tool_approvals (
        id              TEXT PRIMARY KEY,
        persona_id      TEXT NOT NULL,
        conversation_id TEXT,
        turn_id         TEXT,
        tool_id         TEXT,
        scope_json      TEXT,
        display_json    TEXT,
        resumed_attempt_id TEXT REFERENCES daily_turn_attempts(id) ON DELETE RESTRICT,
        scope_sha256    TEXT,
        uses_allowed    INTEGER CHECK (uses_allowed IS NULL OR uses_allowed > 0),
        uses_used       INTEGER NOT NULL DEFAULT 0 CHECK (uses_used >= 0),
        status          TEXT NOT NULL DEFAULT 'pending' CHECK (status IN (
                            'pending', 'approved', 'rejected', 'expired')),
        requested_at    TEXT NOT NULL,
        decided_at      TEXT,
        decided_by      TEXT,
        expires_at      TEXT
    );

CREATE INDEX IF NOT EXISTS idx_daily_tool_approvals_pending
        ON daily_tool_approvals (status, requested_at);

CREATE INDEX IF NOT EXISTS idx_daily_tool_approvals_turn
        ON daily_tool_approvals (turn_id, status);

-- v122: chat presentation is separate from formal messages and memory input.
CREATE TABLE IF NOT EXISTS daily_chat_streams (
    attempt_id TEXT PRIMARY KEY REFERENCES daily_turn_attempts(id) ON DELETE RESTRICT,
    turn_id TEXT NOT NULL REFERENCES daily_turns(id) ON DELETE RESTRICT,
    owner_token TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('preparing','generating','tool_running','saving','stopping','completed','failed','interrupted')),
    seq INTEGER NOT NULL DEFAULT 0 CHECK(seq>=0),
    snapshot_json TEXT NOT NULL DEFAULT '[]',
    error_json TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK(cancel_requested IN (0,1)),
    retained INTEGER NOT NULL DEFAULT 1 CHECK(retained IN (0,1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_daily_chat_streams_turn ON daily_chat_streams(turn_id);
CREATE TABLE IF NOT EXISTS daily_chat_stream_events (
    attempt_id TEXT NOT NULL REFERENCES daily_chat_streams(attempt_id) ON DELETE RESTRICT,
    seq INTEGER NOT NULL CHECK(seq>0),
    type TEXT NOT NULL,
    model_request_id TEXT,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(attempt_id,seq)
);

-- Global memory prose. Exactly two content slots; rollback clears the previous slot.
CREATE TABLE IF NOT EXISTS daily_memory_prompts (
    key TEXT PRIMARY KEY,
    current_body TEXT NOT NULL CHECK(length(current_body) BETWEEN 1 AND 16000),
    current_revision TEXT NOT NULL,
    current_saved_at TEXT NOT NULL,
    previous_body TEXT CHECK(previous_body IS NULL OR length(previous_body) BETWEEN 1 AND 16000),
    previous_revision TEXT,
    previous_saved_at TEXT,
    last_request_id TEXT NOT NULL,
    last_request_digest TEXT NOT NULL,
    CHECK ((previous_body IS NULL AND previous_revision IS NULL AND previous_saved_at IS NULL)
        OR (previous_body IS NOT NULL AND previous_revision IS NOT NULL AND previous_saved_at IS NOT NULL))
);

-- Owner-only station notifications. Reading and resolving are independent.
CREATE TABLE IF NOT EXISTS starcore_notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key TEXT NOT NULL UNIQUE,
    issue_key TEXT,
    category TEXT NOT NULL CHECK(category IN ('reply','action','recovered')),
    kind TEXT NOT NULL,
    persona_id TEXT,
    conversation_id TEXT,
    message_id TEXT,
    source_kind TEXT NOT NULL,
    source_id TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    read_at TEXT,
    resolved_at TEXT,
    closed_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS starcore_one_open_issue
    ON starcore_notifications(issue_key) WHERE category='action' AND closed_at IS NULL;
CREATE INDEX IF NOT EXISTS starcore_feed ON starcore_notifications(category,updated_at DESC,id DESC);
CREATE INDEX IF NOT EXISTS starcore_reply ON starcore_notifications(conversation_id,message_id) WHERE category='reply';

-- Read receipts for ledger-derived activity cards; progress never clears a receipt.
CREATE TABLE IF NOT EXISTS starcore_activity_reads (
    activity_key TEXT PRIMARY KEY,
    read_at TEXT NOT NULL
);

-- ── v126：原子记忆底座（Phase 1）────────────────────────────────────
CREATE TABLE IF NOT EXISTS daily_atomic_memories (
    id                           TEXT PRIMARY KEY,
    batch_id                     TEXT REFERENCES daily_distillations (id) ON DELETE RESTRICT,
    item_ordinal                 INTEGER CHECK (item_ordinal IS NULL OR item_ordinal >= 0),
    persona_id                   TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    conversation_id              TEXT REFERENCES daily_conversations (id) ON DELETE RESTRICT,
    status                       TEXT NOT NULL DEFAULT 'active'
                                 CHECK (status IN ('active', 'archived', 'deleted')),
    current_revision_id          TEXT,
    domain_id                    TEXT NOT NULL REFERENCES daily_domains (id) ON DELETE RESTRICT,
    spoken_at                    TEXT NOT NULL,
    unresolved                   INTEGER NOT NULL DEFAULT 0 CHECK (unresolved IN (0, 1)),
    topic_id                     TEXT REFERENCES daily_topics (id) ON DELETE RESTRICT,
    absorbed_in_revision         TEXT,
    triage_status                TEXT NOT NULL DEFAULT 'pending'
                                 CHECK (triage_status IN ('pending', 'assigned', 'standalone')),
    nightly_reviewed_revision_id TEXT,
    nightly_reviewed_at          TEXT,
    created_at                   TEXT NOT NULL,
    updated_at                   TEXT NOT NULL,
    UNIQUE (id, persona_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_daily_atomic_memories_batch_ordinal
    ON daily_atomic_memories (batch_id, item_ordinal)
    WHERE batch_id IS NOT NULL AND item_ordinal IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_daily_atomic_memories_persona_status
    ON daily_atomic_memories (persona_id, status, spoken_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_daily_atomic_memories_triage
    ON daily_atomic_memories (persona_id, domain_id, triage_status, spoken_at ASC, id ASC);
CREATE INDEX IF NOT EXISTS idx_daily_atomic_memories_batch
    ON daily_atomic_memories (batch_id, item_ordinal)
    WHERE batch_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS daily_atomic_memory_revisions (
    id                    TEXT PRIMARY KEY,
    atomic_memory_id      TEXT NOT NULL,
    persona_id            TEXT NOT NULL,
    revision_no           INTEGER NOT NULL CHECK (revision_no >= 1),
    state                 TEXT NOT NULL CHECK (state IN ('current', 'superseded')),
    content               TEXT NOT NULL CHECK (length(trim(content)) > 0),
    content_sha256        TEXT NOT NULL CHECK (length(content_sha256) = 64),
    event_date            TEXT,
    event_date_precision  TEXT NOT NULL DEFAULT 'unknown'
                          CHECK (event_date_precision IN ('day', 'month', 'year', 'range', 'unknown')),
    event_date_end        TEXT,
    epistemic_status      TEXT NOT NULL DEFAULT 'reported'
                          CHECK (epistemic_status IN ('confirmed', 'reported', 'suggestion', 'speculation')),
    cues_json             TEXT NOT NULL DEFAULT '[]'
                          CHECK (json_valid(cues_json) AND json_type(cues_json) = 'array'),
    entities_json         TEXT NOT NULL DEFAULT '[]'
                          CHECK (json_valid(entities_json) AND json_type(entities_json) = 'array'),
    importance            REAL NOT NULL DEFAULT 0.5
                          CHECK (importance >= 0.0 AND importance <= 1.0),
    edit_origin           TEXT NOT NULL DEFAULT 'distill'
                          CHECK (edit_origin IN ('distill', 'human')),
    created_at            TEXT NOT NULL,
    UNIQUE (atomic_memory_id, revision_no),
    UNIQUE (atomic_memory_id, id),
    FOREIGN KEY (atomic_memory_id, persona_id)
        REFERENCES daily_atomic_memories (id, persona_id) ON DELETE RESTRICT
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_daily_atomic_memory_current_revision
    ON daily_atomic_memory_revisions (atomic_memory_id) WHERE state = 'current';
CREATE INDEX IF NOT EXISTS idx_daily_atomic_memory_revisions_lookup
    ON daily_atomic_memory_revisions (atomic_memory_id, revision_no DESC);

CREATE TABLE IF NOT EXISTS daily_atomic_memory_sources (
    id                          INTEGER PRIMARY KEY AUTOINCREMENT,
    atomic_memory_id            TEXT NOT NULL,
    revision_id                 TEXT NOT NULL,
    persona_id                  TEXT NOT NULL,
    ordinal                     INTEGER NOT NULL CHECK (ordinal >= 0),
    source_user_message_id      TEXT REFERENCES daily_source_messages (id) ON DELETE RESTRICT,
    source_assistant_message_id TEXT REFERENCES daily_messages (id) ON DELETE RESTRICT,
    source_content_sha256       TEXT NOT NULL CHECK (length(source_content_sha256) = 64),
    created_at                  TEXT NOT NULL,
    CHECK ((source_user_message_id IS NOT NULL) + (source_assistant_message_id IS NOT NULL) = 1),
    UNIQUE (revision_id, ordinal),
    FOREIGN KEY (atomic_memory_id, revision_id)
        REFERENCES daily_atomic_memory_revisions (atomic_memory_id, id) ON DELETE RESTRICT,
    FOREIGN KEY (atomic_memory_id, persona_id)
        REFERENCES daily_atomic_memories (id, persona_id) ON DELETE RESTRICT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_daily_atomic_source_user_unique
    ON daily_atomic_memory_sources (revision_id, source_user_message_id)
    WHERE source_user_message_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_daily_atomic_source_assistant_unique
    ON daily_atomic_memory_sources (revision_id, source_assistant_message_id)
    WHERE source_assistant_message_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_daily_atomic_sources_user
    ON daily_atomic_memory_sources (source_user_message_id)
    WHERE source_user_message_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_daily_atomic_sources_assistant
    ON daily_atomic_memory_sources (source_assistant_message_id)
    WHERE source_assistant_message_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS daily_atomic_memory_assets (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    atomic_memory_id   TEXT NOT NULL,
    revision_id        TEXT NOT NULL,
    persona_id         TEXT NOT NULL,
    asset_id           TEXT NOT NULL REFERENCES daily_assets (id) ON DELETE RESTRICT,
    asset_sha256       TEXT NOT NULL CHECK (length(asset_sha256) = 64),
    extraction_version TEXT NOT NULL DEFAULT '',
    created_at         TEXT NOT NULL,
    UNIQUE (revision_id, asset_id),
    FOREIGN KEY (atomic_memory_id, revision_id)
        REFERENCES daily_atomic_memory_revisions (atomic_memory_id, id) ON DELETE RESTRICT,
    FOREIGN KEY (atomic_memory_id, persona_id)
        REFERENCES daily_atomic_memories (id, persona_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS daily_atomic_memory_emotion_cards (
    persona_id       TEXT NOT NULL,
    atomic_memory_id TEXT NOT NULL,
    card_id          TEXT NOT NULL,
    created_at       TEXT NOT NULL,
    link_source      TEXT NOT NULL DEFAULT 'live_dialogue'
                     CHECK (link_source IN ('live_dialogue', 'daily_archive')),
    PRIMARY KEY (atomic_memory_id, card_id),
    FOREIGN KEY (atomic_memory_id, persona_id)
        REFERENCES daily_atomic_memories (id, persona_id) ON DELETE RESTRICT,
    FOREIGN KEY (card_id, persona_id)
        REFERENCES daily_emotion_cards (id, persona_id) ON DELETE RESTRICT
);
CREATE INDEX IF NOT EXISTS idx_daily_atomic_emotion_cards_latest
    ON daily_atomic_memory_emotion_cards (atomic_memory_id, created_at DESC, card_id DESC);
CREATE INDEX IF NOT EXISTS idx_daily_emotion_cards_atomic
    ON daily_atomic_memory_emotion_cards (card_id, atomic_memory_id);
CREATE TRIGGER IF NOT EXISTS trg_daily_atomic_emotion_link_immutable_update
BEFORE UPDATE ON daily_atomic_memory_emotion_cards
BEGIN
    SELECT RAISE(ABORT, 'daily atomic memory emotion links are immutable');
END;
CREATE TRIGGER IF NOT EXISTS trg_daily_atomic_emotion_link_immutable_delete
BEFORE DELETE ON daily_atomic_memory_emotion_cards
BEGIN
    SELECT RAISE(ABORT, 'daily atomic memory emotion links are immutable');
END;
-- ============================================================================
-- Phase 2 (v127)：夜间巩固 + 原子主题来源/处置 + 跨域连线
-- ============================================================================

-- daily_topics 扩展列（aliases_json / scope_desc / topic_embedding）由
-- upgrade_v127.py 以 ALTER TABLE 追加，此处不重复建表；空库基线按 db.py 的
-- SCHEMA_VERSION 建表时会包含这些列。

-- 夜间巩固运行表：一次 05:00 运行一个 persona 一条记录。
CREATE TABLE IF NOT EXISTS daily_nightly_runs (
    id                     TEXT PRIMARY KEY,
    persona_id             TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    run_date               TEXT NOT NULL,
    status                 TEXT NOT NULL DEFAULT 'planning'
                           CHECK (status IN ('planning', 'executing', 'completed',
                                             'failed', 'skipped')),
    lease_token            TEXT,
    lease_until            TEXT,
    reviewed_domains_json  TEXT NOT NULL DEFAULT '[]'
                           CHECK (json_valid(reviewed_domains_json)
                                  AND json_type(reviewed_domains_json) = 'array'),
    inspected_snapshot_json TEXT NOT NULL DEFAULT '{}'
                           CHECK (json_valid(inspected_snapshot_json)
                                  AND json_type(inspected_snapshot_json) = 'object'),
    last_rotated_domain_id TEXT,
    step_count             INTEGER NOT NULL DEFAULT 0 CHECK (step_count >= 0),
    fail_count             INTEGER NOT NULL DEFAULT 0 CHECK (fail_count >= 0),
    note                   TEXT,
    started_at             TEXT,
    finished_at            TEXT,
    created_at             TEXT NOT NULL,
    updated_at             TEXT NOT NULL,
    UNIQUE (persona_id, run_date)
);
CREATE INDEX IF NOT EXISTS idx_daily_nightly_runs_persona_date
    ON daily_nightly_runs (persona_id, run_date DESC);

-- 夜间计划单：一次运行内对一个域的一条处置计划。
CREATE TABLE IF NOT EXISTS daily_nightly_plan_items (
    id                      TEXT PRIMARY KEY,
    run_id                  TEXT NOT NULL REFERENCES daily_nightly_runs (id) ON DELETE RESTRICT,
    persona_id              TEXT NOT NULL,
    domain_id               TEXT NOT NULL REFERENCES daily_domains (id) ON DELETE RESTRICT,
    action                  TEXT NOT NULL
                            CHECK (action IN ('assign_existing', 'create_topic')),
    target_topic_id         TEXT NOT NULL,
    proposed_title          TEXT,
    proposed_scope_desc     TEXT CHECK (proposed_scope_desc IS NULL
                                        OR length(proposed_scope_desc) <= 40),
        proposal_sha256         TEXT CHECK (proposal_sha256 IS NULL
                                            OR length(proposal_sha256) = 64),
        topic_embedding         TEXT,
        atomic_refs_json        TEXT NOT NULL DEFAULT '[]'
                                CHECK (json_valid(atomic_refs_json)
                                       AND json_type(atomic_refs_json) = 'array'),
    base_digest_revision_id TEXT,
    merged_into_item_id     TEXT,
    status                  TEXT NOT NULL DEFAULT 'planned'
                            CHECK (status IN ('planned', 'running', 'artifact_ready',
                                              'succeeded', 'no_change', 'failed',
                                              'merged', 'invalidated')),
    lease_token             TEXT,
    lease_until             TEXT,
    staged_artifact_json    TEXT CHECK (staged_artifact_json IS NULL
                                        OR json_valid(staged_artifact_json)),
    result_topic_id         TEXT,
    result_digest_revision_id TEXT,
    created_topic           INTEGER CHECK (created_topic IS NULL OR created_topic IN (0, 1)),
    attempts                INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    error_code              TEXT,
    error_detail            TEXT,
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL,
    UNIQUE (run_id, domain_id, id)
);
CREATE INDEX IF NOT EXISTS idx_daily_nightly_plan_items_run
    ON daily_nightly_plan_items (run_id, status);
CREATE INDEX IF NOT EXISTS idx_daily_nightly_plan_items_domain
    ON daily_nightly_plan_items (persona_id, domain_id, status);

-- 主题摘要的冻结原子版本来源。
CREATE TABLE IF NOT EXISTS daily_topic_digest_atomic_sources (
    id                       TEXT PRIMARY KEY,
    digest_revision_id       TEXT NOT NULL
                             REFERENCES daily_topic_digest_revisions (id) ON DELETE RESTRICT,
    persona_id               TEXT NOT NULL,
    topic_id                 TEXT NOT NULL,
    atomic_memory_id         TEXT NOT NULL,
    atomic_revision_id       TEXT NOT NULL,
    disposition              TEXT NOT NULL
                             CHECK (disposition IN ('cited', 'covered')),
    carried_from_revision_id TEXT
                             REFERENCES daily_topic_digest_revisions (id) ON DELETE RESTRICT,
    coverage_basis           TEXT,
    created_at               TEXT NOT NULL,
    UNIQUE (digest_revision_id, atomic_memory_id, atomic_revision_id)
);
CREATE INDEX IF NOT EXISTS idx_daily_topic_digest_atomic_sources_topic
    ON daily_topic_digest_atomic_sources (topic_id, digest_revision_id);
CREATE INDEX IF NOT EXISTS idx_daily_topic_digest_atomic_sources_atomic
    ON daily_topic_digest_atomic_sources (atomic_memory_id, atomic_revision_id);

-- 原子记忆主题处置留痕表：精确区分 covered / absorbed / considered。
CREATE TABLE IF NOT EXISTS daily_atomic_topic_dispositions (
    id                     TEXT PRIMARY KEY,
    persona_id             TEXT NOT NULL,
    atomic_memory_id       TEXT NOT NULL,
    atomic_revision_id     TEXT NOT NULL,
    topic_id               TEXT NOT NULL,
    run_id                 TEXT,
    plan_item_id           TEXT,
    outcome                TEXT NOT NULL
                           CHECK (outcome IN ('covered', 'absorbed', 'considered')),
    digest_revision_id     TEXT
                           REFERENCES daily_topic_digest_revisions (id) ON DELETE RESTRICT,
    coverage_basis         TEXT,
    created_at             TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_daily_atomic_topic_dispositions_atomic
    ON daily_atomic_topic_dispositions (atomic_memory_id, atomic_revision_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_daily_atomic_topic_dispositions_topic
    ON daily_atomic_topic_dispositions (topic_id, created_at DESC);

-- 主题跨域连线表（仅表结构 + API，暂不做后台自动连线）。
CREATE TABLE IF NOT EXISTS daily_topic_links (
    id               TEXT PRIMARY KEY,
    persona_id       TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    source_topic_id  TEXT NOT NULL REFERENCES daily_topics (id) ON DELETE RESTRICT,
    target_topic_id  TEXT NOT NULL REFERENCES daily_topics (id) ON DELETE RESTRICT,
    relation_note    TEXT,
    created_by       TEXT NOT NULL DEFAULT 'model'
                     CHECK (created_by IN ('model', 'human')),
    status           TEXT NOT NULL DEFAULT 'active'
                     CHECK (status IN ('active', 'removed')),
    created_at       TEXT NOT NULL,
    CHECK (source_topic_id != target_topic_id),
    UNIQUE (persona_id, source_topic_id, target_topic_id)
);
CREATE INDEX IF NOT EXISTS idx_daily_topic_links_source
    ON daily_topic_links (source_topic_id, status);
CREATE INDEX IF NOT EXISTS idx_daily_topic_links_target
    ON daily_topic_links (target_topic_id, status);

-- 私密域「暗房信箱」：AI 写给用户的单向私密信，可定时解锁、由用户主动拆封。
-- 独立于普通记忆链路（不接 FTS / 向量 / 召回 / 蒸馏 / 夜间巩固 / 调试面板），
-- 正文只存库；展示状态 sealed/ready/opened 由 unlock_at、opened_at 实时算出。
-- conversation_id / turn_id 只是来源记录，故意不设外键：来源会话将来被删除
-- （含人工清理）不能顺带删掉信件，也不能反过来挡住删除操作。
CREATE TABLE IF NOT EXISTS daily_private_letters (
    id              TEXT PRIMARY KEY,
    persona_id      TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    conversation_id TEXT,
    turn_id         TEXT,
    title           TEXT NOT NULL DEFAULT '',
    body            TEXT NOT NULL CHECK (length(body) > 0),
    -- UTC ISO-8601（Z）；NULL = 写好就能拆。
    unlock_at       TEXT,
    -- UTC ISO-8601（Z）；首次拆封时间，AI 读取不写这里。
    opened_at       TEXT,
    status          TEXT NOT NULL DEFAULT 'active'
                    CHECK (status IN ('active', 'archived', 'deleted')),
    -- 同一操作的稳定身份：断线重试、恢复重放都不能写出第二封。
    idempotency_key TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    UNIQUE (persona_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS idx_daily_private_letters_persona_status
    ON daily_private_letters (persona_id, status, created_at DESC);

-- 世界书自定义提示词块：独立于核心人格，按 (persona_id, mode, sort_order) 稳定排序。
CREATE TABLE IF NOT EXISTS daily_worldbook_blocks (
    id              TEXT PRIMARY KEY,
    persona_id      TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    title           TEXT NOT NULL CHECK (length(trim(title)) > 0 AND length(title) <= 80),
    content         TEXT NOT NULL CHECK (length(trim(content)) > 0 AND length(content) <= 5000),
    mode            TEXT NOT NULL DEFAULT 'active'
                    CHECK (mode IN ('active', 'on_demand', 'disabled')),
    sort_order      INTEGER NOT NULL CHECK (sort_order >= 1),
    revision        INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
    idempotency_key TEXT,
    request_digest  TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    UNIQUE (persona_id, sort_order),
    UNIQUE (persona_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS idx_daily_worldbook_blocks_persona
    ON daily_worldbook_blocks (persona_id, mode, sort_order, created_at, id);

-- v131: durable owner-visible chat presentation, never model context.

CREATE TABLE IF NOT EXISTS daily_chat_display_segments (
 id TEXT PRIMARY KEY,
 conversation_id TEXT NOT NULL REFERENCES daily_conversations(id) ON DELETE RESTRICT,
 turn_id TEXT NOT NULL REFERENCES daily_turns(id) ON DELETE RESTRICT,
 attempt_id TEXT NOT NULL REFERENCES daily_turn_attempts(id) ON DELETE RESTRICT,
 ordinal INTEGER NOT NULL CHECK(ordinal > 0),
 model_request_id TEXT NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN ('thinking','public_process_text','answer','tool')),
 body TEXT NOT NULL DEFAULT '',
 status TEXT NOT NULL CHECK(status IN ('generating','running','completed','failed','interrupted','unknown','waiting_confirmation')),
 call_id TEXT,
 tool_name TEXT,
 arguments_preview TEXT NOT NULL DEFAULT '',
 result_preview TEXT NOT NULL DEFAULT '',
 context_item_id TEXT REFERENCES daily_turn_context_items(id) ON DELETE RESTRICT,
 message_id TEXT REFERENCES daily_messages(id) ON DELETE RESTRICT,
 answer_start INTEGER NOT NULL DEFAULT 0 CHECK(answer_start >= 0),
 answer_end INTEGER CHECK(answer_end IS NULL OR answer_end >= answer_start),
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL,
 UNIQUE(attempt_id, ordinal),
 UNIQUE(attempt_id, id)
);
CREATE INDEX IF NOT EXISTS idx_chat_display_conversation ON daily_chat_display_segments(conversation_id,turn_id,attempt_id,ordinal);

-- ── 自主意图基础层（v135：普通念头与自主待办）────────────────────

CREATE TABLE IF NOT EXISTS daily_thoughts (
    id              TEXT PRIMARY KEY,
    persona_id      TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE CASCADE,
    conversation_id TEXT REFERENCES daily_conversations (id) ON DELETE SET NULL,
    source_turn_id  TEXT REFERENCES daily_turns (id) ON DELETE SET NULL,
    content         TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived', 'deleted')),
    idempotency_key TEXT NOT NULL,
    decay_anchor_at TEXT NOT NULL,
    archived_at     TEXT,
    deleted_at      TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_daily_thoughts_persona_key
    ON daily_thoughts (persona_id, idempotency_key);
CREATE INDEX IF NOT EXISTS idx_daily_thoughts_persona_status
    ON daily_thoughts (persona_id, status, updated_at DESC);

CREATE TABLE IF NOT EXISTS daily_todos (
    id                      TEXT PRIMARY KEY,
    persona_id              TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE CASCADE,
    conversation_id         TEXT REFERENCES daily_conversations (id) ON DELETE SET NULL,
    source_turn_id          TEXT REFERENCES daily_turns (id) ON DELETE SET NULL,
    title                   TEXT NOT NULL,
    detail                  TEXT NOT NULL DEFAULT '',
    status                  TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'done', 'abandoned', 'deleted')),
    idempotency_key         TEXT NOT NULL,
    decay_anchor_at         TEXT NOT NULL,
    today_confirmed_at      TEXT,
    today_confirm_count     INTEGER NOT NULL DEFAULT 0,
    last_confirmed_turn_id  TEXT,
    completed_at            TEXT,
    abandoned_at            TEXT,
    abandon_reason          TEXT,
    deleted_at              TEXT,
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_daily_todos_persona_key
    ON daily_todos (persona_id, idempotency_key);
CREATE INDEX IF NOT EXISTS idx_daily_todos_persona_status
    ON daily_todos (persona_id, status, updated_at DESC);

CREATE TABLE IF NOT EXISTS daily_self_wakeups (
    id                      TEXT PRIMARY KEY,
    persona_id              TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE CASCADE,
    conversation_id         TEXT REFERENCES daily_conversations (id) ON DELETE SET NULL,
    source_turn_id          TEXT REFERENCES daily_turns (id) ON DELETE SET NULL,
    todo_id                 TEXT REFERENCES daily_todos (id) ON DELETE SET NULL,
    repeat_kind             TEXT NOT NULL DEFAULT 'once' CHECK (repeat_kind IN ('once', 'daily', 'weekly')),
    reason                  TEXT NOT NULL,
    timezone                TEXT NOT NULL,
    local_time              TEXT,
    weekday                 INTEGER CHECK (weekday IS NULL OR (weekday >= 0 AND weekday <= 6)),
    next_wake_at            TEXT NOT NULL,
    status                  TEXT NOT NULL DEFAULT 'scheduled' CHECK (status IN ('scheduled', 'triggered', 'cancelled')),
    idempotency_key         TEXT NOT NULL,
    trigger_count           INTEGER NOT NULL DEFAULT 0,
    last_triggered_at       TEXT,
    last_triggered_turn_id  TEXT,
    cancelled_at            TEXT,
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_daily_self_wakeups_persona_key
    ON daily_self_wakeups (persona_id, idempotency_key);
CREATE INDEX IF NOT EXISTS idx_daily_self_wakeups_due
    ON daily_self_wakeups (status, next_wake_at);
CREATE INDEX IF NOT EXISTS idx_daily_self_wakeups_persona_kind
    ON daily_self_wakeups (persona_id, repeat_kind, status);

CREATE TABLE IF NOT EXISTS daily_autonomous_state (
    persona_id              TEXT PRIMARY KEY REFERENCES daily_personas (id) ON DELETE CASCADE,
    last_wake_at            TEXT,
    cooldown_until          TEXT,
    daily_wake_date         TEXT,
    daily_scheduled_count   INTEGER NOT NULL DEFAULT 0,
    daily_natural_count     INTEGER NOT NULL DEFAULT 0,
    last_wake_source        TEXT,
    last_wake_reason        TEXT,
    last_wake_turn_id       TEXT,
    last_natural_check_at   TEXT,
    updated_at              TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS daily_autonomous_wake_claims (
    conversation_id TEXT NOT NULL REFERENCES daily_conversations (id) ON DELETE CASCADE,
    idempotency_key TEXT NOT NULL,
    persona_id      TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE CASCADE,
    source          TEXT NOT NULL CHECK (source IN ('natural', 'scheduled')),
    reason          TEXT NOT NULL DEFAULT '',
    wakeup_id       TEXT REFERENCES daily_self_wakeups (id) ON DELETE SET NULL,
    expected_wake_at TEXT,
    status          TEXT NOT NULL DEFAULT 'claimed' CHECK (status IN ('claimed', 'completed', 'failed')),
    turn_id         TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    PRIMARY KEY (conversation_id, idempotency_key)
);

-- v137: external memory import provenance.
CREATE TABLE IF NOT EXISTS daily_imported_topic_receipts (
    persona_id TEXT NOT NULL REFERENCES daily_personas(id) ON DELETE RESTRICT,
    idempotency_key TEXT NOT NULL,
    request_digest TEXT NOT NULL CHECK(length(request_digest)=64),
    topic_id TEXT NOT NULL UNIQUE REFERENCES daily_topics(id) ON DELETE RESTRICT,
    revision_id TEXT NOT NULL REFERENCES daily_topic_digest_revisions(id) ON DELETE RESTRICT,
    imported_at TEXT NOT NULL,
    PRIMARY KEY(persona_id,idempotency_key)
);
CREATE TABLE IF NOT EXISTS daily_topic_digest_file_sources (
    id TEXT PRIMARY KEY,
    digest_revision_id TEXT NOT NULL REFERENCES daily_topic_digest_revisions(id) ON DELETE RESTRICT,
    persona_id TEXT NOT NULL REFERENCES daily_personas(id) ON DELETE RESTRICT,
    file_path TEXT NOT NULL,
    sha256 TEXT NOT NULL CHECK(length(sha256)=64),
    snapshot_path TEXT NOT NULL,
    offset_chars INTEGER NOT NULL CHECK(offset_chars>=0),
    excerpt TEXT NOT NULL CHECK(length(excerpt) BETWEEN 1 AND 2000),
    source_time TEXT NOT NULL CHECK(length(source_time) BETWEEN 1 AND 80),
    source_label TEXT NOT NULL CHECK(length(source_label) BETWEEN 1 AND 100),
    carried_from_revision_id TEXT REFERENCES daily_topic_digest_revisions(id) ON DELETE RESTRICT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_daily_digest_file_sources_revision
    ON daily_topic_digest_file_sources(persona_id,digest_revision_id,id);
CREATE TRIGGER IF NOT EXISTS daily_imported_topic_keep_lock
BEFORE UPDATE OF nightly_locked ON daily_topics
WHEN OLD.nightly_locked=1 AND NEW.nightly_locked<>1
BEGIN
    SELECT RAISE(ABORT,'imported topic nightly lock is permanent');
END;

-- Global recent user facts, separate from persona worldbooks and memory.
CREATE TABLE IF NOT EXISTS daily_user_profile_document (
    id INTEGER PRIMARY KEY CHECK(id=1),
    payload TEXT NOT NULL DEFAULT '{"entries":{},"current_state":null}',
    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>0),
    epoch INTEGER NOT NULL DEFAULT 1 CHECK(epoch>0),
    enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0,1)),
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS daily_user_profile_jobs (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    job_key TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL CHECK(kind IN ('message','digest','initialize')),
    source_id TEXT,
    batch_id TEXT REFERENCES daily_distillations(id) ON DELETE RESTRICT,
    initialization_id TEXT,
    epoch INTEGER NOT NULL CHECK(epoch>0),
    payload TEXT NOT NULL,
    result_json TEXT,
    status TEXT NOT NULL DEFAULT 'queued' CHECK(status IN ('queued','running','waiting','done','failed','skipped')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts>=0),
    lease_token TEXT,
    lease_until TEXT,
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_user_profile_jobs_queue ON daily_user_profile_jobs(status,seq);
CREATE INDEX IF NOT EXISTS idx_user_profile_jobs_batch ON daily_user_profile_jobs(batch_id);
CREATE INDEX IF NOT EXISTS idx_user_profile_jobs_initialization ON daily_user_profile_jobs(initialization_id,seq);

-- v141 Weekly topic review receipts. No memory text.
CREATE TABLE IF NOT EXISTS daily_topic_reviews (
    id TEXT PRIMARY KEY,
    persona_id TEXT NOT NULL REFERENCES daily_personas(id) ON DELETE RESTRICT,
    review_date TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('running','completed','partial','failed')),
    results_json TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(results_json)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(persona_id, review_date)
);

-- v142 日常消息操作
CREATE TABLE IF NOT EXISTS daily_hidden_messages (
    message_id TEXT PRIMARY KEY,
    turn_id TEXT NOT NULL REFERENCES daily_turns(id),
    role TEXT NOT NULL CHECK(role IN ('user','assistant')),
    fingerprint TEXT NOT NULL,
    deleted_at TEXT NOT NULL
);
CREATE VIEW IF NOT EXISTS daily_visible_inputs AS
    SELECT s.* FROM daily_source_messages s WHERE NOT EXISTS
    (SELECT 1 FROM daily_hidden_messages h WHERE h.message_id=s.id);
CREATE VIEW IF NOT EXISTS daily_visible_replies AS
    SELECT m.* FROM daily_messages m WHERE NOT EXISTS
    (SELECT 1 FROM daily_hidden_messages h WHERE h.message_id=m.id);
CREATE VIEW IF NOT EXISTS daily_visible_assets AS
    SELECT m.* FROM daily_message_assets m WHERE NOT EXISTS
    (SELECT 1 FROM daily_hidden_messages h WHERE h.message_id=COALESCE(m.source_message_id,m.assistant_message_id));
CREATE TABLE IF NOT EXISTS daily_message_quotes (
    turn_id TEXT PRIMARY KEY REFERENCES daily_turns(id),
    target_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('user','assistant')),
    fingerprint TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS daily_message_actions (
    conversation_id TEXT NOT NULL REFERENCES daily_conversations(id),
    request_id TEXT NOT NULL,
    digest TEXT NOT NULL,
    action TEXT NOT NULL CHECK(action IN ('edit_resend','retry','regenerate')),
    attempt_id TEXT NOT NULL UNIQUE REFERENCES daily_turn_attempts(id),
    PRIMARY KEY(conversation_id,request_id)
);

CREATE TABLE IF NOT EXISTS daily_cognition_introspect_runs (
    id                   TEXT PRIMARY KEY,
    persona_id           TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    run_date             TEXT NOT NULL,
    trigger_source       TEXT NOT NULL CHECK (trigger_source IN ('nightly', 'manual')),
    status               TEXT NOT NULL DEFAULT 'screening'
                         CHECK (status IN ('screening', 'deferred', 'waking', 'completed', 'skipped', 'failed')),
    candidate_atom_count INTEGER NOT NULL DEFAULT 0 CHECK (candidate_atom_count >= 0),
    selected_quotes_json TEXT NOT NULL DEFAULT '[]'
                         CHECK (json_valid(selected_quotes_json) AND json_type(selected_quotes_json) = 'array'),
    conversation_id      TEXT REFERENCES daily_conversations (id) ON DELETE RESTRICT,
    turn_id              TEXT REFERENCES daily_turns (id) ON DELETE RESTRICT,
    created_t3_ids_json  TEXT NOT NULL DEFAULT '[]'
                         CHECK (json_valid(created_t3_ids_json) AND json_type(created_t3_ids_json) = 'array'),
    revised_t3_ids_json  TEXT NOT NULL DEFAULT '[]'
                         CHECK (json_valid(revised_t3_ids_json) AND json_type(revised_t3_ids_json) = 'array'),
    reason               TEXT NOT NULL DEFAULT '',
    error                TEXT NOT NULL DEFAULT '',
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_daily_cognition_introspect_runs_persona
    ON daily_cognition_introspect_runs (persona_id, created_at DESC);

CREATE TABLE IF NOT EXISTS daily_cognition_screened_atoms (
    persona_id       TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    atomic_memory_id TEXT NOT NULL,
    revision_id      TEXT NOT NULL,
    run_id           TEXT NOT NULL REFERENCES daily_cognition_introspect_runs (id) ON DELETE RESTRICT,
    outcome          TEXT NOT NULL CHECK (outcome IN ('selected', 'skipped')),
    screened_at      TEXT NOT NULL,
    PRIMARY KEY (persona_id, atomic_memory_id, revision_id)
);

CREATE TABLE IF NOT EXISTS daily_self_awareness_atomic_sources (
    revision_id       TEXT NOT NULL,
    self_awareness_id TEXT NOT NULL,
    persona_id        TEXT NOT NULL,
    atomic_memory_id  TEXT NOT NULL,
    created_at        TEXT NOT NULL,
    PRIMARY KEY (revision_id, atomic_memory_id),
    FOREIGN KEY (self_awareness_id, revision_id)
        REFERENCES daily_self_awareness_revisions (self_awareness_id, id) ON DELETE RESTRICT,
    FOREIGN KEY (atomic_memory_id, persona_id)
        REFERENCES daily_atomic_memories (id, persona_id) ON DELETE RESTRICT
);

-- ── 人格创作工作室与作品馆（v144） ──────────────────────────

CREATE TABLE IF NOT EXISTS studio_creations (
    id                    TEXT PRIMARY KEY,
    persona_id            TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    title                 TEXT NOT NULL,
    summary               TEXT NOT NULL DEFAULT '',
    kind                  TEXT NOT NULL DEFAULT 'web'
                          CHECK (kind IN ('web', 'interactive', 'animation', 'game', 'tool', 'ebook', 'visualization', 'other')),
    lifecycle_status      TEXT NOT NULL DEFAULT 'active'
                          CHECK (lifecycle_status IN ('active', 'paused', 'archived')),
    delegation_status     TEXT NOT NULL DEFAULT 'idle'
                          CHECK (delegation_status IN ('idle', 'running', 'needs_verification', 'failed', 'conflict')),
    entry_path            TEXT NOT NULL DEFAULT 'index.html',
    cover_path            TEXT NOT NULL DEFAULT '',
    latest_version_id     TEXT,
    published_version_id  TEXT,
    published_at          TEXT,
    write_lock_owner      TEXT,
    write_lock_expires_at TEXT,
    created_at            TEXT NOT NULL,
    updated_at            TEXT NOT NULL,
    archived_at           TEXT
);

CREATE INDEX IF NOT EXISTS idx_studio_creations_persona
    ON studio_creations (persona_id, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_studio_creations_published
    ON studio_creations (published_version_id, updated_at DESC)
    WHERE published_version_id IS NOT NULL AND lifecycle_status = 'active';

CREATE TABLE IF NOT EXISTS studio_versions (
    id                TEXT PRIMARY KEY,
    creation_id       TEXT NOT NULL REFERENCES studio_creations (id) ON DELETE RESTRICT,
    persona_id        TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    version_no        INTEGER NOT NULL CHECK (version_no >= 1),
    source_kind       TEXT NOT NULL DEFAULT 'self'
                      CHECK (source_kind IN ('self', 'codex', 'rollback')),
    snapshot_rel_path TEXT NOT NULL,
    entry_path        TEXT NOT NULL DEFAULT 'index.html',
    content_sha256    TEXT NOT NULL,
    file_count        INTEGER NOT NULL DEFAULT 0 CHECK (file_count >= 0),
    total_bytes       INTEGER NOT NULL DEFAULT 0 CHECK (total_bytes >= 0),
    check_status      TEXT NOT NULL DEFAULT 'pending'
                      CHECK (check_status IN ('pending', 'passed', 'failed')),
    check_report_json TEXT NOT NULL DEFAULT '{}'
                      CHECK (json_valid(check_report_json) AND json_type(check_report_json) = 'object'),
    review_status     TEXT NOT NULL DEFAULT 'unreviewed'
                      CHECK (review_status IN ('unreviewed', 'accepted', 'rework', 'deferred')),
    review_note       TEXT NOT NULL DEFAULT '',
    reviewed_at       TEXT,
    created_at        TEXT NOT NULL,
    UNIQUE (creation_id, version_no)
);

CREATE INDEX IF NOT EXISTS idx_studio_versions_creation
    ON studio_versions (creation_id, version_no DESC);

CREATE TABLE IF NOT EXISTS studio_sessions (
    id                TEXT PRIMARY KEY,
    creation_id       TEXT NOT NULL UNIQUE REFERENCES studio_creations (id) ON DELETE RESTRICT,
    persona_id        TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    active_thread_id  TEXT,
    thread_generation INTEGER NOT NULL DEFAULT 0 CHECK (thread_generation >= 0),
    status            TEXT NOT NULL DEFAULT 'ready'
                      CHECK (status IN ('ready', 'running', 'needs_verification', 'archived')),
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS studio_session_threads (
    id              TEXT PRIMARY KEY,
    session_id      TEXT NOT NULL REFERENCES studio_sessions (id) ON DELETE RESTRICT,
    creation_id     TEXT NOT NULL REFERENCES studio_creations (id) ON DELETE RESTRICT,
    generation      INTEGER NOT NULL CHECK (generation >= 1),
    codex_thread_id TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'active'
                    CHECK (status IN ('active', 'superseded', 'lost')),
    handoff_reason  TEXT NOT NULL DEFAULT '',
    handoff_summary TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL,
    closed_at       TEXT,
    UNIQUE (session_id, generation)
);

CREATE TABLE IF NOT EXISTS studio_turns (
    id                TEXT PRIMARY KEY,
    session_id        TEXT NOT NULL REFERENCES studio_sessions (id) ON DELETE RESTRICT,
    creation_id       TEXT NOT NULL REFERENCES studio_creations (id) ON DELETE RESTRICT,
    persona_id        TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    seq               INTEGER NOT NULL CHECK (seq >= 1),
    request_id        TEXT NOT NULL,
    actor             TEXT NOT NULL DEFAULT 'persona'
                      CHECK (actor IN ('persona', 'codex', 'observer', 'system')),
    mode              TEXT NOT NULL DEFAULT 'discuss'
                      CHECK (mode IN ('discuss', 'edit', 'system')),
    prompt_text       TEXT NOT NULL DEFAULT '',
    reply_text        TEXT NOT NULL DEFAULT '',
    status            TEXT NOT NULL DEFAULT 'queued'
                      CHECK (status IN ('queued', 'running', 'completed', 'interrupted', 'failed', 'needs_verification', 'conflict')),
    codex_thread_id   TEXT,
    base_sha256       TEXT,
    result_version_id TEXT,
    codex_model                  TEXT,
    codex_reasoning_effort       TEXT,
    actual_codex_model           TEXT,
    actual_codex_reasoning_effort TEXT,
    error_code        TEXT,
    error_message     TEXT NOT NULL DEFAULT '',
    events_json       TEXT NOT NULL DEFAULT '[]'
                      CHECK (json_valid(events_json) AND json_type(events_json) = 'array'),
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    finished_at       TEXT,
    UNIQUE (session_id, seq),
    UNIQUE (creation_id, request_id)
);

CREATE INDEX IF NOT EXISTS idx_studio_turns_session
    ON studio_turns (session_id, seq DESC);

CREATE TABLE IF NOT EXISTS studio_events (
    id           TEXT PRIMARY KEY,
    creation_id  TEXT NOT NULL REFERENCES studio_creations (id) ON DELETE RESTRICT,
    persona_id   TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    turn_id      TEXT REFERENCES studio_turns (id) ON DELETE RESTRICT,
    version_id   TEXT REFERENCES studio_versions (id) ON DELETE RESTRICT,
    event_type   TEXT NOT NULL,
    dedupe_key   TEXT NOT NULL UNIQUE,
    payload_json TEXT NOT NULL DEFAULT '{}'
                 CHECK (json_valid(payload_json) AND json_type(payload_json) = 'object'),
    consumed_at  TEXT,
    created_at   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_studio_events_persona_unconsumed
    ON studio_events (persona_id, created_at ASC)
    WHERE consumed_at IS NULL;

-- ── 人格自主创作控制与委托保护（v145） ──────────────────────

CREATE TABLE IF NOT EXISTS studio_persona_controls (
    persona_id             TEXT PRIMARY KEY REFERENCES daily_personas (id) ON DELETE CASCADE,
    enabled                INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    daily_delegation_limit INTEGER NOT NULL DEFAULT 3 CHECK (daily_delegation_limit >= 1 AND daily_delegation_limit <= 10),
    consecutive_failures   INTEGER NOT NULL DEFAULT 0 CHECK (consecutive_failures >= 0),
    failure_rounds_date    TEXT,
    failure_rounds_today   INTEGER NOT NULL DEFAULT 0 CHECK (failure_rounds_today >= 0),
    locked_until           TEXT,
    disabled_reason        TEXT CHECK (disabled_reason IS NULL OR disabled_reason IN ('user_paused', 'auto_failure_guard')),
    disabled_at            TEXT,
    disabled_detail        TEXT NOT NULL DEFAULT '',
    codex_model            TEXT,
    codex_reasoning_effort TEXT,
    updated_at             TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_studio_persona_controls_disabled
    ON studio_persona_controls (enabled, updated_at DESC);

-- ── 列车读书室（v149，一期：安静阅读） ────────────────────────

CREATE TABLE IF NOT EXISTS reading_books (
    id                  TEXT PRIMARY KEY,
    title               TEXT NOT NULL,
    author              TEXT NOT NULL DEFAULT '',
    format              TEXT NOT NULL CHECK (format IN ('epub', 'txt')),
    source_sha256       TEXT NOT NULL,
    source_filename     TEXT NOT NULL DEFAULT '',
    source_file_relpath TEXT,
    current_version_id  TEXT,
    cover_relpath       TEXT,
    cover_mime_type     TEXT,
    owner_status        TEXT NOT NULL DEFAULT 'want_to_read'
                        CHECK (owner_status IN ('want_to_read', 'reading', 'paused', 'finished')),
    category            TEXT NOT NULL DEFAULT '',
    tags_json           TEXT NOT NULL DEFAULT '[]'
                        CHECK (json_valid(tags_json) AND json_type(tags_json) = 'array'),
    description         TEXT NOT NULL DEFAULT '',
    import_status       TEXT NOT NULL DEFAULT 'ready'
                        CHECK (import_status IN ('pending', 'ready', 'failed')),
    import_error        TEXT NOT NULL DEFAULT '',
    txt_encoding        TEXT,
    txt_chapter_pattern TEXT,
    visibility          TEXT NOT NULL DEFAULT 'private'
                        CHECK (visibility IN ('private', 'shared')),
    deleted_at          TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reading_books_sha256
    ON reading_books (source_sha256)
    WHERE deleted_at IS NULL;

CREATE INDEX IF NOT EXISTS idx_reading_books_updated
    ON reading_books (deleted_at, updated_at DESC);

CREATE TABLE IF NOT EXISTS reading_book_versions (
    id                 TEXT PRIMARY KEY,
    book_id            TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    version_number     INTEGER NOT NULL CHECK (version_number >= 1),
    source_sha256      TEXT NOT NULL,
    parse_options_json TEXT NOT NULL DEFAULT '{}'
                       CHECK (json_valid(parse_options_json) AND json_type(parse_options_json) = 'object'),
    chapter_count      INTEGER NOT NULL DEFAULT 0 CHECK (chapter_count >= 0),
    paragraph_count    INTEGER NOT NULL DEFAULT 0 CHECK (paragraph_count >= 0),
    total_chars        INTEGER NOT NULL DEFAULT 0 CHECK (total_chars >= 0),
    toc_json           TEXT NOT NULL DEFAULT '[]'
                       CHECK (json_valid(toc_json) AND json_type(toc_json) = 'array'),
    created_at         TEXT NOT NULL,
    UNIQUE (book_id, version_number)
);

CREATE INDEX IF NOT EXISTS idx_reading_versions_book
    ON reading_book_versions (book_id, version_number DESC);

CREATE TABLE IF NOT EXISTS reading_chapters (
    id              TEXT PRIMARY KEY,
    version_id      TEXT NOT NULL REFERENCES reading_book_versions (id) ON DELETE CASCADE,
    book_id         TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    chapter_index   INTEGER NOT NULL CHECK (chapter_index >= 0),
    title           TEXT NOT NULL,
    href            TEXT NOT NULL DEFAULT '',
    paragraph_start INTEGER NOT NULL CHECK (paragraph_start >= 0),
    paragraph_count INTEGER NOT NULL CHECK (paragraph_count >= 0),
    char_count      INTEGER NOT NULL DEFAULT 0 CHECK (char_count >= 0),
    UNIQUE (version_id, chapter_index)
);

CREATE INDEX IF NOT EXISTS idx_reading_chapters_version
    ON reading_chapters (version_id, chapter_index ASC);

CREATE TABLE IF NOT EXISTS reading_paragraphs (
    id                 TEXT PRIMARY KEY,
    version_id         TEXT NOT NULL REFERENCES reading_book_versions (id) ON DELETE CASCADE,
    chapter_id         TEXT NOT NULL REFERENCES reading_chapters (id) ON DELETE CASCADE,
    book_id            TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    chapter_index      INTEGER NOT NULL CHECK (chapter_index >= 0),
    para_index         INTEGER NOT NULL CHECK (para_index >= 0),
    chapter_para_index INTEGER NOT NULL CHECK (chapter_para_index >= 0),
    block_type         TEXT NOT NULL DEFAULT 'p'
                       CHECK (block_type IN ('p', 'h1', 'h2', 'h3', 'blockquote', 'image', 'hr')),
    text               TEXT NOT NULL DEFAULT '',
    char_count         INTEGER NOT NULL DEFAULT 0 CHECK (char_count >= 0),
    resource_id        TEXT,
    image_alt          TEXT NOT NULL DEFAULT '',
    UNIQUE (version_id, para_index)
);

CREATE INDEX IF NOT EXISTS idx_reading_paragraphs_chapter
    ON reading_paragraphs (version_id, chapter_index ASC, chapter_para_index ASC);

CREATE INDEX IF NOT EXISTS idx_reading_paragraphs_book
    ON reading_paragraphs (book_id, version_id, para_index ASC);

CREATE TABLE IF NOT EXISTS reading_resources (
    id         TEXT PRIMARY KEY,
    book_id    TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    version_id TEXT NOT NULL REFERENCES reading_book_versions (id) ON DELETE CASCADE,
    orig_href  TEXT NOT NULL,
    mime_type  TEXT NOT NULL,
    rel_path   TEXT NOT NULL,
    byte_size  INTEGER NOT NULL CHECK (byte_size >= 0),
    sha256     TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reading_resources_version
    ON reading_resources (version_id, orig_href);

CREATE TABLE IF NOT EXISTS reading_spaces (
    id                       TEXT PRIMARY KEY,
    book_id                  TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    space_kind               TEXT NOT NULL CHECK (space_kind IN ('solo', 'coread', 'persona_own')),
    persona_id               TEXT REFERENCES daily_personas (id) ON DELETE CASCADE,
    status                   TEXT NOT NULL DEFAULT 'active'
                             CHECK (status IN ('active', 'revoked', 'archived')),
    reading_status           TEXT NOT NULL DEFAULT 'want_to_read'
                             CHECK (reading_status IN ('want_to_read', 'reading', 'paused', 'finished')),
    persona_access_allowed   INTEGER NOT NULL DEFAULT 0 CHECK (persona_access_allowed IN (0, 1)),
    boundary_mode            TEXT NOT NULL DEFAULT 'accompany'
                             CHECK (boundary_mode IN ('accompany', 'independent')),
    allow_ahead              INTEGER NOT NULL DEFAULT 0 CHECK (allow_ahead IN (0, 1)),
    persona_visible_in_shelf INTEGER NOT NULL DEFAULT 0 CHECK (persona_visible_in_shelf IN (0, 1)),
    current_round            INTEGER NOT NULL DEFAULT 1 CHECK (current_round >= 1),
    perm_version             INTEGER NOT NULL DEFAULT 1 CHECK (perm_version >= 1),
    auto_organize_enabled    INTEGER NOT NULL DEFAULT 0 CHECK (auto_organize_enabled IN (0, 1)),
    free_reading_enabled     INTEGER NOT NULL DEFAULT 0 CHECK (free_reading_enabled IN (0, 1)),
    allow_auto_note          INTEGER NOT NULL DEFAULT 1 CHECK (allow_auto_note IN (0, 1)),
    allow_auto_reply         INTEGER NOT NULL DEFAULT 1 CHECK (allow_auto_reply IN (0, 1)),
    persona_reading_state    TEXT NOT NULL DEFAULT 'active'
                             CHECK (persona_reading_state IN ('active', 'paused_by_persona', 'shelved_by_persona')),
    created_at               TEXT NOT NULL,
    updated_at               TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_reading_spaces_solo
    ON reading_spaces (book_id)
    WHERE space_kind = 'solo';

CREATE UNIQUE INDEX IF NOT EXISTS idx_reading_spaces_persona
    ON reading_spaces (book_id, persona_id)
    WHERE persona_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_reading_spaces_lookup
    ON reading_spaces (space_kind, persona_id, status, updated_at DESC);

CREATE TABLE IF NOT EXISTS reading_progress (
    id                     TEXT PRIMARY KEY,
    space_id               TEXT NOT NULL REFERENCES reading_spaces (id) ON DELETE CASCADE,
    book_id                TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    version_id             TEXT NOT NULL REFERENCES reading_book_versions (id) ON DELETE CASCADE,
    reader_kind            TEXT NOT NULL CHECK (reader_kind IN ('user', 'persona')),
    reader_id              TEXT NOT NULL,
    chapter_index          INTEGER NOT NULL DEFAULT 0 CHECK (chapter_index >= 0),
    para_index             INTEGER NOT NULL DEFAULT 0 CHECK (para_index >= 0),
    char_offset            INTEGER NOT NULL DEFAULT 0 CHECK (char_offset >= 0),
    quote_preview          TEXT NOT NULL DEFAULT '',
    prefix_context         TEXT NOT NULL DEFAULT '',
    suffix_context         TEXT NOT NULL DEFAULT '',
    anchor_status          TEXT NOT NULL DEFAULT 'exact'
                           CHECK (anchor_status IN ('exact', 'relocated', 'unmatched')),
    furthest_chapter_index INTEGER NOT NULL DEFAULT 0 CHECK (furthest_chapter_index >= 0),
    furthest_para_index    INTEGER NOT NULL DEFAULT 0 CHECK (furthest_para_index >= 0),
    furthest_char_offset   INTEGER NOT NULL DEFAULT 0 CHECK (furthest_char_offset >= 0),
    read_ranges_json       TEXT NOT NULL DEFAULT '[]'
                           CHECK (json_valid(read_ranges_json) AND json_type(read_ranges_json) = 'array'),
    progress_ratio         REAL NOT NULL DEFAULT 0.0 CHECK (progress_ratio >= 0.0 AND progress_ratio <= 1.0),
    revision               INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
    updated_at             TEXT NOT NULL,
    read_spans_json        TEXT NOT NULL DEFAULT '[]'
                           CHECK (json_valid(read_spans_json) AND json_type(read_spans_json) = 'array'),
    UNIQUE (space_id, reader_kind, reader_id)
);

CREATE INDEX IF NOT EXISTS idx_reading_progress_space
    ON reading_progress (space_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS reading_highlights (
    id                TEXT PRIMARY KEY,
    space_id          TEXT NOT NULL REFERENCES reading_spaces (id) ON DELETE CASCADE,
    book_id           TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    version_id        TEXT NOT NULL REFERENCES reading_book_versions (id) ON DELETE CASCADE,
    round_number      INTEGER NOT NULL DEFAULT 1 CHECK (round_number >= 1),
    author_kind       TEXT NOT NULL CHECK (author_kind IN ('user', 'persona')),
    author_id         TEXT NOT NULL,
    style             TEXT NOT NULL DEFAULT 'highlight'
                      CHECK (style IN ('highlight', 'underline', 'wavy')),
    color_key         TEXT NOT NULL DEFAULT 'brass',
    is_excerpt        INTEGER NOT NULL DEFAULT 0 CHECK (is_excerpt IN (0, 1)),
    visibility        TEXT NOT NULL DEFAULT 'space'
                      CHECK (visibility IN ('private', 'space')),
    chapter_index     INTEGER NOT NULL CHECK (chapter_index >= 0),
    start_para_index  INTEGER NOT NULL CHECK (start_para_index >= 0),
    start_char_offset INTEGER NOT NULL CHECK (start_char_offset >= 0),
    end_para_index    INTEGER NOT NULL CHECK (end_para_index >= 0),
    end_char_offset   INTEGER NOT NULL CHECK (end_char_offset >= 0),
    quote_text        TEXT NOT NULL,
    quote_sha256      TEXT NOT NULL,
    prefix_context    TEXT NOT NULL DEFAULT '',
    suffix_context    TEXT NOT NULL DEFAULT '',
    note_text         TEXT NOT NULL DEFAULT '',
    anchor_status     TEXT NOT NULL DEFAULT 'exact'
                      CHECK (anchor_status IN ('exact', 'relocated', 'unmatched')),
    idempotency_key   TEXT,
    deleted_at        TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_reading_highlights_idemp
    ON reading_highlights (space_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_reading_highlights_range
    ON reading_highlights (space_id, deleted_at, start_para_index, end_para_index);

CREATE INDEX IF NOT EXISTS idx_reading_highlights_excerpt
    ON reading_highlights (is_excerpt, deleted_at, created_at DESC);

CREATE TABLE IF NOT EXISTS reading_preferences (
    book_id                 TEXT PRIMARY KEY,
    theme_key               TEXT NOT NULL DEFAULT 'follow'
                            CHECK (theme_key IN ('follow', 'ember', 'parchment', 'moonlight', 'pine', 'deep_sea', 'ink_night')),
    layout_mode             TEXT NOT NULL DEFAULT 'scroll'
                            CHECK (layout_mode IN ('scroll', 'paged')),
    page_columns            INTEGER NOT NULL DEFAULT 1 CHECK (page_columns IN (1, 2)),
    font_family             TEXT NOT NULL DEFAULT 'serif',
    custom_font_id          TEXT,
    custom_font_name        TEXT NOT NULL DEFAULT '',
    font_size               INTEGER NOT NULL DEFAULT 18 CHECK (font_size >= 12 AND font_size <= 36),
    line_height             REAL NOT NULL DEFAULT 1.85 CHECK (line_height >= 1.2 AND line_height <= 3.0),
    paragraph_spacing       INTEGER NOT NULL DEFAULT 14 CHECK (paragraph_spacing >= 0 AND paragraph_spacing <= 48),
    page_margin             INTEGER NOT NULL DEFAULT 24 CHECK (page_margin >= 8 AND page_margin <= 96),
    brightness              REAL NOT NULL DEFAULT 1.0 CHECK (brightness >= 0.45 AND brightness <= 1.15),
    user_highlight_color    TEXT NOT NULL DEFAULT 'brass',
    persona_highlight_color TEXT NOT NULL DEFAULT 'sage',
    hide_annotations        INTEGER NOT NULL DEFAULT 0 CHECK (hide_annotations IN (0, 1)),
    hide_partner_position   INTEGER NOT NULL DEFAULT 0 CHECK (hide_partner_position IN (0, 1)),
    updated_at              TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reading_recommendations (
    id         TEXT PRIMARY KEY,
    book_id    TEXT REFERENCES reading_books (id) ON DELETE SET NULL,
    title      TEXT NOT NULL,
    author     TEXT NOT NULL DEFAULT '',
    reason     TEXT NOT NULL DEFAULT '',
    from_kind  TEXT NOT NULL CHECK (from_kind IN ('user', 'persona')),
    from_id    TEXT NOT NULL,
    to_kind    TEXT NOT NULL CHECK (to_kind IN ('user', 'persona')),
    to_id      TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'pending'
               CHECK (status IN ('pending', 'accepted', 'dismissed')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reading_recommendations_status
    ON reading_recommendations (status, created_at DESC);

CREATE TABLE IF NOT EXISTS reading_custom_fonts (
    id         TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    rel_path   TEXT NOT NULL,
    mime_type  TEXT NOT NULL,
    byte_size  INTEGER NOT NULL CHECK (byte_size > 0),
    created_at TEXT NOT NULL
);

-- ── 列车读书室（v150，二期：同页共读） ────────────────────────

CREATE TABLE IF NOT EXISTS reading_annotations (
    id                     TEXT PRIMARY KEY,
    highlight_id           TEXT NOT NULL REFERENCES reading_highlights (id) ON DELETE CASCADE,
    space_id               TEXT NOT NULL REFERENCES reading_spaces (id) ON DELETE CASCADE,
    book_id                TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    round_number           INTEGER NOT NULL DEFAULT 1 CHECK (round_number >= 1),
    parent_id              TEXT REFERENCES reading_annotations (id) ON DELETE CASCADE,
    author_kind            TEXT NOT NULL CHECK (author_kind IN ('user', 'persona')),
    author_id              TEXT NOT NULL,
    body                   TEXT NOT NULL,
    interaction_mode       TEXT NOT NULL DEFAULT 'note'
                           CHECK (interaction_mode IN ('note', 'leave_for_partner', 'ask_now', 'partner_reply')),
    visibility             TEXT NOT NULL DEFAULT 'space'
                           CHECK (visibility IN ('private', 'space')),
    reply_state            TEXT NOT NULL DEFAULT 'none'
                           CHECK (reply_state IN ('none', 'pending_partner', 'replied', 'seen')),
    pending_for_persona_id TEXT,
    idempotency_key        TEXT,
    deleted_at             TEXT,
    created_at             TEXT NOT NULL,
    updated_at             TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_reading_annotations_idemp
    ON reading_annotations (space_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_reading_annotations_thread
    ON reading_annotations (highlight_id, deleted_at, created_at ASC);

CREATE INDEX IF NOT EXISTS idx_reading_annotations_pending
    ON reading_annotations (pending_for_persona_id, reply_state, deleted_at);

CREATE TABLE IF NOT EXISTS reading_bookmarks (
    id                  TEXT PRIMARY KEY,
    space_id            TEXT NOT NULL REFERENCES reading_spaces (id) ON DELETE CASCADE,
    book_id             TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    version_id          TEXT NOT NULL REFERENCES reading_book_versions (id) ON DELETE CASCADE,
    round_number        INTEGER NOT NULL DEFAULT 1 CHECK (round_number >= 1),
    kind                TEXT NOT NULL DEFAULT 'wait' CHECK (kind IN ('wait', 'note')),
    proposer_kind       TEXT NOT NULL CHECK (proposer_kind IN ('user', 'persona')),
    proposer_id         TEXT NOT NULL,
    waiting_for_kind    TEXT NOT NULL DEFAULT 'persona'
                        CHECK (waiting_for_kind IN ('user', 'persona', 'both')),
    chapter_index       INTEGER NOT NULL CHECK (chapter_index >= 0),
    para_index          INTEGER NOT NULL CHECK (para_index >= 0),
    char_offset         INTEGER NOT NULL DEFAULT 0 CHECK (char_offset >= 0),
    quote_preview       TEXT NOT NULL DEFAULT '',
    message             TEXT NOT NULL DEFAULT '',
    status              TEXT NOT NULL DEFAULT 'active'
                        CHECK (status IN ('active', 'partner_arrived', 'both_arrived', 'released', 'cancelled')),
    arrived_notified_at TEXT,
    released_by_kind    TEXT,
    released_at         TEXT,
    idempotency_key     TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_reading_bookmarks_idemp
    ON reading_bookmarks (space_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_reading_bookmarks_active
    ON reading_bookmarks (space_id, kind, status, para_index ASC, char_offset ASC);

CREATE TABLE IF NOT EXISTS reading_door_locks (
    scope_key       TEXT PRIMARY KEY,
    is_locked       INTEGER NOT NULL DEFAULT 0 CHECK (is_locked IN (0, 1)),
    lock_kind       TEXT NOT NULL DEFAULT 'open'
                    CHECK (lock_kind IN ('open', 'manual', 'scheduled_pause')),
    reason          TEXT NOT NULL DEFAULT '',
    resume_at       TEXT,
    resume_timezone TEXT NOT NULL DEFAULT 'Asia/Shanghai',
    lock_version    INTEGER NOT NULL DEFAULT 1 CHECK (lock_version >= 1),
    updated_by      TEXT NOT NULL DEFAULT 'owner',
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reading_notifications (
    id                 TEXT PRIMARY KEY,
    space_id           TEXT NOT NULL REFERENCES reading_spaces (id) ON DELETE CASCADE,
    book_id            TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    persona_id         TEXT,
    thread_key         TEXT NOT NULL,
    kind               TEXT NOT NULL CHECK (kind IN ('reply', 'bookmark_arrived', 'note')),
    highlight_id       TEXT,
    bookmark_id        TEXT,
    event_count        INTEGER NOT NULL DEFAULT 1 CHECK (event_count >= 1),
    status             TEXT NOT NULL DEFAULT 'unread'
                       CHECK (status IN ('unread', 'seen', 'replied', 'dismissed')),
    preview_hidden     INTEGER NOT NULL DEFAULT 0 CHECK (preview_hidden IN (0, 1)),
    latest_actor_label TEXT NOT NULL DEFAULT '',
    latest_snippet     TEXT NOT NULL DEFAULT '',
    opened_at          TEXT,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    UNIQUE (space_id, thread_key)
);

CREATE INDEX IF NOT EXISTS idx_reading_notifications_status
    ON reading_notifications (status, updated_at DESC);

CREATE TABLE IF NOT EXISTS reading_chat_links (
    id              TEXT PRIMARY KEY,
    space_id        TEXT NOT NULL REFERENCES reading_spaces (id) ON DELETE CASCADE,
    book_id         TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    highlight_id    TEXT NOT NULL REFERENCES reading_highlights (id) ON DELETE CASCADE,
    persona_id      TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    message_id      TEXT NOT NULL,
    chapter_index   INTEGER NOT NULL CHECK (chapter_index >= 0),
    para_index      INTEGER NOT NULL CHECK (para_index >= 0),
    char_offset     INTEGER NOT NULL DEFAULT 0 CHECK (char_offset >= 0),
    quote_text      TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reading_chat_links_conv
    ON reading_chat_links (conversation_id, created_at DESC);

-- ================= 列车读书室 · 第三期 长篇续读（v151） =================

CREATE TABLE IF NOT EXISTS reading_rounds (
    id            TEXT PRIMARY KEY,
    space_id      TEXT NOT NULL REFERENCES reading_spaces (id) ON DELETE CASCADE,
    book_id       TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    version_id    TEXT NOT NULL REFERENCES reading_book_versions (id) ON DELETE CASCADE,
    round_number  INTEGER NOT NULL CHECK (round_number >= 1),
    status        TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'completed')),
    snapshot_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(snapshot_json)),
    started_at    TEXT NOT NULL,
    completed_at  TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    UNIQUE (space_id, round_number)
);

CREATE INDEX IF NOT EXISTS idx_reading_rounds_space
    ON reading_rounds (space_id, round_number DESC);

CREATE TABLE IF NOT EXISTS reading_chapter_summaries (
    id                 TEXT PRIMARY KEY,
    space_id           TEXT NOT NULL REFERENCES reading_spaces (id) ON DELETE CASCADE,
    book_id            TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    version_id         TEXT NOT NULL REFERENCES reading_book_versions (id) ON DELETE CASCADE,
    round_number       INTEGER NOT NULL DEFAULT 1 CHECK (round_number >= 1),
    chapter_index      INTEGER NOT NULL CHECK (chapter_index >= 0),
    chapter_title      TEXT NOT NULL DEFAULT '',
    covered_end_para   INTEGER NOT NULL DEFAULT 0 CHECK (covered_end_para >= 0),
    covered_end_char   INTEGER NOT NULL DEFAULT 0 CHECK (covered_end_char >= 0),
    summary_text       TEXT NOT NULL,
    key_points_json    TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(key_points_json)),
    sources_json       TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(sources_json)),
    model_role         TEXT NOT NULL DEFAULT 'reading_processing',
    model_name         TEXT NOT NULL DEFAULT '',
    is_manual_override INTEGER NOT NULL DEFAULT 0 CHECK (is_manual_override IN (0, 1)),
    is_stale           INTEGER NOT NULL DEFAULT 0 CHECK (is_stale IN (0, 1)),
    generated_at       TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    UNIQUE (space_id, version_id, round_number, chapter_index)
);

CREATE INDEX IF NOT EXISTS idx_reading_ch_sum_lookup
    ON reading_chapter_summaries (space_id, round_number, chapter_index ASC);

CREATE TABLE IF NOT EXISTS reading_stage_summaries (
    id                  TEXT PRIMARY KEY,
    space_id            TEXT NOT NULL REFERENCES reading_spaces (id) ON DELETE CASCADE,
    book_id             TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    version_id          TEXT NOT NULL REFERENCES reading_book_versions (id) ON DELETE CASCADE,
    round_number        INTEGER NOT NULL DEFAULT 1 CHECK (round_number >= 1),
    stage_start_chapter INTEGER NOT NULL CHECK (stage_start_chapter >= 0),
    stage_end_chapter   INTEGER NOT NULL CHECK (stage_end_chapter >= stage_start_chapter),
    covered_end_para    INTEGER NOT NULL DEFAULT 0 CHECK (covered_end_para >= 0),
    covered_end_char    INTEGER NOT NULL DEFAULT 0 CHECK (covered_end_char >= 0),
    summary_text        TEXT NOT NULL,
    sources_json        TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(sources_json)),
    model_role          TEXT NOT NULL DEFAULT 'reading_processing',
    model_name          TEXT NOT NULL DEFAULT '',
    is_manual_override  INTEGER NOT NULL DEFAULT 0 CHECK (is_manual_override IN (0, 1)),
    is_stale            INTEGER NOT NULL DEFAULT 0 CHECK (is_stale IN (0, 1)),
    generated_at        TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    UNIQUE (space_id, version_id, round_number, stage_start_chapter, stage_end_chapter)
);

CREATE INDEX IF NOT EXISTS idx_reading_stage_sum_lookup
    ON reading_stage_summaries (space_id, round_number, stage_start_chapter ASC);

CREATE TABLE IF NOT EXISTS reading_fact_versions (
    id                 TEXT PRIMARY KEY,
    space_id           TEXT NOT NULL REFERENCES reading_spaces (id) ON DELETE CASCADE,
    book_id            TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    version_id         TEXT NOT NULL REFERENCES reading_book_versions (id) ON DELETE CASCADE,
    round_number       INTEGER NOT NULL DEFAULT 1 CHECK (round_number >= 1),
    entity_kind        TEXT NOT NULL DEFAULT 'character'
                       CHECK (entity_kind IN ('character', 'event', 'setting', 'relationship', 'clue')),
    entity_name        TEXT NOT NULL,
    fact_key           TEXT NOT NULL,
    fact_value         TEXT NOT NULL,
    known_at_chapter   INTEGER NOT NULL CHECK (known_at_chapter >= 0),
    known_at_para      INTEGER NOT NULL CHECK (known_at_para >= 0),
    known_at_char      INTEGER NOT NULL DEFAULT 0 CHECK (known_at_char >= 0),
    fact_version       INTEGER NOT NULL DEFAULT 1 CHECK (fact_version >= 1),
    supersedes_id      TEXT REFERENCES reading_fact_versions (id) ON DELETE SET NULL,
    source_excerpt     TEXT NOT NULL DEFAULT '',
    source_summary_id  TEXT,
    is_manual_override INTEGER NOT NULL DEFAULT 0 CHECK (is_manual_override IN (0, 1)),
    deleted_at         TEXT,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reading_facts_entity
    ON reading_fact_versions (space_id, version_id, round_number, entity_name, fact_key, fact_version DESC);

CREATE INDEX IF NOT EXISTS idx_reading_facts_pos
    ON reading_fact_versions (space_id, known_at_chapter, known_at_para, known_at_char);

CREATE TABLE IF NOT EXISTS reading_annotation_digests (
    id                 TEXT PRIMARY KEY,
    space_id           TEXT NOT NULL REFERENCES reading_spaces (id) ON DELETE CASCADE,
    book_id            TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    version_id         TEXT NOT NULL REFERENCES reading_book_versions (id) ON DELETE CASCADE,
    round_number       INTEGER NOT NULL DEFAULT 1 CHECK (round_number >= 1),
    scope_kind         TEXT NOT NULL DEFAULT 'space' CHECK (scope_kind IN ('space', 'chapter')),
    chapter_index      INTEGER,
    covered_end_para   INTEGER NOT NULL DEFAULT 0 CHECK (covered_end_para >= 0),
    covered_end_char   INTEGER NOT NULL DEFAULT 0 CHECK (covered_end_char >= 0),
    digest_text        TEXT NOT NULL,
    open_threads_json  TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(open_threads_json)),
    sources_json       TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(sources_json)),
    model_role         TEXT NOT NULL DEFAULT 'reading_processing',
    model_name         TEXT NOT NULL DEFAULT '',
    is_manual_override INTEGER NOT NULL DEFAULT 0 CHECK (is_manual_override IN (0, 1)),
    is_stale           INTEGER NOT NULL DEFAULT 0 CHECK (is_stale IN (0, 1)),
    generated_at       TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_reading_ann_digest_unique
    ON reading_annotation_digests (space_id, version_id, round_number, scope_kind, COALESCE(chapter_index, -1));

CREATE TABLE IF NOT EXISTS reading_journals (
    id                   TEXT PRIMARY KEY,
    space_id             TEXT NOT NULL REFERENCES reading_spaces (id) ON DELETE CASCADE,
    book_id              TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    version_id           TEXT NOT NULL REFERENCES reading_book_versions (id) ON DELETE CASCADE,
    round_number         INTEGER NOT NULL DEFAULT 1 CHECK (round_number >= 1),
    author_kind          TEXT NOT NULL CHECK (author_kind IN ('user', 'persona')),
    author_id            TEXT NOT NULL,
    visibility           TEXT NOT NULL DEFAULT 'space' CHECK (visibility IN ('private', 'space')),
    title                TEXT NOT NULL DEFAULT '',
    body                 TEXT NOT NULL,
    anchor_chapter_index INTEGER,
    anchor_para_index    INTEGER,
    anchor_char_offset   INTEGER NOT NULL DEFAULT 0 CHECK (anchor_char_offset >= 0),
    covered_end_para     INTEGER,
    covered_end_char     INTEGER,
    sources_json         TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(sources_json)),
    model_role           TEXT NOT NULL DEFAULT '',
    model_name           TEXT NOT NULL DEFAULT '',
    is_generated         INTEGER NOT NULL DEFAULT 0 CHECK (is_generated IN (0, 1)),
    deleted_at           TEXT,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reading_journals_lookup
    ON reading_journals (space_id, round_number, author_kind, updated_at DESC);

CREATE TABLE IF NOT EXISTS reading_processing_records (
    id              TEXT PRIMARY KEY,
    space_id        TEXT NOT NULL REFERENCES reading_spaces (id) ON DELETE CASCADE,
    book_id         TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    version_id      TEXT NOT NULL REFERENCES reading_book_versions (id) ON DELETE CASCADE,
    round_number    INTEGER NOT NULL DEFAULT 1 CHECK (round_number >= 1),
    actor_kind      TEXT NOT NULL CHECK (actor_kind IN ('user', 'persona', 'system')),
    actor_id        TEXT NOT NULL,
    engagement_kind TEXT NOT NULL CHECK (engagement_kind IN ('organized', 'skimmed', 'deep_read', 'disclosure_ack')),
    target_kind     TEXT NOT NULL DEFAULT '',
    target_id       TEXT NOT NULL DEFAULT '',
    chapter_index   INTEGER,
    detail_json     TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(detail_json)),
    created_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reading_proc_records_lookup
    ON reading_processing_records (space_id, engagement_kind, created_at DESC);

-- ================= 列车读书室 · 第三期收尾（v152） =================

CREATE TABLE IF NOT EXISTS reading_organize_jobs (
    id             TEXT PRIMARY KEY,
    space_id       TEXT NOT NULL REFERENCES reading_spaces (id) ON DELETE CASCADE,
    book_id        TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    version_id     TEXT NOT NULL REFERENCES reading_book_versions (id) ON DELETE CASCADE,
    round_number   INTEGER NOT NULL DEFAULT 1 CHECK (round_number >= 1),
    chapter_index  INTEGER NOT NULL CHECK (chapter_index >= 0),
    status         TEXT NOT NULL DEFAULT 'queued'
                   CHECK (status IN ('queued', 'running', 'succeeded', 'failed', 'skipped_manual')),
    attempts       INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    last_error     TEXT NOT NULL DEFAULT '',
    summary_id     TEXT,
    claimed_by     TEXT NOT NULL DEFAULT '',
    claimed_at     TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    UNIQUE (space_id, version_id, round_number, chapter_index)
);

CREATE INDEX IF NOT EXISTS idx_reading_org_jobs_lookup
    ON reading_organize_jobs (space_id, round_number, status, chapter_index ASC);

-- ================= 列车读书室 · 第四期开篇按章开放（v153） =================

CREATE TABLE IF NOT EXISTS reading_opened_chapters (
    space_id        TEXT NOT NULL REFERENCES reading_spaces (id) ON DELETE CASCADE,
    book_id         TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    version_id      TEXT NOT NULL REFERENCES reading_book_versions (id) ON DELETE CASCADE,
    round_number    INTEGER NOT NULL DEFAULT 1 CHECK (round_number >= 1),
    chapter_index   INTEGER NOT NULL CHECK (chapter_index >= 0),
    opened_by_kind  TEXT NOT NULL DEFAULT 'user' CHECK (opened_by_kind IN ('user')),
    opened_by_id    TEXT NOT NULL DEFAULT 'owner',
    first_opened_at TEXT NOT NULL,
    last_opened_at  TEXT NOT NULL,
    PRIMARY KEY (space_id, version_id, round_number, chapter_index)
);

CREATE INDEX IF NOT EXISTS idx_reading_opened_chapters_lookup
    ON reading_opened_chapters (space_id, version_id, round_number, chapter_index ASC);

-- ================= 列车读书室 · 第四期 B 自主阅读与额度（v154） =================

CREATE TABLE IF NOT EXISTS reading_autonomy_policies (
    persona_id              TEXT PRIMARY KEY REFERENCES daily_personas (id) ON DELETE CASCADE,
    enabled                 INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
    allow_auto_note         INTEGER NOT NULL DEFAULT 1 CHECK (allow_auto_note IN (0, 1)),
    allow_auto_reply        INTEGER NOT NULL DEFAULT 1 CHECK (allow_auto_reply IN (0, 1)),
    allow_daily_mention     INTEGER NOT NULL DEFAULT 1 CHECK (allow_daily_mention IN (0, 1)),
    quiet_hours_respect     INTEGER NOT NULL DEFAULT 1 CHECK (quiet_hours_respect IN (0, 1)),
    allowed_window_enabled  INTEGER NOT NULL DEFAULT 0 CHECK (allowed_window_enabled IN (0, 1)),
    allowed_window_start    TEXT NOT NULL DEFAULT '08:00',
    allowed_window_end      TEXT NOT NULL DEFAULT '23:00',
    timezone                TEXT NOT NULL DEFAULT 'Asia/Shanghai',
    daily_session_limit     INTEGER NOT NULL DEFAULT 3 CHECK (daily_session_limit >= 0),
    daily_char_limit        INTEGER NOT NULL DEFAULT 30000 CHECK (daily_char_limit >= 0),
    per_session_char_limit  INTEGER NOT NULL DEFAULT 12000 CHECK (per_session_char_limit >= 0),
    daily_cost_limit_usd    REAL NOT NULL DEFAULT 0.50 CHECK (daily_cost_limit_usd >= 0),
    updated_at              TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reading_autonomy_usage (
    id                  TEXT PRIMARY KEY,
    persona_id          TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE CASCADE,
    local_date          TEXT NOT NULL,
    space_id            TEXT REFERENCES reading_spaces (id) ON DELETE SET NULL,
    wake_source         TEXT NOT NULL DEFAULT 'natural',
    action_kind         TEXT NOT NULL,
    chars_consumed      INTEGER NOT NULL DEFAULT 0 CHECK (chars_consumed >= 0),
    estimated_cost_usd  REAL NOT NULL DEFAULT 0.0 CHECK (estimated_cost_usd >= 0),
    session_key         TEXT NOT NULL DEFAULT '',
    detail_json         TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(detail_json)),
    created_at          TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reading_autonomy_usage_day
    ON reading_autonomy_usage (persona_id, local_date, created_at DESC);

-- ================= 列车读书室 · 第四期 C 双向共读邀请与邀请簿（v155） =================

CREATE TABLE IF NOT EXISTS reading_invitations (
    id                  TEXT PRIMARY KEY,
    book_id             TEXT REFERENCES reading_books (id) ON DELETE SET NULL,
    book_version_id     TEXT,
    persona_id          TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE CASCADE,
    sender_kind         TEXT NOT NULL CHECK (sender_kind IN ('user', 'persona')),
    sender_id           TEXT NOT NULL,
    recipient_kind      TEXT NOT NULL CHECK (recipient_kind IN ('user', 'persona')),
    recipient_id        TEXT NOT NULL,
    status              TEXT NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'later', 'accepted', 'declined')),
    invitation_text     TEXT NOT NULL,
    book_snapshot_json  TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(book_snapshot_json)),
    conversation_id     TEXT REFERENCES daily_conversations (id) ON DELETE SET NULL,
    chat_message_id     TEXT,
    chat_message_role   TEXT CHECK (chat_message_role IS NULL OR chat_message_role IN ('user', 'assistant')),
    space_id            TEXT REFERENCES reading_spaces (id) ON DELETE SET NULL,
    idempotency_key     TEXT,
    accepted_at         TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reading_invitations_persona_time
    ON reading_invitations (persona_id, created_at DESC, id DESC);

CREATE INDEX IF NOT EXISTS idx_reading_invitations_book_persona
    ON reading_invitations (persona_id, book_id, created_at ASC);

CREATE INDEX IF NOT EXISTS idx_reading_invitations_chat_msg
    ON reading_invitations (conversation_id, chat_message_id);

CREATE UNIQUE INDEX IF NOT EXISTS idx_reading_invitations_idem
    ON reading_invitations (sender_kind, persona_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL AND idempotency_key <> '';

CREATE TABLE IF NOT EXISTS reading_invitation_events (
    id              TEXT PRIMARY KEY,
    invitation_id   TEXT NOT NULL REFERENCES reading_invitations (id) ON DELETE CASCADE,
    actor_kind      TEXT NOT NULL CHECK (actor_kind IN ('user', 'persona')),
    actor_id        TEXT NOT NULL,
    action          TEXT NOT NULL CHECK (action IN ('sent', 'accepted', 'later', 'declined')),
    note            TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reading_inv_events_inv
    ON reading_invitation_events (invitation_id, created_at ASC, id ASC);

-- ================= 列车读书室 · 第四期 D 统计、纪念页与共同完成记录（v156） =================

CREATE TABLE IF NOT EXISTS reading_activity_sessions (
    id                   TEXT PRIMARY KEY,
    space_id             TEXT NOT NULL REFERENCES reading_spaces (id) ON DELETE CASCADE,
    book_id              TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    persona_id           TEXT REFERENCES daily_personas (id) ON DELETE CASCADE,
    actor_kind           TEXT NOT NULL CHECK (actor_kind IN ('user', 'persona')),
    actor_id             TEXT NOT NULL,
    local_date           TEXT NOT NULL,
    engagement_kind      TEXT NOT NULL CHECK (engagement_kind IN ('deep_read', 'skimmed')),
    active_seconds       INTEGER NOT NULL DEFAULT 0 CHECK (active_seconds >= 0),
    chars_processed      INTEGER NOT NULL DEFAULT 0 CHECK (chars_processed >= 0),
    paragraphs_processed INTEGER NOT NULL DEFAULT 0 CHECK (paragraphs_processed >= 0),
    latency_ms           INTEGER NOT NULL DEFAULT 0 CHECK (latency_ms >= 0),
    chapter_index        INTEGER,
    created_at           TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reading_activity_space_date
    ON reading_activity_sessions (space_id, local_date DESC);

CREATE INDEX IF NOT EXISTS idx_reading_activity_persona_date
    ON reading_activity_sessions (persona_id, local_date DESC);

CREATE TABLE IF NOT EXISTS reading_memorial_items (
    id                TEXT PRIMARY KEY,
    space_id          TEXT NOT NULL REFERENCES reading_spaces (id) ON DELETE CASCADE,
    book_id           TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    persona_id        TEXT REFERENCES daily_personas (id) ON DELETE CASCADE,
    kind              TEXT NOT NULL CHECK (kind IN ('favorite_quote', 'favorite_character', 'first_divergence', 'book_review', 'one_liner')),
    author_kind       TEXT NOT NULL CHECK (author_kind IN ('user', 'persona', 'both')),
    author_id         TEXT NOT NULL,
    title             TEXT NOT NULL DEFAULT '',
    body              TEXT NOT NULL,
    source_kind       TEXT NOT NULL DEFAULT '' CHECK (source_kind IN ('', 'highlight', 'annotation', 'journal', 'bookmark', 'invitation')),
    source_id         TEXT,
    anchor_para_index INTEGER,
    is_hidden         INTEGER NOT NULL DEFAULT 0 CHECK (is_hidden IN (0, 1)),
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reading_memorial_space
    ON reading_memorial_items (space_id, is_hidden, kind, created_at DESC);

CREATE TABLE IF NOT EXISTS reading_completion_records (
    id            TEXT PRIMARY KEY,
    space_id      TEXT NOT NULL REFERENCES reading_spaces (id) ON DELETE CASCADE,
    book_id       TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    version_id    TEXT NOT NULL REFERENCES reading_book_versions (id) ON DELETE CASCADE,
    round_number  INTEGER NOT NULL DEFAULT 1 CHECK (round_number >= 1),
    reader_kind   TEXT NOT NULL CHECK (reader_kind IN ('user', 'persona')),
    reader_id     TEXT NOT NULL,
    completed_at  TEXT NOT NULL,
    evidence_note TEXT NOT NULL DEFAULT '',
    UNIQUE (space_id, round_number, reader_kind, reader_id)
);

-- 沿途书店 · 一张书单可关联一次本地带回，来源只由服务端写入
CREATE TABLE IF NOT EXISTS reading_bookshop (
    id TEXT PRIMARY KEY,
    persona_id TEXT NOT NULL REFERENCES daily_personas(id) ON DELETE CASCADE,
    title TEXT NOT NULL DEFAULT '',
    author TEXT NOT NULL DEFAULT '',
    edition TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    url_hint TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '' CHECK (source = '' OR (length(source) <= 64 AND source NOT GLOB '*[^a-z0-9_-]*')),
    work_id TEXT NOT NULL DEFAULT '',
    book_id TEXT REFERENCES reading_books(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    received_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_reading_bookshop_persona ON reading_bookshop(persona_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_reading_bookshop_book ON reading_bookshop(book_id);
