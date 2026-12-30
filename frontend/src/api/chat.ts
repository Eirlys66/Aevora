/** Daily conversations, turns, distillation status and chat presentation streams. */
import { BASE, getApiToken, request, throwApiError } from "./client";
import type { DailyMessageAsset } from "./assets";
import type { ReadingInvitation } from "./readingInvitations";

export type DailyDistillMode = "retain" | "idle" | "manual";

export interface DailyConversation {
  id: string;
  persona_id: string;
  title: string;
  /** **现有模式**的保留消息数（按会话）；null = 用后端默认 40。
   *  切到空闲/手动模式不改它，切回来时原样还在。 */
  retain_count: number | null;
  /** 整理模式：retain=现有，idle=空闲，manual=手动。 */
  distill_mode: DailyDistillMode;
  /** 空闲模式参数；null = 用默认值（20 分钟 / 10 条）。 */
  distill_idle_minutes: number | null;
  distill_idle_min_messages: number | null;
  created_at: string;
  updated_at: string;
}

export type MessageRef = {id: string; role: "user" | "assistant"; fingerprint: string};
export type TurnOperation = {
  action: "edit_resend" | "regenerate" | "retry";
  turn_id: string;
  turn_version: string;
  topic_ids: string[];
};
export interface DailyMessage {
  fingerprint?: string;
  turn_version?: string;
  topic_labels?: Record<string, string>;
  topic_ids?: string[];
  quote?: (MessageRef & {preview: string; truncated: boolean; unavailable?: false}) | {unavailable: true};
  blocked?: string;
  retry_blocked?: string;
  unfinished?: string;
  replacement_failed?: boolean;
  failed_operation?: string;
  id: string;
  conversation_id: string;
  turn_id: string;
  role: "user" | "assistant" | "system";
  content: string;
  attachments: string[];
  /** 消息附件（daily_message_assets 权威投影）；旧响应可能没有该字段。 */
  assets?: DailyMessageAsset[];
  source_kind: string;
  model_role?: string | null;
  model_name?: string | null;
  created_at: string;
  turn_order?: number;
  message_order?: number;
  tool_call_count?: number;
  presentation_attempts?: ChatPresentationAttempt[];
  usage?: DailyMessageUsage;
  reading_invitation?: ReadingInvitation;
}

export interface DailyMessageUsageRequest {
  index: number;
  phase?: string | null;
  previous_tools?: string[];
  prompt_tokens: number | null;
  cached_tokens: number | null;
  uncached_tokens?: number | null;
  hit_ratio: number | null;
  model?: string | null;
  reasoning_effort?: string | null;
  measured_at?: string | null;
}

export interface DailyMessageUsage {
  turn_id?: string;
  attempt_id?: string | null;
  attempt_no?: number;
  is_replacement?: boolean;
  model?: string | null;
  reasoning_effort?: string | null;
  request_count: number;
  last_prompt_tokens: number | null;
  prompt_tokens: number | null;
  cached_tokens: number | null;
  uncached_tokens: number | null;
  hit_ratio: number | null;
  known_cached_tokens?: number | null;
  known_cache_count?: number;
  known_hit_ratio?: number | null;
  complete: boolean;
  cache_status?: "known" | "partial" | "missing" | "unknown";
  requests: DailyMessageUsageRequest[];
}

export interface DailyEvent {
  seq: number;
  conversation_id: string;
  turn_id: string | null;
  type: string;
  payload: Record<string, unknown>;
  created_at: string;
}

export const listDailyConversations = (personaId: string) =>
  request<{ conversations: DailyConversation[] }>(`/daily/personas/${encodeURIComponent(personaId)}/conversations`)
    .then((r) => r.conversations);

export const createDailyConversation = (
  personaId: string,
  options: {
    title?: string;
    mode?: DailyDistillMode;
    idleMinutes?: number | null;
    idleMinMessages?: number | null;
  } = {},
) =>
  request<DailyConversation>("/daily/conversations", {
    method: "POST",
    body: JSON.stringify({
      persona_id: personaId,
      title: options.title ?? "",
      distill_mode: options.mode ?? "retain",
      distill_idle_minutes: options.idleMinutes ?? null,
      distill_idle_min_messages: options.idleMinMessages ?? null,
    }),
  });

