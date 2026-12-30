/** Starcore notification projections, unified activities, attention, and runtime health. */
import { request } from "./client";

export type StarcoreCategory = "action" | "reply" | "recovered";

export type UnifiedActivityStatus =
  | "pending"
  | "processing"
  | "waiting_confirmation"
  | "retrying"
  | "completed"
  | "partial"
  | "failed"
  | "interrupted"
  | "skipped";

export type StarcoreNotice = {
  id: number;
  category: StarcoreCategory;
  kind: string;
  title: string;
  body: string;
  persona_id: string | null;
  persona_name: string | null;
  conversation_id: string | null;
  conversation_name: string | null;
  source_kind: string;
  source_id: string;
  message_id: string | null;
  created_at: string;
  updated_at: string;
  read_at: string | null;
  resolved_at: string | null;
  target: string | null;
};

export type StarcoreCounts = Record<StarcoreCategory, { total: number; unread: number }> & {
  attention?: { total: number; unread: number };
  worker_running?: boolean;
};

export const getStarcoreCounts = (signal?: AbortSignal) =>
  request<StarcoreCounts>("/starcore/counts", { signal });

export const getStarcoreNotices = (
  category: StarcoreCategory,
  before?: number,
  signal?: AbortSignal,
) =>
  request<{ items: StarcoreNotice[]; next_before: number | null }>(
    `/starcore/notifications?${new URLSearchParams({
      category,
      ...(before ? { before: String(before) } : {}),
    })}`,
    { signal },
  );

export const readStarcoreNotices = (
  ids: number[],
  category?: Exclude<StarcoreCategory, "reply">,
) =>
  request<{ ok: boolean }>("/starcore/read", {
    method: "POST",
    body: JSON.stringify({ ids, ...(category ? { category } : {}) }),
  });

export const seeAssistantReplies = (
  conversation: string,
  message_ids: string[],
  signal?: AbortSignal,
) =>
  request<{ ok: boolean }>(
    `/starcore/conversations/${encodeURIComponent(conversation)}/seen`,
    {
      method: "POST",
      body: JSON.stringify({ message_ids }),
      signal,
    },
  );

export type ActivityIssue = {
  label: string;
  stage: string;
  message: string;
  outcome: string;
  next_step: string;
  at: string;
};

export type AtomicActivityStats = {
  state: string;
  unified_status?: UnifiedActivityStatus;
  batches: Record<"total" | "succeeded" | "failed" | "running" | "staged", number>;
  message_count: number;
  atomic_count: number;
  unknown_output_batches: number;
  empty_batches: number;
  remaining_messages: number | null;
  batch_id: string;
  needs_attention?: boolean;
  issues: ActivityIssue[];
};

export type NightlyActivityStats = {
  state: string;
  unified_status?: UnifiedActivityStatus;
  run_date: string;
  skip_reason: string | null;
  issues: ActivityIssue[];
  plans: Record<
    "total" | "effective" | "planned" | "running" | "artifact_ready" | "succeeded" | "no_change" | "failed" | "merged" | "invalidated",
    number
  >;
  digest_count: number;
  topic_count: number;
  new_topics: number;
  updated_topics: number;
  unknown_topic_items: number;
  materials: Record<"total" | "absorbed" | "covered" | "considered" | "inspected" | "without_disposition", number>;
  needs_attention?: boolean;
};

export type WakeActivityStats = {
  state: string;
  unified_status: UnifiedActivityStatus;
  trigger_kind: "natural" | "scheduled" | string;
  trigger_label: string;
  reason: string;
  wakeup_id?: string | null;
  turn_id?: string | null;
  attempt_id?: string | null;
  attempt_count?: number;
  error_code?: string | null;
  started_at?: string | null;
  finished_at?: string | null;
  duration_ms?: number | null;
  tool_counts: Record<"total" | "succeeded" | "failed" | "unknown" | "denied" | "running" | "pending", number>;
  pending_approvals?: number;
  autonomy: {
    thoughts_created: number;
    todos_created: number;
    todos_completed: number;
    todos_abandoned: number;
    todos_confirmed?: number;
    wakeups_created: number;
    wakeups_cancelled: number;
    total: number;
  };
  has_reply: boolean;
  assistant_message_id?: string | null;
  silent: boolean;
  no_other_action: boolean;
  needs_attention: boolean;
  summary: string;
  reply_target?: string | null;
  conversation_target?: string | null;
  issues: ActivityIssue[];
};

export type CognitionActivityStats = {
  state: string;
  unified_status: UnifiedActivityStatus;
  month?: string;
  batch_no?: number;
  reviewed_count?: number;
  updated_count?: number;
  started_at?: string | null;
  finished_at?: string | null;
  summary: string;
  needs_attention?: boolean;
  issues: ActivityIssue[];
};

export type UserProfileActivityStats = {
  state: string;
  unified_status: UnifiedActivityStatus;
  job_kind?: string;
  trigger_label?: string;
  attempts?: number;
  has_changes?: boolean;
  change_count?: number | null;
  is_noop?: boolean;
  started_at?: string | null;
  finished_at?: string | null;
  summary: string;
  needs_attention?: boolean;
  issues: ActivityIssue[];
};

export type LetterActivityStats = {
  state: string;
  unified_status: UnifiedActivityStatus;
  envelope_status?: string;
  unlock_at?: string | null;
  opened_at?: string | null;
  started_at?: string | null;
  finished_at?: string | null;
  summary: string;
  needs_attention?: boolean;
  issues: ActivityIssue[];
};

export type StarcoreActivityKind = "atomic" | "nightly" | "wake" | "cognition" | "user_profile" | "letter" | "image_switch" | "tool_experience";

