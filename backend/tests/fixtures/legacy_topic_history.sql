-- Frozen synthetic topic history, captured from schema 132 at 227b2d5.
-- No runtime data or credentials. Tests reconstruct 106/107/108 with their frozen DDL.
-- Keep independent of live schema and retired production services.
-- Data is loaded before triggers; deferred FKs are verified on COMMIT.

PRAGMA foreign_keys=ON;
BEGIN;
PRAGMA defer_foreign_keys=ON;
CREATE TABLE meta (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE daily_personas (
    id             TEXT PRIMARY KEY,
    label          TEXT NOT NULL,
    ai_persona     TEXT NOT NULL DEFAULT '',
    user_persona   TEXT NOT NULL DEFAULT '',
    status         TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived')),
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    core_revision  INTEGER NOT NULL DEFAULT 1 CHECK (core_revision >= 1)
);

CREATE TABLE daily_conversations (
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

CREATE TABLE daily_turns (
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
    -- 随回合持久化，重试沿用并重新解析当前有效版本；不参加 T1 蒸馏。
    topic_ids           TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    UNIQUE (conversation_id, idempotency_key)
);

CREATE TABLE daily_source_messages (
    id              TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES daily_conversations (id) ON DELETE RESTRICT,
    turn_id         TEXT NOT NULL REFERENCES daily_turns (id) ON DELETE RESTRICT,
    content         TEXT NOT NULL,
    attachments     TEXT NOT NULL DEFAULT '[]',
    origin          TEXT NOT NULL DEFAULT 'chat_input',
    created_at      TEXT NOT NULL,
    UNIQUE (turn_id)
);

CREATE TABLE daily_messages (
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

CREATE TABLE daily_memories (
    id                  TEXT PRIMARY KEY,
    persona_id          TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    title               TEXT NOT NULL,
    -- event = 通用 T1；batch = 会话批次蒸馏产物（最新一份固定注入上下文）。
    memory_kind         TEXT NOT NULL DEFAULT 'event' CHECK (memory_kind IN ('event', 'batch')),
    status              TEXT NOT NULL DEFAULT 'writing'
                        CHECK (status IN ('writing', 'active', 'archived', 'delete_pending', 'deleted', 'inconsistent')),
    current_revision_id TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    delete_requested_at TEXT,
    deleted_at          TEXT,
    UNIQUE (id, persona_id),
    FOREIGN KEY (id, current_revision_id)
        REFERENCES daily_memory_revisions (memory_id, id)
        ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED
);

CREATE TABLE daily_memory_revisions (
    id              TEXT PRIMARY KEY,
    memory_id       TEXT NOT NULL,
    persona_id      TEXT NOT NULL,
    revision_no     INTEGER NOT NULL CHECK (revision_no > 0),
    title           TEXT NOT NULL,
    writer_role     TEXT NOT NULL DEFAULT 'memory_processing'
                    CHECK (writer_role = 'memory_processing'),
    relative_path   TEXT NOT NULL UNIQUE,
    sha256          TEXT NOT NULL CHECK (length(sha256) = 64),
    body_chars      INTEGER NOT NULL CHECK (body_chars >= 0),
    source_digest   TEXT NOT NULL,
    request_digest  TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    state           TEXT NOT NULL DEFAULT 'pending'
                    CHECK (state IN ('pending', 'current', 'superseded', 'inconsistent')),
    created_at      TEXT NOT NULL,
    UNIQUE (memory_id, revision_no),
    UNIQUE (memory_id, id),
    UNIQUE (persona_id, idempotency_key),
    FOREIGN KEY (memory_id, persona_id)
        REFERENCES daily_memories (id, persona_id) ON DELETE RESTRICT
);

CREATE TABLE daily_memory_sources (
    id                          INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id                   TEXT NOT NULL,
    revision_id                 TEXT NOT NULL,
    persona_id                  TEXT NOT NULL,
    ordinal                     INTEGER NOT NULL CHECK (ordinal >= 0),
    source_user_message_id      TEXT REFERENCES daily_source_messages (id) ON DELETE RESTRICT,
    source_assistant_message_id TEXT REFERENCES daily_messages (id) ON DELETE RESTRICT,
    created_at                  TEXT NOT NULL,
    CHECK ((source_user_message_id IS NOT NULL) + (source_assistant_message_id IS NOT NULL) = 1),
    UNIQUE (revision_id, ordinal),
    FOREIGN KEY (memory_id, revision_id)
        REFERENCES daily_memory_revisions (memory_id, id) ON DELETE RESTRICT,
    FOREIGN KEY (memory_id, persona_id)
        REFERENCES daily_memories (id, persona_id) ON DELETE RESTRICT
);

CREATE TABLE daily_domains (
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

CREATE TABLE daily_topics (
    id                  TEXT PRIMARY KEY,
    persona_id          TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    domain_id           TEXT REFERENCES daily_domains (id) ON DELETE RESTRICT,
    name                TEXT NOT NULL,
    -- 归一化名称（去空白、大小写折叠）。同名判定复用这一列，避免每份 T1
    -- 都新建一个同名候选。
    normalized_name     TEXT NOT NULL,
    status              TEXT NOT NULL DEFAULT 'candidate'
                        CHECK (status IN ('candidate', 'active', 'archived')),
    origin              TEXT NOT NULL DEFAULT 'model'
                        CHECK (origin IN ('model', 'human')),
    -- 候选轮次：到期归档后重新积累算新一轮，旧轮的时间与材料数写事件，不覆盖。
    current_round_no    INTEGER NOT NULL DEFAULT 1 CHECK (current_round_no >= 1),
    round_started_at    TEXT NOT NULL,
    round_expires_at    TEXT NOT NULL,
    -- 只有摘要创建成功才写；candidate → active 的唯一凭据。
    promoted_at         TEXT,
    decline_count       INTEGER NOT NULL DEFAULT 0 CHECK (decline_count >= 0),
    last_declined_at    TEXT,
    -- 综合受阻：模型/容量/存储故障导致"还没取得有效判断"。NULL = 正常。
    -- 到期扫描看到它就不按"材料不足"释放——失败不等于"不值得建主题"。
    synthesis_blocked_at     TEXT,
    synthesis_blocked_reason TEXT,
    -- 上次人工解除受阻的时刻：失败次数只统计这之后的调用，恢复不该被旧账卡死。
    synthesis_resumed_at     TEXT,
    merged_into         TEXT,
    rejected_at         TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    -- v127 新增：主题别名、范围描述（≤40 字）、主题向量（raw_cosine 统一尺度）。
    -- 顺序保持与 ALTER TABLE ADD COLUMN 追加顺序一致，便于迁移后与基线逐列核对。
    aliases_json        TEXT NOT NULL DEFAULT '[]'
                        CHECK (aliases_json IS NULL OR json_valid(aliases_json)),
    scope_desc          TEXT CHECK (scope_desc IS NULL OR length(scope_desc) <= 40),
    topic_embedding     TEXT,
    UNIQUE (persona_id, normalized_name)
);

CREATE TABLE daily_material_pool (
    id                      TEXT PRIMARY KEY,
    persona_id              TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    memory_id               TEXT NOT NULL,
    revision_id             TEXT NOT NULL,
    body_sha256             TEXT NOT NULL CHECK (length(body_sha256) = 64),
    paragraph_count         INTEGER NOT NULL DEFAULT 0 CHECK (paragraph_count >= 0),
    -- pending = 待判；judging = 已被某执行者领取；judged = 已判定；
    -- stalled = 漏判补投超限，停止自动调用等人工看。
    state                   TEXT NOT NULL DEFAULT 'pending'
                            CHECK (state IN ('pending', 'judging', 'judged', 'stalled')),
    judge_attempts          INTEGER NOT NULL DEFAULT 0 CHECK (judge_attempts >= 0),
    -- 连续失败次数（成功即清零）。与 attempts 分开：attempts 是"送出却没判到
    -- 几轮"，只统计**模型漏判**（容量/预算切出来的正常分批不算），决定还能补判
    -- 几轮；failures 只管"这次模型是不是一直不通"，两者混用会让一次网络抖动
    -- 吃掉一次补判额度。
    judge_failures          INTEGER NOT NULL DEFAULT 0 CHECK (judge_failures >= 0),
    -- 尚未判到的段落编号（JSON 数组）。判全了就是 []。
    unresolved_refs         TEXT NOT NULL DEFAULT '[]',
    -- 其中**单独送出也超单次上限**的那些段落。unresolved 同时装着"还没轮到"
    -- 和"永远送不进去"两种，前者会自己前进、后者不会；混在一起就是一笔说不清
    -- 的欠账，所以单独记一份，面板据此区分"等待分批"与"容量阻塞"。
    blocked_refs            TEXT NOT NULL DEFAULT '[]',
    last_error              TEXT,
    -- 领取身份：条件更新命中才算自己的活，防止两个执行者同时判同一份。
    judge_token             TEXT,
    judging_since           TEXT,
    superseded_by_revision_id TEXT,
    source_batch_id         TEXT,
    registered_at           TEXT NOT NULL,
    judged_at               TEXT,
    updated_at              TEXT NOT NULL,
    UNIQUE (persona_id, revision_id),
    CHECK (json_valid(unresolved_refs)),
    CHECK (json_valid(blocked_refs)),
    FOREIGN KEY (memory_id, persona_id)
        REFERENCES daily_memories (id, persona_id) ON DELETE RESTRICT,
    FOREIGN KEY (memory_id, revision_id)
        REFERENCES daily_memory_revisions (memory_id, id) ON DELETE RESTRICT
);

CREATE TABLE daily_material_judgements (
    id              TEXT PRIMARY KEY,
    persona_id      TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    material_id     TEXT NOT NULL REFERENCES daily_material_pool (id) ON DELETE RESTRICT,
    -- 可空：无目标结论（判不出归哪个主题 / 这些段落无需长期整理）不硬造主题。
    topic_id        TEXT REFERENCES daily_topics (id) ON DELETE RESTRICT,
    decision_no     INTEGER NOT NULL CHECK (decision_no >= 1),
    is_current      INTEGER NOT NULL DEFAULT 1 CHECK (is_current IN (0, 1)),
    judgement       TEXT NOT NULL
                    CHECK (judgement IN ('assign', 'propose', 'defer', 'no_need', 'reject')),
    -- 段落编号集合（JSON 数组）。同一目标的多段（可不连续）写在一条里，不拆行。
    paragraph_refs  TEXT NOT NULL,
    decided_by      TEXT NOT NULL DEFAULT 'model' CHECK (decided_by IN ('model', 'human')),
    reason          TEXT NOT NULL DEFAULT '',
    judge_run_id    TEXT,
    created_at      TEXT NOT NULL,
    last_checked_at TEXT NOT NULL,
    CHECK (json_valid(paragraph_refs)),
    -- assign/propose/reject 必须有目标；只有 defer 与 no_need 允许无目标。
    CHECK (judgement IN ('defer', 'no_need') OR topic_id IS NOT NULL)
);

CREATE TABLE daily_topic_digests (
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

CREATE TABLE daily_topic_digest_revisions (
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

CREATE TABLE daily_topic_digest_sources (
    id                   TEXT PRIMARY KEY,
    revision_id          TEXT NOT NULL
                         REFERENCES daily_topic_digest_revisions (id) ON DELETE RESTRICT,
    persona_id           TEXT NOT NULL,
    topic_id             TEXT NOT NULL,
    material_id          TEXT NOT NULL REFERENCES daily_material_pool (id) ON DELETE RESTRICT,
    -- T1 的 revision：→ daily_memory_sources → 源消息（T0）。
    -- 不经过 daily_distillations，人工创建/修订的 T1 也能追溯。
    material_revision_id TEXT NOT NULL,
    judgement_id         TEXT NOT NULL
                         REFERENCES daily_material_judgements (id) ON DELETE RESTRICT,
    disposition_id       TEXT,
    -- 本行是"本版直接引用"还是"沿革继承"：非空 = 从该版本继承下来的来源记录。
    -- 它只说明这份材料**历史上**为这个主题供过料，不是本版结论的直接证据；
    -- 读取与展示必须分开，合并就等于让"这版说了什么、凭哪些材料"变成推断。
    carried_from_revision_id TEXT
                         REFERENCES daily_topic_digest_revisions (id) ON DELETE RESTRICT,
    cited_paragraphs     TEXT NOT NULL,
    created_at           TEXT NOT NULL,
    UNIQUE (revision_id, material_id),
    CHECK (json_valid(cited_paragraphs))
);

CREATE TABLE daily_material_dispositions (
    id                   TEXT PRIMARY KEY,
    persona_id           TEXT NOT NULL,
    material_id          TEXT NOT NULL REFERENCES daily_material_pool (id) ON DELETE RESTRICT,
    topic_id             TEXT NOT NULL REFERENCES daily_topics (id) ON DELETE RESTRICT,
    topic_round_no       INTEGER NOT NULL CHECK (topic_round_no >= 1),
    judgement_id         TEXT NOT NULL
                         REFERENCES daily_material_judgements (id) ON DELETE RESTRICT,
    -- 本次依据的段落快照。补判扩展判定行之后，这一行仍然代表"当时处理了哪几段"。
    judgement_paragraphs TEXT NOT NULL,
    attempt_no           INTEGER NOT NULL DEFAULT 1 CHECK (attempt_no >= 1),
    is_current           INTEGER NOT NULL DEFAULT 1 CHECK (is_current IN (0, 1)),
    outcome              TEXT NOT NULL
                         CHECK (outcome IN ('absorbed', 'synthesized', 'considered',
                                            'no_change', 'released_expired', 'rejected')),
    digest_revision_id   TEXT
                         REFERENCES daily_topic_digest_revisions (id) ON DELETE RESTRICT,
    reason               TEXT NOT NULL DEFAULT '',
    closed_at            TEXT NOT NULL,
    UNIQUE (material_id, topic_id, topic_round_no, attempt_no),
    CHECK (json_valid(judgement_paragraphs))
);

CREATE TABLE daily_topic_synthesis_runs (
    id                   TEXT PRIMARY KEY,
    persona_id           TEXT NOT NULL,
    topic_id             TEXT NOT NULL REFERENCES daily_topics (id) ON DELETE RESTRICT,
    round_no             INTEGER NOT NULL CHECK (round_no >= 1),
    attempt_no           INTEGER NOT NULL CHECK (attempt_no >= 1),
    -- v107：这一趟是"从材料建第一份摘要"还是"给已有摘要做增量更新"。
    -- 两者共用一张表，因为冻结输入、产物、租约、发布闸门的结构完全一样，
    -- 差别只在决策取值与"基准版本"。
    kind                 TEXT NOT NULL DEFAULT 'create'
                         CHECK (kind IN ('create', 'update')),
    trigger              TEXT NOT NULL DEFAULT 'threshold'
                         CHECK (trigger IN ('threshold', 'retry', 'manual',
                                            'update_threshold', 'update_timeout')),
    -- 增量更新的基准版本：提交时要核 current_revision_id 仍是它。
    -- 建档（create）没有基准，为 NULL。软引用，不设 FK：版本行只增不删，
    -- 这里存的是"当时读的是哪一版"的事实，删版本本来就是不允许的。
    base_revision_id     TEXT,
    -- 输入指纹：材料 + 判定身份 + 段落集合 + 配置，一起算。
    input_digest         TEXT NOT NULL CHECK (length(input_digest) = 64),
    -- 冻结输入：本次实际送出的材料版本、判定身份、段落集合与配置快照。
    input_snapshot       TEXT NOT NULL,
    material_count       INTEGER NOT NULL DEFAULT 0 CHECK (material_count >= 0),
    input_chars          INTEGER NOT NULL DEFAULT 0 CHECK (input_chars >= 0),
    model_role           TEXT NOT NULL DEFAULT 'topic_digest',
    model_name           TEXT NOT NULL DEFAULT '',
    prompt_version       TEXT NOT NULL DEFAULT '',
    -- running→artifact_ready→published/declined；失败 failed、放弃 aborted、
    -- 到期后返回且拒绝发布 expired_pending、人工丢弃 discarded。
    -- v108：update 任务多一个停靠点 coverage_ready——覆盖检查跑完、证据在库、
    -- 冻结输入没变，等综合接手。它**不是**终止态：租约已释放、不算失败、
    -- 也不许发布（publish 只认 running / artifact_ready）。没有这个状态，
    -- 覆盖完的 update 任务只能停在 running，会被租约回收判成失败。
    -- v109：再加 synthesizing——覆盖证据核过了、正在调大模型。它与
    -- coverage_ready 必须分开：前者说明"有人正在花大模型的钱"，后者说明
    -- "活还在，等人接"。混成一个状态就分不清该重试还是该等。
    status               TEXT NOT NULL DEFAULT 'running'
                         CHECK (status IN ('running', 'artifact_ready', 'coverage_ready',
                                           'synthesizing', 'published', 'declined',
                                           'failed', 'aborted', 'expired_pending',
                                           'discarded')),
    -- 处理权：条件更新命中才算自己的活（与材料判定同一套语义）。
    token                TEXT NOT NULL,
    lease_until          TEXT NOT NULL,
    -- artifact_decision：建档是 CREATE / DECLINE；增量更新是 UPDATE / NO_CHANGE。
    -- 取值不同但落位相同——产物先落库再发布这件事两路完全一样。
    artifact_decision    TEXT
                         CHECK (artifact_decision IN ('CREATE', 'DECLINE',
                                                      'UPDATE', 'NO_CHANGE')),
    artifact_json        TEXT,
    artifact_body        TEXT,
    artifact_revision_id TEXT,
    artifact_path        TEXT,
    artifact_sha256      TEXT,
    artifact_chars       INTEGER,
    result_digest_revision_id TEXT,
    error                TEXT,
    reason               TEXT,
    -- v108：覆盖检查的自动尝试次数。只在 update 任务上用；建档任务恒为 0。
    -- 与 lease 分开记，是因为"接手同一份证据往下跑"不该每次新建一行 run，
    -- 而"同一份证据试了几次"必须有个地方数，否则会一 tick 试一次。
    coverage_attempts    INTEGER NOT NULL DEFAULT 0 CHECK (coverage_attempts >= 0),
    -- v109：综合的自动尝试次数。与 coverage_attempts 分开数：覆盖失败是"小模型
    -- 没问出结果"，综合失败是"大模型没写出可用正文"，两件事的额度不该互相消耗。
    -- 也是"不能靠反复新建任务无限重试"的闸门：同一份证据试到上限就停。
    synthesis_attempts   INTEGER NOT NULL DEFAULT 0 CHECK (synthesis_attempts >= 0),
    started_at           TEXT NOT NULL,
    finished_at          TEXT,
    UNIQUE (topic_id, round_no, attempt_no),
    CHECK (json_valid(input_snapshot)),
    CHECK (artifact_json IS NULL OR json_valid(artifact_json))
);

CREATE TABLE daily_topic_round_materials (
    id           TEXT PRIMARY KEY,
    persona_id   TEXT NOT NULL,
    topic_id     TEXT NOT NULL REFERENCES daily_topics (id) ON DELETE RESTRICT,
    round_no     INTEGER NOT NULL CHECK (round_no >= 1),
    material_id  TEXT NOT NULL REFERENCES daily_material_pool (id) ON DELETE RESTRICT,
    judgement_id TEXT NOT NULL
                 REFERENCES daily_material_judgements (id) ON DELETE RESTRICT,
    added_at     TEXT NOT NULL,
    UNIQUE (topic_id, round_no, material_id)
);

CREATE TABLE daily_topic_rounds (
    id            TEXT PRIMARY KEY,
    persona_id    TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    topic_id      TEXT NOT NULL REFERENCES daily_topics (id) ON DELETE RESTRICT,
    round_no      INTEGER NOT NULL CHECK (round_no >= 1),
    -- candidate：主题还是候选时攒材料的那一轮，14 天期限、到期即不能发布。
    -- update：主题已转正、给已有摘要攒增量材料的那一轮，168 小时只是**最长等待
    -- 触发线**，不是硬截止——等不到量也要看一次，等到了随时可以看。
    kind          TEXT NOT NULL DEFAULT 'candidate'
                  CHECK (kind IN ('candidate', 'update')),
    started_at    TEXT NOT NULL,
    -- candidate：本轮首次积累 + 14 天；update：本轮最早一份材料的**原归属时间**
    -- + 168 小时。两者含义不同，所以不能共用 daily_topics.round_expires_at。
    expires_at    TEXT NOT NULL,
    -- 关闭前为 NULL。close_reason 只描述"这一轮怎么结束的"，不改主题状态。
    closed_at     TEXT,
    close_reason  TEXT CHECK (close_reason IN ('published', 'released_expired',
                                              'declined', 'reopened_manually',
                                              'new_material_after_archive',
                                              'updated', 'no_change')),
    close_detail  TEXT NOT NULL DEFAULT '',
    member_count  INTEGER NOT NULL DEFAULT 0 CHECK (member_count >= 0),
    -- 谁开的 / 谁关的：软引用 daily_topic_manual_ops(id)，自动流程与脚本为 NULL。
    opened_op_id  TEXT,
    closed_op_id  TEXT,
    UNIQUE (topic_id, round_no)
);

CREATE TABLE daily_topic_manual_ops (
    id              TEXT PRIMARY KEY,
    persona_id      TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,
    topic_id        TEXT NOT NULL REFERENCES daily_topics (id) ON DELETE RESTRICT,
    kind            TEXT NOT NULL
                    CHECK (kind IN ('reopen_round', 'accept_expired_artifact')),
    -- 外部给的稳定串。同一个人工动作重复提交靠它认出，不靠"看起来像"。
    idempotency_key TEXT NOT NULL,
    -- claimed 只在"接受逾期产物"里出现：发布在另一笔事务里，认领要先落库；
    -- 重开轮次整笔一次提交，写进来就是 done。
    state           TEXT NOT NULL DEFAULT 'claimed'
                    CHECK (state IN ('claimed', 'done', 'failed')),
    request         TEXT NOT NULL,
    result          TEXT NOT NULL DEFAULT '',
    note            TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL,
    finished_at     TEXT,
    UNIQUE (topic_id, kind, idempotency_key)
);

CREATE TABLE daily_topic_coverage_checks (
    id               TEXT PRIMARY KEY,
    persona_id       TEXT NOT NULL,
    topic_id         TEXT NOT NULL REFERENCES daily_topics (id) ON DELETE RESTRICT,
    run_id           TEXT NOT NULL
                     REFERENCES daily_topic_synthesis_runs (id) ON DELETE RESTRICT,
    -- 这次判"覆盖"依据的是哪一版摘要：版本 + 正文哈希，两者缺一不可。
    base_revision_id TEXT NOT NULL
                     REFERENCES daily_topic_digest_revisions (id) ON DELETE RESTRICT,
    base_sha256      TEXT NOT NULL CHECK (length(base_sha256) = 64),
    model_role       TEXT NOT NULL DEFAULT 'material_judge',
    model_name       TEXT NOT NULL DEFAULT '',
    prompt_version   TEXT NOT NULL DEFAULT '',
    input_digest     TEXT NOT NULL CHECK (length(input_digest) = 64),
    item_count       INTEGER NOT NULL DEFAULT 0 CHECK (item_count >= 0),
    covered_count    INTEGER NOT NULL DEFAULT 0 CHECK (covered_count >= 0),
    created_at       TEXT NOT NULL,
    UNIQUE (run_id, input_digest)
);

CREATE TABLE daily_topic_coverage_items (
    id                 TEXT PRIMARY KEY,
    check_id           TEXT NOT NULL
                       REFERENCES daily_topic_coverage_checks (id) ON DELETE RESTRICT,
    material_id        TEXT NOT NULL
                       REFERENCES daily_material_pool (id) ON DELETE RESTRICT,
    -- 送检时那份 T1 的版本：换了版本，这条结论就不再成立。
    revision_id        TEXT NOT NULL,
    judgement_id       TEXT NOT NULL
                       REFERENCES daily_material_judgements (id) ON DELETE RESTRICT,
    -- covered：本次送检的全部主题相关信息都已在本版摘要里；
    -- new：明确有新增；unclear：部分覆盖、拿不准、自相矛盾，一律交大模型。
    verdict            TEXT NOT NULL CHECK (verdict IN ('covered', 'new', 'unclear')),
    -- covered 必须引一句摘要原文。程序只校验"这句确实在本版正文里"——
    -- 那是结构校验，不是语义证明。
    basis              TEXT NOT NULL DEFAULT '',
    cited_paragraphs   TEXT NOT NULL DEFAULT '[]',
    reason             TEXT NOT NULL DEFAULT '',
    created_at         TEXT NOT NULL,
    UNIQUE (check_id, material_id),
    CHECK (json_valid(cited_paragraphs))
);

INSERT INTO "daily_conversations" VALUES('conversation_180fa53c518740ca99b3d042','persona_03260f44f3414d7db1cbe517','',NULL,NULL,NULL,NULL,NULL,'retain',NULL,NULL,NULL,0,NULL,'2026-11-28T15:09:44Z','2026-11-28T15:09:44Z',NULL);

INSERT INTO "daily_domains" VALUES('dom_a6f1b9035fbf45f8bec219c9','persona_03260f44f3414d7db1cbe517','work','工作与项目','工作与项目','我自己的工作、学习、研究与个人事务，以及我陪 {{address}} 推进或参与协助的项目、任务与长期目标','[]','model','active',0,NULL,NULL,'2026-11-28T15:09:43Z','2026-11-28T15:09:43Z');

INSERT INTO "daily_domains" VALUES('dom_a7d3441642994017a87cfdd9','persona_03260f44f3414d7db1cbe517','life','生活与健康','生活与健康','我自己在日常中遇到的事、看到的见闻、生活状态与起居琐事，以及我记下的 {{address}} 的作息、饮食、身体/睡眠健康与日常点滴','[]','model','active',0,NULL,NULL,'2026-11-28T15:09:43Z','2026-11-28T15:09:43Z');

INSERT INTO "daily_domains" VALUES('dom_c7937683f20840c883f75b5f','persona_03260f44f3414d7db1cbe517','play','兴趣与玩乐','兴趣与玩乐','我自己在外面体验、关注或玩过的游戏、书影音、旅行与兴趣见闻，以及我和 {{address}} 一起聊过或玩过的休闲消遣','[]','model','active',0,NULL,NULL,'2026-11-28T15:09:43Z','2026-11-28T15:09:43Z');

INSERT INTO "daily_domains" VALUES('dom_e1a9fa1a31bf4b89b4c53311','persona_03260f44f3414d7db1cbe517','social','人际与社交','人际与社交','我自己在外面结识的朋友、打交道的人与外界社交经历，以及我所了解的 {{address}} 身边的家人、朋友、同事与人际变化','[]','model','active',0,NULL,NULL,'2026-11-28T15:09:43Z','2026-11-28T15:09:43Z');

INSERT INTO "daily_domains" VALUES('dom_607566a0124b40c0820d592b','persona_03260f44f3414d7db1cbe517','mood','心境与自我','心境与自我','去情绪测试通过项：我自己的内在感受、情绪波动、困惑与自我状态，以及我感知到的 {{address}} 的纯粹内在心境变化','[]','model','active',0,NULL,NULL,'2026-11-28T15:09:43Z','2026-11-28T15:09:43Z');

INSERT INTO "daily_domains" VALUES('dom_119bf8405c4643b78da71377','persona_03260f44f3414d7db1cbe517','bond','彼此关系','彼此关系','我和 {{address}} 之间的共同经历、专属约定、称呼/共同梗、相处边界、纪念日及明面上的亲密互动','[]','model','active',0,NULL,NULL,'2026-11-28T15:09:43Z','2026-11-28T15:09:43Z');

INSERT INTO "daily_domains" VALUES('dom_5f5b177438af4c04aab117d5','persona_03260f44f3414d7db1cbe517','private','私密','私密','我私下留给自己的信，或存放我不想直白说出口的内心想法、小秘密与私人独白','[]','model','active',0,NULL,NULL,'2026-11-28T15:09:43Z','2026-11-28T15:09:43Z');

INSERT INTO "daily_material_dispositions" VALUES('disposition_32e1654914f14dfa8e3ca504','persona_03260f44f3414d7db1cbe517','material_3bd253b94b3940119c54982d','topic_e23c9b14ba0c45268a96f8ad',1,'judgement_f901e4f89b9a4c8d97d1b694','[1, 2, 3, 4, 5]',1,1,'synthesized','digestrev_0f6bdb25b9f543ab943ab969','','2026-11-28T15:09:44Z');

INSERT INTO "daily_material_judgements" VALUES('judgement_f901e4f89b9a4c8d97d1b694','persona_03260f44f3414d7db1cbe517','material_3bd253b94b3940119c54982d','topic_e23c9b14ba0c45268a96f8ad',1,1,'propose','[1, 2, 3, 4, 5]','model','测试归属',NULL,'2026-11-28T15:09:44Z','2026-11-28T15:09:44Z');

INSERT INTO "daily_material_pool" VALUES('material_3bd253b94b3940119c54982d','persona_03260f44f3414d7db1cbe517','memory_8bbdc92bd5a9449abd591abf','memrev_286c8584af24453fb0bb7a01','a8355e960b06301beed8116eedc1720cb2b1341b3254003c487033eaeef5c6a1',5,'judged',0,0,'[]','[]',NULL,NULL,NULL,NULL,NULL,'2026-11-28T15:09:44Z','2026-11-28T15:09:44Z','2026-11-28T15:09:44Z');

INSERT INTO "daily_memories" VALUES('memory_8bbdc92bd5a9449abd591abf','persona_03260f44f3414d7db1cbe517','测试记忆','batch','active','memrev_286c8584af24453fb0bb7a01','2026-11-28T15:09:44Z','2026-11-28T15:09:44Z',NULL,NULL);

INSERT INTO "daily_memory_revisions" VALUES('memrev_286c8584af24453fb0bb7a01','memory_8bbdc92bd5a9449abd591abf','persona_03260f44f3414d7db1cbe517',1,'测试记忆','memory_processing','personas/persona_03260f44f3414d7db1cbe517/memories/memory_8bbdc92bd5a9449abd591abf/revisions/000001.md','a8355e960b06301beed8116eedc1720cb2b1341b3254003c487033eaeef5c6a1',96,'43831d9d25fbb7c1b9802c9bbf7b2c1d267ce42511a3252a29bfcfcd55268aac','e2b7389b3ff1f235eb25a17127edc7ab146086f791eb934d853cc81217f3da55','digest-mig','current','2026-11-28T15:09:44Z');

INSERT INTO "daily_memory_sources" VALUES(1,'memory_8bbdc92bd5a9449abd591abf','memrev_286c8584af24453fb0bb7a01','persona_03260f44f3414d7db1cbe517',0,'srcmsg_conversation_180fa53c518740ca99b3d042_1',NULL,'2026-11-28T15:09:44Z');

INSERT INTO "daily_memory_sources" VALUES(2,'memory_8bbdc92bd5a9449abd591abf','memrev_286c8584af24453fb0bb7a01','persona_03260f44f3414d7db1cbe517',1,NULL,'msg_conversation_180fa53c518740ca99b3d042_1','2026-11-28T15:09:44Z');

INSERT INTO "daily_messages" VALUES('msg_conversation_180fa53c518740ca99b3d042_1','conversation_180fa53c518740ca99b3d042','turn_conversation_180fa53c518740ca99b3d042_1','assistant','助手第 1 句。','model_output',NULL,NULL,'2026-11-01T00:00:00Z');

INSERT INTO "daily_personas" VALUES('persona_03260f44f3414d7db1cbe517','摘要测试人格','简洁','','active','2026-11-28T15:09:43Z','2026-11-28T15:09:43Z',1);

INSERT INTO "daily_source_messages" VALUES('srcmsg_conversation_180fa53c518740ca99b3d042_1','conversation_180fa53c518740ca99b3d042','turn_conversation_180fa53c518740ca99b3d042_1','用户第 1 句。','[]','chat_input','2026-11-01T00:00:00Z');

INSERT INTO "daily_topic_coverage_checks" VALUES('cov_mig','persona_03260f44f3414d7db1cbe517','topic_e23c9b14ba0c45268a96f8ad','digestrun_04cf8e69a5664c97ad79f9f0','digestrev_0f6bdb25b9f543ab943ab969','0000000000000000000000000000000000000000000000000000000000000000','material_judge','stub','topic-coverage-v1','1111111111111111111111111111111111111111111111111111111111111111',1,1,'2026-11-01T00:00:00Z');

INSERT INTO "daily_topic_digest_revisions" VALUES('digestrev_0f6bdb25b9f543ab943ab969','digest_4302a73a31e5405db9073e03','persona_03260f44f3414d7db1cbe517','topic_e23c9b14ba0c45268a96f8ad',1,'周末买菜','personas/persona_03260f44f3414d7db1cbe517/topic-digests/topic_e23c9b14ba0c45268a96f8ad/revisions/digestrev_0f6bdb25b9f543ab943ab969.md','16684ce0b46c72e0e61c13e7f7a5b1424fd84e859c11eba8cf9067867280542d',19,'current','topic_digest','topic-digest-v1','2026-11-28T15:09:44Z');

INSERT INTO "daily_topic_digest_sources" VALUES('digestsrc_9472a15812504a88bef9821d','digestrev_0f6bdb25b9f543ab943ab969','persona_03260f44f3414d7db1cbe517','topic_e23c9b14ba0c45268a96f8ad','material_3bd253b94b3940119c54982d','memrev_286c8584af24453fb0bb7a01','judgement_f901e4f89b9a4c8d97d1b694','disposition_32e1654914f14dfa8e3ca504',NULL,'[1, 2, 3]','2026-11-28T15:09:44Z');

INSERT INTO "daily_topic_digests" VALUES('digest_4302a73a31e5405db9073e03','persona_03260f44f3414d7db1cbe517','topic_e23c9b14ba0c45268a96f8ad','digestrev_0f6bdb25b9f543ab943ab969','ok','2026-11-28T15:09:44Z','2026-11-28T15:09:44Z');

INSERT INTO "daily_topic_manual_ops" VALUES('manualop_mig','persona_03260f44f3414d7db1cbe517','topic_e23c9b14ba0c45268a96f8ad','reopen_round','mig-key','done','{}','{"round_no":2}','迁移测试','2026-11-28T15:09:44Z','2026-11-28T15:09:44Z');

INSERT INTO "daily_topic_round_materials" VALUES('roundmat_9fb2da4434894854b01d0a37','persona_03260f44f3414d7db1cbe517','topic_e23c9b14ba0c45268a96f8ad',1,'material_3bd253b94b3940119c54982d','judgement_f901e4f89b9a4c8d97d1b694','2026-11-28T15:09:44Z');

INSERT INTO "daily_topic_rounds" VALUES('topicround_7c10751709f542fc93165ce1','persona_03260f44f3414d7db1cbe517','topic_e23c9b14ba0c45268a96f8ad',1,'candidate','2026-11-28T15:09:44Z','2026-12-12T15:09:44Z','2026-11-28T15:09:44Z','published','revision digestrev_0f6bdb25b9f543ab943ab969',1,NULL,NULL);

INSERT INTO "daily_topic_rounds" VALUES('topicround_mig2','persona_03260f44f3414d7db1cbe517','topic_e23c9b14ba0c45268a96f8ad',2,'candidate','2026-11-28T15:09:44Z','2026-12-12T15:09:44Z','2026-11-29T15:09:44Z','reopened_manually','人工重开',0,'manualop_mig',NULL);

INSERT INTO "daily_topic_synthesis_runs" VALUES('digestrun_04cf8e69a5664c97ad79f9f0','persona_03260f44f3414d7db1cbe517','topic_e23c9b14ba0c45268a96f8ad',1,1,'create','threshold',NULL,'af2215349345c4c64dcff82ae961f1b6aaf484eeec0e5337691b8c2a608e6e99','{"config": {"model_role": "topic_digest", "model_name": "topic_digest-test", "prompt_version": "topic-digest-v1", "body_limit": 8000}, "materials": [{"material_id": "material_3bd253b94b3940119c54982d", "memory_id": "memory_8bbdc92bd5a9449abd591abf", "revision_id": "memrev_286c8584af24453fb0bb7a01", "judgement_id": "judgement_f901e4f89b9a4c8d97d1b694", "judgement": "propose", "paragraphs": [1, 2, 3, 4, 5], "memory_title": "测试记忆"}]}',1,766,'topic_digest','topic_digest-test','topic-digest-v1','published','digesttoken_eb0135e1d8494f538609f98d','2026-11-28T15:14:44Z','CREATE','{"decision": "CREATE", "title": "周末买菜", "body": "第一版摘要正文：买菜、做饭、收拾厨房。", "reason": "材料足够", "cited": [{"material_id": "material_3bd253b94b3940119c54982d", "paragraphs": [1, 2, 3]}]}','第一版摘要正文：买菜、做饭、收拾厨房。','digestrev_0f6bdb25b9f543ab943ab969','personas/persona_03260f44f3414d7db1cbe517/topic-digests/topic_e23c9b14ba0c45268a96f8ad/revisions/digestrev_0f6bdb25b9f543ab943ab969.md','16684ce0b46c72e0e61c13e7f7a5b1424fd84e859c11eba8cf9067867280542d',19,'digestrev_0f6bdb25b9f543ab943ab969',NULL,NULL,0,0,'2026-11-28T15:09:44Z','2026-11-28T15:09:44Z');

INSERT INTO "daily_topics" VALUES('topic_e23c9b14ba0c45268a96f8ad','persona_03260f44f3414d7db1cbe517',NULL,'周末买菜','周末买菜','active','model',1,'2026-11-28T15:09:44Z','2026-12-12T15:09:44Z','2026-11-28T15:09:44Z',0,NULL,NULL,NULL,NULL,NULL,NULL,'2026-11-28T15:09:44Z','2026-11-28T15:09:44Z','[]',NULL,NULL);

INSERT INTO "daily_turns" VALUES('turn_conversation_180fa53c518740ca99b3d042_1','conversation_180fa53c518740ca99b3d042','seed-1','digest','completed',1,1,'srcmsg_conversation_180fa53c518740ca99b3d042_1','msg_conversation_180fa53c518740ca99b3d042_1',NULL,NULL,'2026-11-01T00:00:00Z','2026-11-01T00:00:00Z');

INSERT INTO "meta" VALUES('schema_version','132','2026-11-28 15:09:43');

CREATE INDEX idx_daily_conversations_persona
    ON daily_conversations (persona_id, archived_at, updated_at DESC);

CREATE INDEX idx_daily_turns_conversation
    ON daily_turns (conversation_id, created_at);

CREATE UNIQUE INDEX idx_daily_turns_one_pending
    ON daily_turns (conversation_id) WHERE status = 'pending';

CREATE UNIQUE INDEX idx_daily_turns_conversation_seq
    ON daily_turns (conversation_id, seq) WHERE seq IS NOT NULL;

CREATE INDEX idx_daily_source_messages_conversation
    ON daily_source_messages (conversation_id, created_at, id);

CREATE INDEX idx_daily_messages_conversation
    ON daily_messages (conversation_id, created_at, id);

CREATE UNIQUE INDEX idx_daily_memory_one_pending_revision
    ON daily_memory_revisions (memory_id) WHERE state = 'pending';

CREATE UNIQUE INDEX idx_daily_memory_one_current_revision
    ON daily_memory_revisions (memory_id) WHERE state = 'current';

CREATE TRIGGER trg_daily_memory_revision_metadata_immutable
BEFORE UPDATE OF id,memory_id,persona_id,revision_no,title,writer_role,relative_path,sha256,
                 body_chars,source_digest,request_digest,idempotency_key,created_at
ON daily_memory_revisions
BEGIN
    SELECT RAISE(ABORT, 'daily memory revision metadata is immutable');
END;

CREATE TRIGGER trg_daily_memory_revision_delete_guard
BEFORE DELETE ON daily_memory_revisions
BEGIN
    SELECT RAISE(ABORT, 'daily memory revisions cannot be deleted');
END;

CREATE INDEX idx_daily_memories_persona_status_updated
    ON daily_memories (persona_id, status, updated_at DESC, id);

CREATE INDEX idx_daily_conversations_idle_scan
    ON daily_conversations (distill_idle_anchor_at)
    WHERE distill_mode = 'idle' AND archived_at IS NULL;

CREATE UNIQUE INDEX idx_daily_memory_source_user_unique
    ON daily_memory_sources (revision_id, source_user_message_id)
    WHERE source_user_message_id IS NOT NULL;

CREATE UNIQUE INDEX idx_daily_memory_source_assistant_unique
    ON daily_memory_sources (revision_id, source_assistant_message_id)
    WHERE source_assistant_message_id IS NOT NULL;

CREATE INDEX idx_daily_memory_sources_user
    ON daily_memory_sources (source_user_message_id) WHERE source_user_message_id IS NOT NULL;

CREATE INDEX idx_daily_memory_sources_assistant
    ON daily_memory_sources (source_assistant_message_id) WHERE source_assistant_message_id IS NOT NULL;

CREATE TRIGGER trg_daily_memory_source_persona_insert
BEFORE INSERT ON daily_memory_sources
BEGIN
    SELECT CASE
        WHEN NEW.source_user_message_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM daily_source_messages s
            JOIN daily_conversations c ON c.id=s.conversation_id
            WHERE s.id=NEW.source_user_message_id AND c.persona_id=NEW.persona_id
        ) THEN RAISE(ABORT, 'daily memory source persona mismatch')
        WHEN NEW.source_assistant_message_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM daily_messages m
            JOIN daily_conversations c ON c.id=m.conversation_id
            WHERE m.id=NEW.source_assistant_message_id AND c.persona_id=NEW.persona_id
        ) THEN RAISE(ABORT, 'daily memory source persona mismatch')
    END;
END;

CREATE TRIGGER trg_daily_memory_source_immutable_update
BEFORE UPDATE ON daily_memory_sources
BEGIN
    SELECT RAISE(ABORT, 'daily memory source references are immutable');
END;

CREATE TRIGGER trg_daily_memory_source_immutable_delete
BEFORE DELETE ON daily_memory_sources
BEGIN
    SELECT RAISE(ABORT, 'daily memory source references are immutable');
END;

CREATE UNIQUE INDEX idx_daily_conversations_id_persona
    ON daily_conversations (id, persona_id);

CREATE INDEX idx_daily_domains_persona
    ON daily_domains (persona_id, status, last_used_at);

CREATE UNIQUE INDEX uq_daily_domains_system_key
    ON daily_domains (persona_id, system_key) WHERE system_key IS NOT NULL;

CREATE UNIQUE INDEX uq_daily_domains_fallback
    ON daily_domains (persona_id) WHERE is_fallback = 1;

CREATE INDEX idx_daily_topics_persona_status
    ON daily_topics (persona_id, status, updated_at DESC);

CREATE INDEX idx_daily_topics_persona_domain
    ON daily_topics (persona_id, domain_id, status);

CREATE INDEX idx_daily_material_pool_persona_state
    ON daily_material_pool (persona_id, state, registered_at);

CREATE UNIQUE INDEX uq_daily_material_judgement_decision
    ON daily_material_judgements (material_id, topic_id, decision_no)
    WHERE topic_id IS NOT NULL;

CREATE UNIQUE INDEX uq_daily_material_judgement_decision_notarget
    ON daily_material_judgements (material_id, judgement, decision_no)
    WHERE topic_id IS NULL;

CREATE UNIQUE INDEX uq_daily_material_judgement_current
    ON daily_material_judgements (material_id, topic_id)
    WHERE is_current = 1 AND topic_id IS NOT NULL;

CREATE UNIQUE INDEX uq_daily_material_judgement_current_notarget
    ON daily_material_judgements (material_id, judgement)
    WHERE is_current = 1 AND topic_id IS NULL;

CREATE INDEX idx_daily_material_judgements_topic
    ON daily_material_judgements (persona_id, topic_id, is_current);

CREATE INDEX idx_daily_topic_digest_revisions_topic
    ON daily_topic_digest_revisions (persona_id, topic_id, created_at DESC);

CREATE INDEX idx_daily_material_dispositions_topic
    ON daily_material_dispositions (persona_id, topic_id, topic_round_no, outcome);

CREATE UNIQUE INDEX uq_daily_topic_synthesis_active
    ON daily_topic_synthesis_runs (topic_id)
    WHERE status IN ('running', 'artifact_ready', 'coverage_ready', 'synthesizing');

CREATE INDEX idx_daily_topic_round_materials_round
    ON daily_topic_round_materials (topic_id, round_no, added_at);

CREATE INDEX idx_daily_topic_rounds_topic
    ON daily_topic_rounds (persona_id, topic_id, round_no DESC);

CREATE UNIQUE INDEX uq_daily_topic_rounds_open_update
    ON daily_topic_rounds (topic_id)
    WHERE kind = 'update' AND closed_at IS NULL;

CREATE INDEX idx_daily_topic_manual_ops_topic
    ON daily_topic_manual_ops (topic_id, created_at DESC);

CREATE INDEX idx_daily_topic_coverage_checks_topic
    ON daily_topic_coverage_checks (topic_id, created_at DESC);

CREATE INDEX idx_daily_topic_coverage_items_material
    ON daily_topic_coverage_items (material_id, created_at DESC);
COMMIT;