export const renameDailyConversation = (conversationId: string, title: string) =>
  request<DailyConversation>(`/daily/conversations/${encodeURIComponent(conversationId)}/title`, {
    method: "PATCH", body: JSON.stringify({ title }),
  });

export interface ConversationDeletionImpact {
  id: string;
  plan_digest: string;
  user_message_count: number;
  assistant_message_count: number;
  media_reference_count: number;
  memory_ids: string[];
  emotion_card_ids: string[];
}

export const getConversationDeletionImpact = (conversationId: string) =>
  request<ConversationDeletionImpact>(`/daily/conversations/${encodeURIComponent(conversationId)}/deletion-impact`);

export const archiveDailyConversation = (conversationId: string, planDigest: string) =>
  request<{ conversation_id: string; archived: boolean; backend_records_retained: boolean }>(
    `/daily/conversations/${encodeURIComponent(conversationId)}`, {
      method: "DELETE", body: JSON.stringify({ plan_digest: planDigest }),
    });

export const listDailyMessages = (conversationId: string) =>
  request<{ messages: DailyMessage[] }>(`/daily/conversations/${encodeURIComponent(conversationId)}/messages`)
    .then((r) => r.messages);

export interface DailyMessagePage {
  messages: DailyMessage[];
  has_older?: boolean;
  has_newer?: boolean;
}
export const listDailyMessagePage = (conversationId: string, cursor: {before?: string; after?: string; around?: string} = {}) => {
  const query = new URLSearchParams({paged: "true", limit: "60", ...cursor});
  return request<DailyMessagePage>(`/daily/conversations/${encodeURIComponent(conversationId)}/messages?${query}`);
};

export interface DailyRecallStage {
  stage: string;
  [key: string]: unknown;
}

export interface DailyRecallTrace {
  engine: string | null;
  version: number | null;
  query_chars: number | null;
  stages: DailyRecallStage[];
}

export interface DailyMessageRecall {
  message_id: string;
  turn_id: string;
  state: "available" | "empty" | "unavailable" | "partial";
  reason?: "legacy" | "integrity";
  trace?: DailyRecallTrace | null;
  items: {
    id: string; title: string; content: string; preceding_content: string | null;
    layer: "surface" | "t0" | "recall";
    source_kind: string | null; entity_id: string | null; revision_id: string | null; paragraph_no: number | null;
  }[];
}

export const getDailyMessageRecall = (conversationId: string, messageId: string, signal: AbortSignal) =>
  request<DailyMessageRecall>(`/daily/conversations/${encodeURIComponent(conversationId)}/messages/${encodeURIComponent(messageId)}/recall`, { signal });

export interface DailyMessageTools {
  message_id: string; turn_id: string; state: "available" | "empty" | "partial";
  total: number; offset: number; next_offset: number; has_more: boolean;
  items: {
    id: string; call_id: string; name: string; status: "completed" | "failed" | "unknown";
    attempt_no: number; attempt_status: string; arguments: string; arguments_truncated: boolean;
    result: string; truncated: boolean; delivered: boolean;
  }[];
}

export const getDailyMessageTools = (conversationId: string, messageId: string,
  offset: number, signal: AbortSignal) => request<DailyMessageTools>(
    `/daily/conversations/${encodeURIComponent(conversationId)}/messages/${encodeURIComponent(messageId)}/tools?offset=${offset}`, { signal });

export const sendDailyTurn = (
  conversationId: string, content: string, idempotencyKey: string,
  skipDistillationCheck = false, assetIds: string[] = [],
) =>
  request<{ turn: Record<string, unknown>; messages: DailyMessage[] }>(
    `/daily/conversations/${encodeURIComponent(conversationId)}/turns`,
    {
      method: "POST",
      body: JSON.stringify({
        content, idempotency_key: idempotencyKey,
        skip_distillation_check: skipDistillationCheck,
        asset_ids: assetIds,
      }),
    },
  );

