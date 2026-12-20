/** Memory browser, atomic sources, topics, reviews, prompts and private letters. */
import { request } from "./client";

export interface UnattachedEmotionCardReminder {
  id: string;
  title: string;
  created_at: string;
  revision_id: string;
  revision_no: number;
  overdue: boolean;
}

export const listUnattachedEmotionCardReminders = (personaId: string) =>
  request<{ cards: UnattachedEmotionCardReminder[]; count: number; overdue_after_hours: number }>(
    `/daily/personas/${encodeURIComponent(personaId)}/emotion-cards/unattached?overdue_only=true&limit=50`,
  );

export interface TopicDigestActive {
  nightly_locked?: boolean;
  id: string;
  name: string;
  created_at: string;
  digest_id: string | null;
  current_revision_id: string | null;
  digest_title: string | null;
  digest_chars: number;
  digest_created_at: string | null;
}

/** worker 心跳结论。running=false 可能只是"没启动过"，不是错误。 */
export interface WorkerHeartbeatState {
  seen: boolean;
  running: boolean;
  at: string | null;
  pid: number | null;
  loops: Record<string, boolean>;
  age_seconds: number | null;
  stale_after_seconds: number;
  reason: string | null;
}

export interface TopicDigestsOverview {
  persona_id: string;
  active: TopicDigestActive[];
  nightly_enabled_setting: boolean;
  worker: WorkerHeartbeatState;
}

export interface TopicDigestSource {
  atomic_memory_id: string;
  atomic_revision_id: string;
  disposition: string;
  coverage_basis: string | null;
  content: string;
}

export interface TopicDigestDetail {
  topic: { id: string; name: string; status: string; created_at: string };
  digest: { id: string; current_revision_id: string | null } | null;
  revision: {
    id: string;
    revision_no: number;
    title: string;
    body_chars: number;
    created_at: string;
  } | null;
  body: string | null;
  sources: TopicDigestSource[];
  file_sources?: {id:string;file_path:string;sha256:string;excerpt:string;source_time:string;source_label:string}[];
}

export const getTopicDigests = (personaId: string) =>
  request<TopicDigestsOverview>(
    `/daily/personas/${encodeURIComponent(personaId)}/topics`,
  );

export const getTopicDigest = (personaId: string, topicId: string) =>
  request<TopicDigestDetail>(
    `/daily/personas/${encodeURIComponent(personaId)}/topics/${encodeURIComponent(topicId)}/digest`,
  );

/** 主题跨域连线：查看 / 创建 / 解绑。 */
export interface TopicLink {
  id: string;
  source_topic_id: string;
  target_topic_id: string;
  relation_note: string | null;
  created_by: string;
  created_at: string;
}

export const listTopicLinks = (personaId: string, signal: AbortSignal, topicId?: string) =>
  request<{ links: TopicLink[] }>(
    `${memoryPath(personaId)}/topic-links${topicId ? `?${new URLSearchParams({ topic_id: topicId })}` : ""}`,
    { signal },
  );

export const createTopicLink = (
  personaId: string,
  sourceTopicId: string,
  targetTopicId: string,
  relationNote: string,
  createdBy: "model" | "human" = "human",
) =>
  request<{ id: string; status: string }>(`${memoryPath(personaId)}/topic-links`, {
    method: "POST",
    body: JSON.stringify({
      source_topic_id: sourceTopicId,
      target_topic_id: targetTopicId,
      relation_note: relationNote,
      created_by: createdBy,
    }),
  });

export const removeTopicLink = (personaId: string, linkId: string) =>
  request<{ id: string; status: string }>(
    `${memoryPath(personaId)}/topic-links/${encodeURIComponent(linkId)}`,
    { method: "DELETE" },
  );

/**
 * 认知整理两类入口的 API 封装与类型。
 *
 * 用户整理（reflection）：选卡 → 一次模型调用，同步返回结论。
 * 月度整理（cognition-review）：worker 定期跑，界面只读。
 */

/** 心语卡在整理视图里的行（待整理与已整理共用一份形状）。 */
export interface ReflectionCard {
  id: string;
  title: string;
  created_at?: string;
  updated_at?: string;
  revision_id?: string;
  revision_no?: number;
  /** 已整理列表专有：结论与产物。 */
  action?: "new" | "merge" | "skip";
  reason?: string;
  target_t3_id?: string | null;
  produced_t3_id?: string | null;
  produced_t3_title?: string | null;
  reviewed_at?: string;
  review_id?: string;
}

export interface ReflectionReviewRecord {
  id: string;
  status: "running" | "done" | "aborted";
  card_count: number;
  model: string;
  prompt_version: string;
  error: string | null;
  started_at: string;
  finished_at: string | null;
  by_action: Record<string, number>;
}