export type StarcoreActivity = {
  id: string;
  persona_id: string | null;
  persona_name: string;
  conversation_id: string | null;
  conversation_name: string | null;
  created_at: string;
  updated_at: string;
  read_at: string | null;
  target: string | null;
  has_process?: boolean;
} & (
  | { kind: "atomic"; stats: AtomicActivityStats }
  | { kind: "nightly"; stats: NightlyActivityStats }
  | { kind: "wake"; stats: WakeActivityStats }
  | { kind: "cognition"; stats: CognitionActivityStats }
  | { kind: "user_profile"; stats: UserProfileActivityStats }
  | { kind: "letter"; stats: LetterActivityStats }
  | { kind: "image_switch" | "tool_experience"; stats: Pick<LetterActivityStats, "summary" | "issues" | "state" | "unified_status" | "needs_attention"> }
);

export type StarcoreActivityFilters = {
  persona_id?: string;
  kind?: string;
  status?: string;
  include_noop?: boolean;
};

export type StarcoreActivitiesPage = {
  items: StarcoreActivity[];
  next_before: string | null;
  folded_noop_count?: number;
  personas?: Array<{ id: string; label: string }>;
};

export const getStarcoreActivities = (
  before?: string,
  signal?: AbortSignal,
  filters?: StarcoreActivityFilters,
) => {
  const params = new URLSearchParams();
  if (before) params.set("before", before);
  if (filters?.persona_id) params.set("persona_id", filters.persona_id);
  if (filters?.kind) params.set("kind", filters.kind);
  if (filters?.status) params.set("status", filters.status);
  if (filters?.include_noop) params.set("include_noop", "true");
  const qs = params.toString();
  return request<StarcoreActivitiesPage>(`/starcore/activities${qs ? "?" + qs : ""}`, { signal });
};

export const readStarcoreActivities = (ids: string[]) =>
  request<{ ok: boolean }>("/starcore/activities/read", {
    method: "POST",
    body: JSON.stringify({ ids }),
  });

export type StarcoreProcessTool = {
  id: string;
  tool_name: string;
  status: string;
  started_at: string | null;
  finished_at: string | null;
  duration_ms: number | null;
  arguments_preview: string;
  result_preview: string;
  error_code: string | null;
  conversation_id: string;
  turn_id: string;
  attempt_id: string | null;
  segment_id: string | null;
  fallback_arguments: string | null;
  fallback_result: string | null;
};

export type StarcoreActivityProcess = {
  persona_id: string;
  conversation_id: string;
  conversation_name: string;
  claim: { source: string; reason: string; status: string; created_at: string; updated_at: string } | null;
  turn: {
    id: string;
    status: string;
    turn_kind: string;
    attempt_count: number;
    error_code: string | null;
    has_reply: boolean;
    assistant_message_id: string | null;
    created_at: string;
    updated_at: string;
  } | null;
  attempts: Array<{ id: string; attempt_no: number; status: string; error_code: string | null; created_at: string; finished_at: string | null }>;
  tools: StarcoreProcessTool[];
  approvals: Array<{ id: string; tool_id: string | null; status: string; display: Record<string, unknown>; requested_at: string; decided_at: string | null }>;
  autonomy_changes: {
    thoughts: Array<{ id: string; content: string; status: string; created_at: string }>;
    todos: Array<{ id: string; title: string; status: string; updated_at: string }>;
    wakeups: Array<{ id: string; reason: string; status: string; next_wake_at: string | null }>;
  };
};

export const getStarcoreActivityProcess = (activityId: string, signal?: AbortSignal) =>
  request<StarcoreActivityProcess>(`/starcore/activities/${encodeURIComponent(activityId)}/process`, { signal });

export type StarcoreAttentionItem = {
  id: string;
  source_type: string;
  status: string;
  severity: "high" | "medium";
  persona_id: string | null;
  persona_name: string;
  conversation_id: string | null;
  conversation_name: string | null;
  title: string;
  where: string;
  what_failed: string;
  preserved: string;
  next_step: string;
  user_action_needed: boolean;
  user_action_label: string;
  updated_at: string;
  read_at: string | null;
  resolved: boolean;
  target: string | null;
  target_label: string;
  turn_id: string | null;
  diagnostics: Record<string, unknown>;
};

export const getStarcoreAttention = (signal?: AbortSignal, offset = 0) =>
  request<{ items: StarcoreAttentionItem[]; total: number; unread: number }>(
    offset ? `/starcore/attention?offset=${offset}` : "/starcore/attention", { signal },
  );

export const readStarcoreAttention = (ids: string[]) =>
  request<{ ok: boolean }>("/starcore/attention/read", {
    method: "POST",
    body: JSON.stringify({ ids }),
  });

export type StarcoreHealthModule = {
  key: string;
  name: string;
  setting_enabled: boolean;
  setting_label: string;
  worker_running: boolean;
  loop_active: boolean;
  runtime_label: string;
  current_task: string | null;
  current_stage: string;
  last_progress_at: string | null;
  stalled: boolean;
  pending_count: number;
  pending_hint: string | null;
  failed_count: number;
  recent_success_at: string | null;
  recent_failure_at: string | null;
};

export type StarcoreRuntimeHealth = {
  checked_at: string;
  worker: {
    running: boolean;
    status_label: string;
    updated_at: string | null;
    age_seconds: number | null;
    pid: number | null;
    loops: Record<string, boolean>;
  };
  modules: StarcoreHealthModule[];
};

export const getStarcoreHealth = (signal?: AbortSignal) =>
  request<StarcoreRuntimeHealth>("/starcore/health", { signal });