/** 改整理模式 / 参数 / 现有模式保留条数。只传要改的字段，其余不动。 */
export const updateDailyConversationSettings = (
  conversationId: string,
  body: {
    retain_count?: number | null;
    distill_mode?: DailyDistillMode;
    distill_idle_minutes?: number | null;
    distill_idle_min_messages?: number | null;
  },
) =>
  request<DailyConversation>(`/daily/conversations/${encodeURIComponent(conversationId)}`, {
    method: "PATCH", body: JSON.stringify(body),
  });

export const updateDailyConversationRetain = (conversationId: string, retainCount: number | null) =>
  updateDailyConversationSettings(conversationId, { retain_count: retainCount });

/** 整理一次会话。intent=manual 是用户主动点击：跳过自动门槛，仍需过锁与容量。 */
export const runDailyDistillation = (
  conversationId: string, intent: "auto" | "manual" = "auto",
) =>
  request<{
    status: string;
    batch_id?: string;
    memory_id?: string | null;
    message_count?: number;
    char_count?: number;
    remainder_messages?: number;
    partial?: boolean;
    stop_reason?: string;
    pending_messages?: number;
    pending_chars?: number;
  }>(`/daily/conversations/${encodeURIComponent(conversationId)}/distillations`, {
    method: "POST", body: JSON.stringify({ intent }),
  });

export const getDailyContextNotice = (conversationId: string) =>
  request<{ notice: { seq: number; type: string; created_at: string } | null }>(
    `/daily/conversations/${encodeURIComponent(conversationId)}/context-notice`);

export const listDailyEvents = async (conversationId: string, after = 0) => {
  const events: DailyEvent[] = [];
  let cursor = after;
  while (true) {
    const page = await request<{ events: DailyEvent[]; next_cursor: number; has_more: boolean }>(
      `/daily/conversations/${encodeURIComponent(conversationId)}/events?after=${cursor}&limit=500`,
    );
    events.push(...page.events);
    if (!page.has_more || page.next_cursor <= cursor || page.events.length === 0) {
      return { events, next_cursor: page.next_cursor, has_more: false };
    }
    cursor = page.next_cursor;
  }
};

export interface DailyDistillationBatch {
  id: string;
  status: "running" | "staged" | "succeeded" | "failed";
  error_code: string | null;
  message_count: number;
  char_count: number;
  attempt_count: number;
  created_at: string;
  finished_at: string | null;
  /** 本批的有效保留数：只有现有模式是窗口设置，空闲/手动恒为 0。 */
  retain_count?: number;
  trigger_source?: "existing_auto" | "idle_auto" | "manual" | "recovery";
  /** 本次整理前有多少条未整理、本批之后还剩多少条（部分整理时 > 0）。 */
  pending_before?: number | null;
  remainder_messages?: number | null;
}

export interface DailyCacheUsage {
  prompt_tokens: number | null;
  cached_tokens: number | null;
  hit_ratio: number | null;
  complete: boolean;
  requests: { prompt_tokens: number | null; cached_tokens: number | null; hit_ratio: number | null; measured_at: string }[];
}

export interface DailyDistillationStatus {
  cache_usage?: DailyCacheUsage | null;
  tool_warnings?: string[];
  distillation_running?: boolean;
  server_time?: string;
  idle_scheduler_enabled?: boolean;
  context_capacity?: {
    configured: boolean;
    estimated_tokens: number | null;
    measured_at: string | null;
    work_tokens: number | null;
    hard_input_tokens: number | null;
    display_limit: number | null;
    input_limit: number | null;
    stale_after_distillation: boolean;
    count_triggered: boolean;
    count_threshold: number;
    notice_ratio: number | null;
    block_ratio: number | null;
  };
  /** 窗口设置，切到空闲/手动模式时也不变。 */
  retain_count: number;
  mode: DailyDistillMode;
  /** 本批实际保留数（空闲/手动为 0）。 */
  effective_retain: number;
  idle_minutes: number;
  idle_min_messages: number;
  idle_anchor_at: string | null;
  idle_seconds: number;
  idle_eligible: boolean;
  /** eligible / not_armed / replying / below_min_messages / idle_too_short / auto_paused … */
  idle_reason: string;
  auto_paused: boolean;
  auto_error: string | null;
  pending_messages: number;
  pending_chars: number;
  undistilled_messages: number;
  undistilled_completed_messages: number;
  triggered: boolean;
  latest_batch: DailyDistillationBatch | null;
}