export interface ReflectionReviewItem {
  review_id: string;
  card_id: string;
  card_revision_id: string;
  action: "new" | "merge" | "skip";
  target_t3_id: string | null;
  produced_t3_id: string | null;
  produced_t3_title: string | null;
  reason: string;
  created_at: string;
  card_title: string | null;
}

export interface ReflectionReviewResult extends ReflectionReviewRecord {
  items: ReflectionReviewItem[];
}

export interface ReflectionOverview {
  pending_count: number;
  remind_threshold: number;
  should_remind: boolean;
  max_batch_cards: number;
  reviews: ReflectionReviewRecord[];
}

export const getReflectionOverview = (personaId: string) =>
  request<ReflectionOverview>(
    `/daily/personas/${encodeURIComponent(personaId)}/reflection-overview`,
  );

export const getReflectionCards = (personaId: string, state: "pending" | "reviewed", limit = 50) =>
  request<{ state: string; cards: ReflectionCard[] }>(
    `/daily/personas/${encodeURIComponent(personaId)}` +
      `/reflection-cards?state=${state}&limit=${limit}`,
  );

/** 一次调用同步跑完；失败整轮作废，界面直接展示错误即可。 */
export const runReflectionReview = (personaId: string, cardIds: string[]) =>
  request<ReflectionReviewResult>(
    `/daily/personas/${encodeURIComponent(personaId)}/reflection-reviews`,
    { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ card_ids: cardIds }) },
  );

export const getReflectionReview = (reviewId: string) =>
  request<ReflectionReviewResult>(`/daily/reflection-reviews/${encodeURIComponent(reviewId)}`);

/** 月度整理（只读）：state 可能没有记录（从未整理过）。 */
export interface CognitionReviewRunItem {
  t3_id: string;
  title: string | null;
  action: "merge" | "link" | "promote" | "keep" | "sink";
  target_t3_id: string | null;
  result_id: string | null;
  reason: string;
  applied_at: string | null;
}

export interface CognitionReviewOverview {
  enabled: boolean;
  batch_chars: number;
  state: { persona_id: string; last_month: string; next_due_at: string; updated_at: string } | null;
  latest: {
    run: {
      id: string;
      month: string;
      batch_no: number;
      status: "running" | "planned" | "applied" | "done" | "aborted";
      summary: string;
      started_at: string;
      finished_at: string | null;
    } | null;
    items: CognitionReviewRunItem[];
  };
}

export const getCognitionReview = (personaId: string) =>
  request<CognitionReviewOverview>(
    `/daily/personas/${encodeURIComponent(personaId)}/cognition-review`,
  );

// Memory browser uses the same authenticated client as the existing panels.
export type MemoryKind = "batch" | "atomic" | "card" | "topic" | "cognition" | "core" | "letters" | "user" | "assistant" | "import_source";

export interface MemoryLink { kind: MemoryKind; id: string; title: string; relation?: string; revision_id?: string | null; expected_sha256?: string }

export interface MemoryItem extends MemoryLink { status: string; created_at: string }

export interface MemoryRevision { edit_actor?: "owner" | "assistant" | "nightly" | null; id: string; title: string; revision_no: number; state: string; created_at: string }

export interface MemoryHistory { items: MemoryRevision[]; has_more: boolean }

export interface MemoryDetail extends MemoryLink {
  status: string; body: string; edit_body: string; body_limit?: number; editable: boolean; revision_no?: number; revision_state?: string;
  edit_actor?: "owner" | "assistant" | "nightly" | null;
  source_offset_chars?: number; source_next_offset_chars?: number; source_has_more?: boolean;
  conversation_id?: string; notes: string[]; links: MemoryLink[]; link_total?: number; links_has_more?: boolean;
  records: {title: string; text: string}[]; records_truncated?: boolean; history: MemoryHistory;
}

const memoryPath = (persona: string) => `/daily/personas/${encodeURIComponent(persona)}/memory-center`;

export const getMemoryOverview = (persona: string, signal: AbortSignal) => request<{counts: Record<string, number>}>(memoryPath(persona), {signal});

export type MemoryDomain = {id:string;name:string;system_key:string|null;status:string;atomic_count:number;topic_count:number};
export const getMemoryDomains = (persona:string,signal?:AbortSignal) => request<{domains:MemoryDomain[]}>(`${memoryPath(persona)}/domains`,{signal});

export const listMemoryItems = (persona: string, kind: MemoryKind, offset: number, q: string, conversation: string, signal: AbortSignal, filters: {status:string;since:string;until:string;domain_id?:string}) =>
  request<{items: MemoryItem[]; total: number; has_more: boolean}>(`${memoryPath(persona)}/items/${kind}?${new URLSearchParams({offset: String(offset), q, ...filters, ...(conversation ? {conversation} : {})})}`, {signal});