/** 会话整理状态：刷新恢复 + 空闲模式进度显示。 */
export const getDailyDistillationStatus = (conversationId: string) =>
  request<DailyDistillationStatus>(
    `/daily/conversations/${encodeURIComponent(conversationId)}/distillations/latest`,
  );

export const stopDailyTurn = (conversationId: string) =>
  request<{ stop_requested: boolean }>(`/daily/conversations/${encodeURIComponent(conversationId)}/stop`, { method: "POST" });

// Chat streams are presentation records, never extra chat messages.
export interface ChatSegment { model_request_id: string; text: string; phase: string }

export interface ChatTool { call_id: string; name: string; status: string }

export interface ChatDisplayItem {
  id:string; turn_id:string; attempt_id:string; ordinal:number; model_request_id:string;
  kind:'thinking'|'public_process_text'|'answer'|'tool'; status:string; length:number;
  text?:string; call_id?:string; tool_name?:string; arguments_preview:string; result_preview:string;
  message_id?:string|null; updated_at:string;
}

export interface ChatPresentationPage { items:ChatDisplayItem[]; has_more:boolean; next_after:number }

export interface ChatPresentationAttempt extends ChatPresentationPage { attempt_id:string; attempt_no:number; status:string }

export interface ChatDisplayDetail { text?:string; has_more?:boolean; next_offset?:number; status:string; state?:string; arguments?:string; arguments_truncated?:boolean; result?:string; truncated?:boolean; delivered?:boolean }

export const getChatPresentation = (conversation:string,turn:string,attempt:string,after=0,signal?:AbortSignal) => request<ChatPresentationPage>(`/daily/conversations/${encodeURIComponent(conversation)}/turns/${encodeURIComponent(turn)}/presentation?${new URLSearchParams({attempt_id:attempt,after:String(after)})}`,{signal});

export const getChatDisplayDetail = (conversation:string,turn:string,attempt:string,segment:string,offset=0,signal?:AbortSignal) => request<ChatDisplayDetail>(`/daily/conversations/${encodeURIComponent(conversation)}/turns/${encodeURIComponent(turn)}/presentation/${encodeURIComponent(segment)}?${new URLSearchParams({attempt_id:attempt,offset:String(offset)})}`,{signal});

export interface ChatStreamState {
  presentation?:ChatPresentationPage;
  turn_id: string; conversation_id: string; attempt_id: string;
  turn_status: string; state: string; seq: number; min_seq: number;
  display_mode: string; stop_reason: string | null;
  segments: ChatSegment[]; tools: ChatTool[]; retained: boolean; cancel_requested: boolean;
  user_message_id: string; assistant_message_id: string | null;
  error: { code: string; message: string; detail: Record<string, unknown> } | null;
}

export interface ChatStreamEvent {
  turn_id: string; attempt_id: string; seq: number; type: string;
  model_request_id: string | null; payload: Record<string, unknown>;
}

export const startDailyTurn = (conversationId: string, content: string, key: string,
  skip = false, assetIds: string[] = [], quote?: MessageRef, operation?: TurnOperation) => request<ChatStreamState>(
    `/daily/conversations/${encodeURIComponent(conversationId)}/turns/${operation ? "action" : "start"}`,
    { method: "POST", body: JSON.stringify({ content, idempotency_key: key,
      skip_distillation_check: skip, asset_ids: assetIds, quote, ...operation }) });

export const deleteChatMessage = (cid: string, ref: MessageRef) =>
  request<{deleted: boolean}>(`/daily/conversations/${encodeURIComponent(cid)}/messages/delete`,
    {method: "POST", body: JSON.stringify(ref)});

export const lookupDailyTurn = (conversationId: string, key: string) => request<ChatStreamState>(
  `/daily/conversations/${encodeURIComponent(conversationId)}/turns/lookup?idempotency_key=${encodeURIComponent(key)}`);