export const getMemoryDetail = (persona: string, item: MemoryLink, signal: AbortSignal, linkOffset = 0, bodyOffset = 0) =>
  request<MemoryDetail>(`${memoryPath(persona)}/items/${item.kind}/${encodeURIComponent(item.id)}?${new URLSearchParams({link_offset: String(linkOffset), offset_chars: String(bodyOffset), ...(item.revision_id ? {revision: item.revision_id} : {}), ...(item.expected_sha256 ? {expected_sha256: item.expected_sha256} : {})})}`, {signal});

export const getMemoryHistory = (persona: string, item: MemoryLink, offset: number, signal: AbortSignal) =>
  request<MemoryHistory>(`${memoryPath(persona)}/items/${item.kind}/${encodeURIComponent(item.id)}/revisions?offset=${offset}`, {signal});

export const correctMemoryText = (persona: string, item: MemoryLink, body: {title: string; body: string; expected_revision_id: string; idempotency_key: string}) =>
  request<{id: string; revision_id: string}>(`${memoryPath(persona)}/items/${item.kind}/${encodeURIComponent(item.id)}/revisions`, {method: "POST", body: JSON.stringify(body)});

export interface MemoryPrompt {
  key: string; label: string; role: string; group: string; description: string; availability: string;
  body: string; revision: string; saved_at: string | null; fixed: string; max_body_chars: number;
  warning: string | null;
  previous: {body: string; revision: string; saved_at: string} | null;
}

export const getMemoryPrompts = (signal?: AbortSignal) => request<{items: MemoryPrompt[]}>("/daily/memory-prompts", {signal});

export const saveMemoryPrompt = (key: string, body: {body: string; expected_revision: string; request_id: string}) =>
  request<MemoryPrompt>(`/daily/memory-prompts/${encodeURIComponent(key)}`, {method:"PUT", body:JSON.stringify(body)});

export const rollbackMemoryPrompt = (key: string, body: {expected_revision: string; request_id: string}) =>
  request<MemoryPrompt>(`/daily/memory-prompts/${encodeURIComponent(key)}/rollback`, {method:"POST", body:JSON.stringify(body)});

export interface AtomicMemorySourceRef {
  ordinal: number;
  kind: "user" | "assistant";
  message_id: string;
  content_sha256: string;
}

export interface AtomicMemoryAssetRef {
  asset_id: string;
  asset_sha256: string;
  extraction_version: string;
}

export interface AtomicMemoryEmotionCardRef {
  card_id: string;
  revision_id: string;
  revision_no: number;
  title: string;
  linked_at: string;
}

export interface AtomicMemoryItem {
  id: string;
  batch_id: string | null;
  persona_id: string;
  conversation_id: string | null;
  status: string;
  domain_id: string;
  domain_name: string;
  domain_system_key?: string | null;
  spoken_at: string;
  topic_id?: string | null;
  absorbed_in_revision?: string | null;
  triage_status: string;
  revision_id: string;
  revision_no: number;
  revision_state: string;
  content: string;
  content_sha256: string;
  event_date: string | null;
  event_date_precision: string;
  event_date_end?: string | null;
  epistemic_status: string;
  cues: string[];
  entities: string[];
  importance: number;
  edit_origin: string;
  sources: AtomicMemorySourceRef[];
  assets: AtomicMemoryAssetRef[];
  emotion_cards?: { total: number; items: AtomicMemoryEmotionCardRef[] };
  source_messages?: {
    ordinal: number;
    role: "user" | "assistant";
    message_id: string;
    conversation_id: string;
    content: string;
    created_at: string;
  }[];
  created_at: string;
  updated_at: string;
}

export interface AtomicMemoryRevision {
  revision_id: string;
  revision_no: number;
  state: string;
  content: string;
  content_sha256: string;
  event_date: string | null;
  event_date_precision: string;
  event_date_end?: string | null;
  epistemic_status: string;
  cues: string[];
  entities: string[];
  importance: number;
  edit_origin: string;
  created_at: string;
}

export const listAtomicMemories = (
  persona: string,
  params: { domain_id?: string; status?: string; triage_status?: string; q?: string; offset?: number; limit?: number },
  signal?: AbortSignal,
) => {
  const qs = new URLSearchParams();
  if (params.domain_id) qs.set("domain_id", params.domain_id);
  if (params.status) qs.set("status", params.status);
  if (params.triage_status) qs.set("triage_status", params.triage_status);
  if (params.q) qs.set("q", params.q);
  if (params.offset !== undefined) qs.set("offset", String(params.offset));
  if (params.limit !== undefined) qs.set("limit", String(params.limit));
  return request<{ total: number; items: AtomicMemoryItem[] }>(`${memoryPath(persona)}/atomic?${qs.toString()}`, { signal });
};