export const getDailyTurnStatus = (conversationId: string, turnId: string) => request<ChatStreamState>(
  `/daily/conversations/${encodeURIComponent(conversationId)}/turns/${encodeURIComponent(turnId)}/status`);

/** SSE fields and multiline data, CRLF and UTF-8 may span arbitrary chunks. */
export async function streamDailyTurn(state: ChatStreamState, signal: AbortSignal,
  onEvent: (event: ChatStreamEvent) => void, onSnapshot: (snapshot: ChatStreamState) => void): Promise<void> {
  const headers = new Headers({ Accept: "text/event-stream" });
  if (getApiToken()) headers.set("Authorization", `Bearer ${getApiToken()}`);
  const response = await fetch(`${BASE}/daily/conversations/${encodeURIComponent(state.conversation_id)}`
    + `/turns/${encodeURIComponent(state.turn_id)}/stream?attempt_id=${encodeURIComponent(state.attempt_id)}&after=${state.seq}`,
    { headers, signal });
  if (!response.ok) await throwApiError(response);
  if (!response.body) throw new Error("浏览器未提供流式响应");
  const reader = response.body.getReader(); const decoder = new TextDecoder("utf-8", { fatal: true });
  let buffer = ""; let fields: string[] = [];
  const dispatch = () => {
    const data = fields.filter((line) => line.startsWith("data:")).map((line) => line.slice(5).replace(/^ /, "")).join("\n");
    const kind = fields.find((line) => line.startsWith("event:"))?.slice(6).trim(); fields = [];
    if (!data) return;
    if (kind === "snapshot") onSnapshot(JSON.parse(data) as ChatStreamState);
    else onEvent(JSON.parse(data) as ChatStreamEvent);
  };
  try {
    while (true) {
      const { done, value } = await reader.read(); buffer += decoder.decode(value, { stream: !done });
      if (buffer.length > 2_000_000) throw new Error("流数据帧过大");
      let index: number;
      while ((index = buffer.indexOf("\n")) >= 0) {
        const line = buffer.slice(0, index).replace(/\r$/, ""); buffer = buffer.slice(index + 1);
        if (!line) dispatch(); else if (!line.startsWith(":")) fields.push(line);
      }
      if (done) break;
    }
    // An unterminated final frame is not a completion signal. Status is queried.
  } finally { await reader.cancel().catch(() => {}); reader.releaseLock(); }
}

export const currentDailyTurn = (conversationId: string) => request<{stream: ChatStreamState | null}>(
  `/daily/conversations/${encodeURIComponent(conversationId)}/turns/current`).then((r) => r.stream);

export interface AutonomySettings {
  persona_id: string;
  label: string;
  natural_wake_enabled: boolean;
  quiet_hours_enabled: boolean;
  quiet_start: string;
  quiet_end: string;
  timezone: string;
  cooldown_minutes: number;
  scheduled_wake_limit: number;
  natural_wake_limit: number;
  natural_check_interval_minutes: number;
  natural_wake_probability: number;
}

export interface BackgroundActivitySettings {
  nightly_consolidation_enabled: boolean;
  cognition_review_enabled: boolean;
  cognition_introspect_enabled: boolean;
}

export const getBackgroundActivitySettings = () =>
  request<BackgroundActivitySettings>("/daily/background/settings");

export const updateBackgroundActivitySettings = (patch: Partial<BackgroundActivitySettings>) =>
  request<BackgroundActivitySettings>("/daily/background/settings", { method: "PUT", body: JSON.stringify(patch) });

export const getAutonomySettings = () =>
  request<AutonomySettings[]>("/daily/autonomy/settings");

export type WakePatch = Partial<Omit<AutonomySettings, "persona_id" | "label" | "timezone">>;

export const updateAutonomySettings = (personaId: string, patch: WakePatch) =>
  request<AutonomySettings>(`/daily/autonomy/settings?persona_id=${encodeURIComponent(personaId)}`, {
    method: "PUT",
    body: JSON.stringify(patch),
  });