export const getAtomicMemoryDetail = (persona: string, atomicId: string, signal?: AbortSignal) =>
  request<AtomicMemoryItem>(`${memoryPath(persona)}/atomic/${encodeURIComponent(atomicId)}`, { signal });

export const getAtomicMemoryRevisions = (persona: string, atomicId: string, signal?: AbortSignal) =>
  request<{ revisions: AtomicMemoryRevision[] }>(`${memoryPath(persona)}/atomic/${encodeURIComponent(atomicId)}/revisions`, { signal });

export const reviseAtomicMemory = (
  persona: string,
  atomicId: string,
  body: {
    content: string;
    expected_revision_id?: string;
    expected_sha256?: string;
    domain_id?: string;
    event_date?: string | null;
    event_date_end?: string | null;
    event_date_precision?: "day" | "month" | "year" | "range" | "unknown";
  },
) => request<AtomicMemoryItem>(`${memoryPath(persona)}/atomic/${encodeURIComponent(atomicId)}/revisions`, {
  method: "POST",
  body: JSON.stringify(body),
});

export const deleteAtomicMemory = (persona: string, atomicId: string) =>
  request<{ id: string; status: string }>(`${memoryPath(persona)}/atomic/${encodeURIComponent(atomicId)}`, {
    method: "DELETE",
  });

// ── 暗房信箱（私密域）─────────────────────────────────────────
export type PrivateLetterState = "sealed" | "ready" | "opened";

export interface PrivateLetter {
  letter_id: string;
  title: string;
  status: "active" | "archived" | "deleted";
  state: PrivateLetterState;
  created_at: string;
  unlock_at: string | null;
  opened_at: string | null;
  created_local: string;
  unlock_local: string;
  opened_local: string;
  body?: string;
  already_opened?: boolean;
  already_saved?: boolean;
}

const lettersPath = (persona: string) =>
  `/daily/personas/${encodeURIComponent(persona)}/private-letters`;

export const listPrivateLetters = (persona: string, limit: number, offset: number, signal?: AbortSignal) =>
  request<{letters: PrivateLetter[]; total: number; has_more: boolean; ready_count: number; offset: number; limit: number}>(
    `${lettersPath(persona)}?${new URLSearchParams({limit: String(limit), offset: String(offset)})}`,
    {signal},
  );

/** 入口角标用的轻量计数：只取一页，用列表带来的 ready_count。 */
export const getPrivateLettersReadyCount = async (persona: string, signal?: AbortSignal) =>
  (await listPrivateLetters(persona, 1, 0, signal)).ready_count;

export const getPrivateLetter = (persona: string, letterId: string, signal?: AbortSignal) =>
  request<PrivateLetter>(`${lettersPath(persona)}/${encodeURIComponent(letterId)}`, {signal});

export const openPrivateLetter = (persona: string, letterId: string) =>
  request<PrivateLetter>(`${lettersPath(persona)}/${encodeURIComponent(letterId)}/open`, {method: "POST"});

export const archivePrivateLetter = (persona: string, letterId: string) =>
  request<PrivateLetter>(`${lettersPath(persona)}/${encodeURIComponent(letterId)}/archive`, {method: "POST"});

export const deletePrivateLetter = (persona: string, letterId: string) =>
  request<PrivateLetter>(`${lettersPath(persona)}/${encodeURIComponent(letterId)}/delete`, {method: "POST"});


export interface TopicReviewTopicRef {
  id: string;
  name: string;
  status: string;
  role: "primary" | "peer";
  affected: boolean;
}

export interface TopicReviewGroup {
  primary_id: string;
  primary_name: string;
  reasons: string[];
  action: string;
  output: string | null;
  undone_at: string | null;
  can_undo: boolean;
  topics: TopicReviewTopicRef[];
}

export interface TopicReviewRun {
  id: string;
  review_date: string;
  status: string;
  created_at: string;
  updated_at: string;
  groups: TopicReviewGroup[];
}

export interface TopicReviewsResponse {
  reviews: TopicReviewRun[];
  thresholds: {
    duplicate_min_cosine: number;
    idle_related_min_cosine: number;
    long_min_cosine: number;
    long_chars: number;
    idle_days: number;
    max_groups: number;
    max_long_only_groups: number;
  };
}

export const listTopicReviews = (persona: string, limit = 20, signal?: AbortSignal) =>
  request<TopicReviewsResponse>(
    `/daily/personas/${encodeURIComponent(persona)}/memory-center/topic-reviews?${new URLSearchParams({limit: String(limit)})}`,
    {signal},
  );

export const undoTopicReview = (persona: string, reviewId: string, output: string) =>
  request<{ok: boolean; review_id: string; output: string}>(
    `/daily/personas/${encodeURIComponent(persona)}/memory-center/topic-reviews/${encodeURIComponent(reviewId)}/undo`,
    {method: "POST", body: JSON.stringify({output})},
  );
