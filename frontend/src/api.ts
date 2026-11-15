/**
 * API 客户端。
 *
 * 关键设计：把 409 daily_ack_required 解析成专用异常，
 * 而不是让调用方去翻 error.detail —— 忘了解析就会把消息悄悄发出去。
 */

import type {
  Artifact,
  Authorization,
  EventItem,
  Message,
  Meta,
  Project,
  Proposal,
  Task,
  TaskDetail,
} from "./types";

const BASE = "/api";
const TOKEN_KEY = "aevora_access_token";

/**
 * 生成一轮聊天的幂等键。
 *
 * `crypto.randomUUID` 只在安全上下文（HTTPS 或 localhost）里存在。自托管常用
 * `http://<局域网/Tailscale IP>` 直连，那里 `isSecureContext === false`、
 * 该函数是 undefined——直接调用会在发送函数第一行抛 TypeError，请求根本发不
 * 出去，界面表现为"点发送没反应"。此处退到 `getRandomValues` 手拼 UUID v4。
 */
export function newIdempotencyKey(): string {
  const c = globalThis.crypto;
  if (c && typeof c.randomUUID === "function") return c.randomUUID();
  if (c && typeof c.getRandomValues === "function") {
    const bytes = c.getRandomValues(new Uint8Array(16));
    bytes[6] = (bytes[6] & 0x0f) | 0x40; // version 4
    bytes[8] = (bytes[8] & 0x3f) | 0x80; // variant 10xx
    const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
  }
  // 没有 Web Crypto 的旧环境：只用于去重标识，不做加密用途。
  return `turn-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 12)}`;
}

export const getApiToken = () => window.sessionStorage.getItem(TOKEN_KEY) ?? "";
export const setApiToken = (value: string) => {
  if (value) window.sessionStorage.setItem(TOKEN_KEY, value);
  else window.sessionStorage.removeItem(TOKEN_KEY);
};

export class ApiError extends Error {
  status: number;
  code: string;
  detail: Record<string, unknown>;

  constructor(status: number, code: string, message: string, detail: Record<string, unknown>) {
    super(message);
    this.status = status;
    this.code = code;
    this.detail = detail;
  }
}

export class DailyAckRequired extends Error {
  authorizationId: string;
  prompt: string;
  day: string;

  constructor(authorizationId: string, prompt: string, day: string) {
    super(prompt);
    this.authorizationId = authorizationId;
    this.prompt = prompt;
    this.day = day;
  }
}

/** 已积累足够的未整理对话：聊天提交被挡回，先蒸馏再重发（草稿与幂等键仍在）。 */
export class DistillationRequired extends Error {
  detail: Record<string, unknown>;

  constructor(message: string, detail: Record<string, unknown>) {
    super(message);
    this.detail = detail;
  }
}

/** 把非 2xx 响应翻成异常。普通 JSON 请求与上传共用，避免两处语义漂移。 */
async function throwApiError(response: Response): Promise<never> {
  const text = await response.text();
  const data = text ? JSON.parse(text) : {};
  const error = data?.error ?? {};
  const detail = (error.detail ?? {}) as Record<string, unknown>;

  if (error.code === "daily_ack_required") {
    throw new DailyAckRequired(
      String(detail.authorization_id ?? ""),
      String(detail.prompt ?? "当前已勾选默认同意授权，是否继续？"),
      String(detail.day ?? ""),
    );
  }
  if (error.code === "distillation_required") {
    throw new DistillationRequired(
      String(error.message ?? "需要先整理记忆"),
      detail,
    );
  }
  throw new ApiError(
    response.status,
    String(error.code ?? "http_error"),
    String(error.message ?? response.statusText),
    detail,
  );
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const headers = new Headers(init?.headers);
  if (init?.body && !headers.has("Content-Type")) headers.set("Content-Type", "application/json");
  const token = getApiToken();
  if (token) headers.set("Authorization", `Bearer ${token}`);
  const response = await fetch(`${BASE}${path}`, {
    ...init,
    headers,
  });

  if (response.status === 204) {
    return undefined as T;
  }

  if (!response.ok) {
    await throwApiError(response);
  }

  const text = await response.text();
  return (text ? JSON.parse(text) : {}) as T;
}

export const getAccessStatus = () => request<{ token_required: boolean }>("/access");

export interface DailyPersona {
  id: string;
  label: string;
  ai_persona: string;
  user_persona: string;
  ai_persona_sections: Record<string, string>;
  user_persona_sections: Record<string, string>;
  ai_persona_resident: Record<string, boolean>;
  user_persona_resident: Record<string, boolean>;
  system_prompt: string;
  prompt_enabled: boolean;
  status: string;
  created_at: string;
  updated_at: string;
}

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

export interface DailyMessage {
  id: string;
  conversation_id: string;
  turn_id: string;
  role: "user" | "assistant";
  content: string;
  attachments: string[];
  /** 消息附件（daily_message_assets 权威投影）；旧响应可能没有该字段。 */
  assets?: DailyMessageAsset[];
  source_kind: string;
  model_role?: string | null;
  model_name?: string | null;
  created_at: string;
}

/** 消息上的一条附件引用（元数据不含存储路径）。 */
export interface DailyMessageAsset {
  source_message_id: string | null;
  assistant_message_id: string | null;
  asset_id: string;
  ordinal: number;
  purpose: string;
  kind: "image" | "file";
  mime_type: string;
  sha256: string;
  original_filename: string | null;
  size_bytes: number;
  extraction_status: string;
}

/** 相册列表里的一条图片资源（kind=image、已被消息引用）。 */
export interface DailyAlbumItem {
  id: string;
  conversation_id: string;
  kind: "image";
  origin: "user_upload" | "model_generated";
  mime_type: string;
  sha256: string;
  original_filename: string | null;
  size_bytes: number;
  extraction_status: string;
  created_at: string;
  /** 来源定位：该资源绑定到的回合与消息（「回到来源消息」用）。 */
  turn_id: string | null;
  source_message_id: string | null;
  assistant_message_id: string | null;
}

export interface ModelConnectionChoice {
  base_url?: string | null; model?: string | null; account_id?: string | null;
  max_input_tokens?: number | null; hard_input_tokens?: number | null; model_context_tokens?: number | null;
  credential_configured?: boolean;
}
export interface DailyModelProfile {
  model_context_tokens?: number | null;
  window_notice?: string | null;
  account_id?: string | null;
  connections?: { openai_compatible: ModelConnectionChoice; chatgpt_subscription: ModelConnectionChoice } | null;
  role: string;
  title: string;
  provider: string;
  base_url: string;
  model: string;
  credential_configured: boolean;
  enabled: boolean;
  used_in_daily_chat: boolean;
  /** 聊天模型工作窗口（tokens）；null 表示使用服务端缺省值。 */
  max_input_tokens: number | null;
  hard_input_tokens: number | null;
}

export interface DailyEvent {
  seq: number;
  conversation_id: string;
  turn_id: string | null;
  type: string;
  payload: Record<string, unknown>;
  created_at: string;
}

/** 域是人工维护的固定分类：有五类初始域，模型只能从中挑一个。 */
export interface DailyDomain {
  id: string;
  name: string;
  scope: string | null;
  aliases: string[];
  status: string;
  origin: "model" | "human";
  /** 「其他」：现有分类都不合适时的兜底桶，界面要单独提示。 */
  is_fallback: boolean;
  last_used_at: string | null;
}

export interface UnattachedEmotionCardReminder {
  id: string;
  title: string;
  created_at: string;
  revision_id: string;
  revision_no: number;
  overdue: boolean;
}

export const listDailyPersonas = () =>
  request<{ personas: DailyPersona[] }>("/daily/personas").then((r) => r.personas);
export type DailyHomeCard = "soren" | "astar";
export type DailyHomeBindings = Record<DailyHomeCard, string | null>;
export const listDailyHomeBindings = () =>
  request<{ bindings: DailyHomeBindings }>("/daily/home-cards").then((r) => r.bindings);
export const bindDailyHomeCard = (card: DailyHomeCard, personaId: string) =>
  request<{ bindings: DailyHomeBindings }>(`/daily/home-cards/${card}`, {
    method: "PUT", body: JSON.stringify({ persona_id: personaId }),
  }).then((r) => r.bindings);
export const createDailyPersona = (body: Partial<DailyPersona> & { label: string; home_card?: DailyHomeCard }) =>
  request<DailyPersona>("/daily/personas", { method: "POST", body: JSON.stringify(body) });
export const updateDailyPersona = (id: string, body: Partial<DailyPersona>) =>
  request<DailyPersona>(`/daily/personas/${encodeURIComponent(id)}`, {
    method: "PATCH", body: JSON.stringify(body),
  });
export const listDailyConversations = (personaId: string) =>
  request<{ conversations: DailyConversation[] }>(`/daily/personas/${encodeURIComponent(personaId)}/conversations`)
    .then((r) => r.conversations);
export const listUnattachedEmotionCardReminders = (personaId: string) =>
  request<{ cards: UnattachedEmotionCardReminder[]; count: number; overdue_after_hours: number }>(
    `/daily/personas/${encodeURIComponent(personaId)}/emotion-cards/unattached?overdue_only=true&limit=50`,
  );
export const attachEmotionCard = (memoryId: string, cardId: string) =>
  request<{ memory_id: string; card_id: string; already_linked: boolean }>(
    `/daily/memories/${encodeURIComponent(memoryId)}/emotion-cards/${encodeURIComponent(cardId)}`,
    { method: "POST" },
  );
export const createDailyConversation = (
  personaId: string,
  options: {
    mode?: DailyDistillMode;
    idleMinutes?: number | null;
    idleMinMessages?: number | null;
  } = {},
) =>
  request<DailyConversation>("/daily/conversations", {
    method: "POST",
    body: JSON.stringify({
      persona_id: personaId,
      title: "",
      distill_mode: options.mode ?? "retain",
      distill_idle_minutes: options.idleMinutes ?? null,
      distill_idle_min_messages: options.idleMinMessages ?? null,
    }),
  });
export const listDailyMessages = (conversationId: string) =>
  request<{ messages: DailyMessage[] }>(`/daily/conversations/${encodeURIComponent(conversationId)}/messages`)
    .then((r) => r.messages);

export interface DailyMessageRecall {
  message_id: string;
  turn_id: string;
  state: "available" | "empty" | "unavailable" | "partial";
  reason?: "legacy" | "integrity";
  items: {
    id: string; title: string; content: string; preceding_content: string | null;
    source_kind: string | null; entity_id: string | null; revision_id: string | null; paragraph_no: number | null;
  }[];
}
export const getDailyMessageRecall = (conversationId: string, messageId: string, signal: AbortSignal) =>
  request<DailyMessageRecall>(`/daily/conversations/${encodeURIComponent(conversationId)}/messages/${encodeURIComponent(messageId)}/recall`, { signal });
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

/** 日常区资源行元数据（daily_assets 序列化；不含存储路径）。 */
export interface DailyAssetMeta {
  id: string;
  conversation_id: string;
  kind: "image" | "file";
  origin: "user_upload" | "model_generated";
  mime_type: string;
  sha256: string;
  original_filename: string | null;
  size_bytes: number;
  extraction_status: string;
  status: string;
  created_at: string;
}

/**
 * 上传一个日常区附件（图片或文件），返回资源元数据。
 *
 * 不能走 `request()`：multipart 的 boundary 必须由浏览器生成。
 * 同会话同内容由服务端幂等去重——重试上传不会产生第二份资源。
 */
export async function uploadDailyAsset(
  conversationId: string, personaId: string, kind: "image" | "file", file: File,
): Promise<DailyAssetMeta> {
  const form = new FormData();
  form.append("persona_id", personaId);
  form.append("kind", kind);
  form.append("file", file, file.name);
  const response = await fetch(
    `${BASE}/daily/conversations/${encodeURIComponent(conversationId)}/assets`,
    { method: "POST", body: form, headers: getApiToken() ? { Authorization: `Bearer ${getApiToken()}` } : {} },
  );
  if (!response.ok) await throwApiError(response);
  const body = await response.json() as { asset: DailyAssetMeta };
  return body.asset;
}

/** 读取单个资源的元数据（刷新恢复待发附件列表用）。 */
export const getDailyAssetMeta = (personaId: string, assetId: string) =>
  request<{ asset: DailyAssetMeta }>(
    `/daily/assets/${encodeURIComponent(assetId)}?persona_id=${encodeURIComponent(personaId)}`,
  ).then((r) => r.asset);

/** 日常区图片相册（分页；只含已随消息发出的图片）。 */
export const listDailyAlbum = (
  personaId: string,
  options: { conversationId?: string; origin?: "user_upload" | "model_generated"; page?: number; pageSize?: number } = {},
) => {
  const params = new URLSearchParams();
  if (options.conversationId) params.set("conversation_id", options.conversationId);
  if (options.origin) params.set("origin", options.origin);
  params.set("page", String(options.page ?? 1));
  params.set("page_size", String(options.pageSize ?? 30));
  return request<{ items: DailyAlbumItem[]; total: number; page: number; page_size: number }>(
    `/daily/personas/${encodeURIComponent(personaId)}/album?${params.toString()}`,
  );
};

/**
 * 拉取资源字节并转成 object URL（缩略图或原件）。
 *
 * `<img>` 标签没法带 Authorization 头，所以用 fetch(blob) 中转。
 * 调用方负责在组件卸载时 `URL.revokeObjectURL`。
 */
export async function fetchDailyAssetUrl(
  personaId: string, assetId: string, variant: "content" | "thumbnail" = "thumbnail",
): Promise<string> {
  const response = await fetch(
    `${BASE}/daily/assets/${encodeURIComponent(assetId)}/${variant}?persona_id=${encodeURIComponent(personaId)}`,
    { headers: getApiToken() ? { Authorization: `Bearer ${getApiToken()}` } : {} },
  );
  if (!response.ok) await throwApiError(response);
  return URL.createObjectURL(await response.blob());
}

/** 下载/打开资源原件（浏览器直接访问；鉴权由 blob 中转完成）。 */
export async function downloadDailyAsset(personaId: string, assetId: string, filename: string): Promise<void> {
  const url = await fetchDailyAssetUrl(personaId, assetId, "content");
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  anchor.click();
  URL.revokeObjectURL(url);
}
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
export const listDailyDomains = (personaId: string) =>
  request<{ domains: DailyDomain[] }>(`/daily/personas/${encodeURIComponent(personaId)}/domains`)
    .then((r) => r.domains);
export const createDailyDomain = (personaId: string, body: {
  name: string; scope?: string | null; aliases?: string[];
}) => request<DailyDomain>(`/daily/personas/${encodeURIComponent(personaId)}/domains`, {
  method: "POST", body: JSON.stringify(body),
});
export const updateDailyDomain = (personaId: string, domainId: string, body: {
  name?: string; scope?: string | null; aliases?: string[];
}) => request<DailyDomain>(
  `/daily/personas/${encodeURIComponent(personaId)}/domains/${encodeURIComponent(domainId)}`,
  { method: "PATCH", body: JSON.stringify(body) },
);
export const listModelProfiles = () =>
  request<{ profiles: DailyModelProfile[]; roles: Record<string, string> }>("/daily/model-profiles");
export const saveModelProfile = (role: string, body: {
  provider: string; base_url: string; model: string; api_key?: string; clear_credential?: boolean;
  account_id?: string; model_context_tokens?: number | null;
  max_input_tokens?: number | null;
  hard_input_tokens?: number | null;
}) => request<DailyModelProfile>(`/daily/model-profiles/${encodeURIComponent(role)}`, {
  method: "PUT", body: JSON.stringify(body),
});

export interface DailyDistillationBatch {
  id: string;
  status: "running" | "staged" | "succeeded" | "failed";
  error_code: string | null;
  message_count: number;
  char_count: number;
  t1_memory_id: string | null;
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
export const listAvailableModels = (role: string) =>
  request<{ models: string[] }>(`/daily/model-profiles/${encodeURIComponent(role)}/available-models`)
    .then((r) => r.models);

export interface DailyToolPackageTool {
  name: string;
  title: string;
  description: string;
  input_schema: Record<string, unknown>;
  allowed: boolean;
}

export interface DailyToolPackageRestriction {
  name: string;
  reason: string;
}

export interface DailyToolPackage {
  id: string;
  label: string;
  summary: string;
  instructions: string;
  endpoint_host: string;
  enabled: boolean;
  credential_configured: boolean;
  tools: DailyToolPackageTool[];
  last_refreshed_at: string | null;
  last_error: string;
  persona_enabled: boolean;
  fixed_injection: boolean;
  status?: string;
  catalog_revision?: number;
  restricted_tools?: DailyToolPackageRestriction[];
}

export const listDailyToolPackages = (personaId: string) =>
  request<{ packages: DailyToolPackage[] }>(
    `/daily/personas/${encodeURIComponent(personaId)}/tool-packages`,
  ).then((r) => r.packages);

export const createDailyToolPackage = (input: {
  label: string; summary: string; instructions: string; endpoint: string; token: string;
}) => request<DailyToolPackage>("/daily/tool-packages", {
  method: "POST", body: JSON.stringify(input),
});

export const updateDailyToolPackage = (personaId: string, packageId: string, input: {
  enabled: boolean; fixed_injection: boolean; allowed_tools: string[];
}) => request<DailyToolPackage>(
  `/daily/personas/${encodeURIComponent(personaId)}/tool-packages/${encodeURIComponent(packageId)}`,
  { method: "PUT", body: JSON.stringify(input) },
);

export const deleteDailyToolPackage = (packageId: string) =>
  request<{ deleted: boolean; package_id: string }>(
    `/daily/tool-packages/${encodeURIComponent(packageId)}`, { method: "DELETE" },
  );

/** 打开面板只读缓存；要更新远端目录必须显式触发这次调用。 */
export const refreshDailyToolPackage = (packageId: string) =>
  request<DailyToolPackage & { catalog_changed: boolean; grants_carried: number }>(
    `/daily/tool-packages/${encodeURIComponent(packageId)}/refresh`, { method: "POST" },
  );

// ── 元信息 ──────────────────────────────────────────────
export const getMeta = () => request<Meta>("/meta");

// ── 项目 ────────────────────────────────────────────────
export const listProjects = () =>
  request<{ projects: Project[] }>("/projects").then((r) => r.projects);

export const createProject = (name: string, goal: string) =>
  request<Project>("/projects", {
    method: "POST",
    body: JSON.stringify({ name, goal }),
  });

// ── 任务 ────────────────────────────────────────────────
export const listTasks = (projectId: string) =>
  request<{ tasks: Task[] }>(`/projects/${projectId}/tasks`).then((r) => r.tasks);

export const createTask = (projectId: string, title: string, goal: string) =>
  request<Task>(`/projects/${projectId}/tasks`, {
    method: "POST",
    body: JSON.stringify({ title, goal }),
  });

export const getTask = (taskId: string) => request<TaskDetail>(`/tasks/${taskId}`);

export const listMessages = (taskId: string) =>
  request<{ messages: Message[] }>(`/tasks/${taskId}/messages`).then((r) => r.messages);

export const sendMessage = (
  taskId: string,
  content: string,
  dailyAckAuthorizationId?: string,
) =>
  request<Message>(`/tasks/${taskId}/messages`, {
    method: "POST",
    body: JSON.stringify({
      content,
      role: "user",
      daily_ack_authorization_id: dailyAckAuthorizationId ?? null,
    }),
  });

/**
 * 让模型就当前讨论回一句，并写成一条 assistant 消息。
 *
 * 必须先调 `sendMessage` 存下用户那句：这里读的是**已落库**的讨论，
 * 回复的是"你刚发的那条"。分成两步是刻意的——模型慢不该把用户的话卡住。
 *
 * 失败语义：503 未配置模型；502 超时/连不上/空回复；409 上一条已经是助手回复
 * （双击或重放会走到这里）。**任何一种失败，用户那条消息都还在。**
 */
export const requestTaskReply = (taskId: string, messageLimit = 20) =>
  request<{ message: Message; model: string; input: { message_count: number } }>(
    `/tasks/${taskId}/discussion`,
    { method: "POST", body: JSON.stringify({ message_limit: messageLimit }) },
  );

export const acceptTask = (taskId: string) =>
  request<Task>(`/tasks/${taskId}/accept`, { method: "POST" });

export const cancelJob = (taskId: string, jobId: string) =>
  request<unknown>(`/tasks/${taskId}/jobs/${jobId}/cancel`, { method: "POST" });

// ── 提案与授权 ──────────────────────────────────────────
export interface ProposalInput {
  goal: string;
  scope: string;
  command_argv: string[];
  capabilities: string[];
  done_criteria: string;
  risk_notes: string;
}

export const createProposal = (taskId: string, input: ProposalInput) =>
  request<Proposal>(`/tasks/${taskId}/proposals`, {
    method: "POST",
    body: JSON.stringify(input),
  });

/**
 * 让模型起草一份提案，返回**可编辑的表单数据**。
 *
 * 这个调用是只读的：服务端不会因为它创建提案、授权或作业。拿到之后必须
 * 由用户点「提交提案」才会走 `createProposal`，那一步才产生 pending 提案。
 *
 * 失败语义（要分开提示，别都当成网络错误）：
 * - 503 起草模型没配置；
 * - 502 模型超时、连不上、输出不合规；
 * - 409 任务已结束或有进行中作业。
 */
export interface ProposalDraftResult {
  draft: ProposalInput;
  model: string;
  input: { task_id: string; message_count: number; message_limit: number };
  notes: string[];
}

export const draftProposal = (taskId: string, messageLimit = 20) =>
  request<ProposalDraftResult>(
    `/tasks/${encodeURIComponent(taskId)}/proposal-drafts`,
    { method: "POST", body: JSON.stringify({ message_limit: messageLimit }) },
  );

export const confirmProposal = (proposalId: string) =>
  request<{ proposal: Proposal; authorization: Authorization }>(
    `/proposals/${proposalId}/confirm`,
    { method: "POST" },
  );

export const grantDefaultConsent = (proposalId: string) =>
  request<{
    authorization: Authorization;
    covered_capabilities: string[];
    excluded_high_risk: string[];
    note: string;
  }>(`/proposals/${proposalId}/default-consent`, { method: "POST" });

export const revokeAuthorization = (authorizationId: string) =>
  request<Authorization>(`/authorizations/${authorizationId}`, { method: "DELETE" });

// ── 事件 ────────────────────────────────────────────────
export const listEvents = (taskId: string, after = 0, limit = 200) =>
  request<{ events: EventItem[]; next_cursor: number; has_more: boolean }>(
    `/events?task_id=${encodeURIComponent(taskId)}&after=${after}&limit=${limit}`,
  );

export async function streamTaskEvents(
  taskId: string,
  after: number,
  signal: AbortSignal,
  onEvent: (seq: number) => void,
): Promise<void> {
  const headers = new Headers();
  if (getApiToken()) headers.set("Authorization", `Bearer ${getApiToken()}`);
  const response = await fetch(
    `${BASE}/events/stream?task_id=${encodeURIComponent(taskId)}&after=${after}`,
    { headers, signal },
  );
  if (!response.ok) await throwApiError(response);
  if (!response.body) return;
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  try {
    while (true) {
      const { value, done } = await reader.read();
      buffer += decoder.decode(value, { stream: !done });
      const blocks = buffer.split("\n\n");
      buffer = blocks.pop() ?? "";
      for (const block of blocks) {
        const idLine = block.split("\n").find((line) => line.startsWith("id:"));
        const seq = Number(idLine?.slice(3).trim());
        if (Number.isFinite(seq) && seq > 0) onEvent(seq);
      }
      if (done) break;
    }
  } finally { reader.releaseLock(); }
}

// ── 产物 ────────────────────────────────────────────────
export const listTaskArtifacts = (taskId: string) =>
  request<{ artifacts: Artifact[] }>(`/tasks/${encodeURIComponent(taskId)}/artifacts`).then(
    (r) => r.artifacts,
  );

// ─────────────────── 起草模型配置（工作区，独立于日常区）───────────────────
export interface DrafterLayer {
  base_url: string;
  model: string;
  credential_configured: boolean;
}

export interface DrafterConfig {
  /** 界面里保存的那份（可能只有地址、还没选模型）。 */
  saved: { base_url: string; model: string; timeout_seconds: number; credential_configured: boolean };
  /** 环境变量那层，只报"有没有"，不回显密钥。 */
  env: DrafterLayer;
  /** 实际生效的那份；source 说明它来自界面、环境变量，还是根本没配齐。 */
  effective: DrafterLayer & {
    timeout_seconds: number;
    source: "file" | "env" | "none";
    key_source: "" | "file" | "env";
  };
}

export interface DrafterConfigInput {
  base_url: string;
  model: string;
  api_key: string;
  timeout_seconds: number;
  clear_credential: boolean;
}

export interface DrafterProbeResult {
  supported: boolean;
  latency_ms: number;
  finish_reason: string | null;
  tool_calls: string[];
  content_preview: string;
  model: string;
}

export const getDrafterConfig = () => request<DrafterConfig>("/drafter/config");

export const saveDrafterConfig = (body: DrafterConfigInput) =>
  request<DrafterConfig>("/drafter/config", { method: "PUT", body: JSON.stringify(body) });

export const clearDrafterConfig = () =>
  request<DrafterConfig>("/drafter/config", { method: "DELETE" });

export const listDrafterModels = () =>
  request<{ models: string[] }>("/drafter/available-models").then((r) => r.models);

/** 探测模型是否会返回 tool_calls。**不执行任何工具**，用已保存的配置。 */
export const probeDrafterTools = () =>
  request<DrafterProbeResult>("/drafter/probe", { method: "POST" });

/**
 * 上传一个文件。
 *
 * 这里**不能**走 `request()`：multipart 的 Content-Type 必须由浏览器带上
 * boundary，手写 `application/json` 会让后端解析失败。文件名只当名字用，
 * 存储路径由服务端生成。
 */
export async function uploadArtifact(
  projectId: string,
  taskId: string | null,
  file: File,
): Promise<Artifact> {
  const form = new FormData();
  form.append("file", file, file.name);
  if (taskId) form.append("task_id", taskId);

  const response = await fetch(
    `${BASE}/projects/${encodeURIComponent(projectId)}/artifacts`,
    { method: "POST", body: form, headers: getApiToken() ? { Authorization: `Bearer ${getApiToken()}` } : {} },
  );
  if (!response.ok) {
    await throwApiError(response);
  }
  return (await response.json()) as Artifact;
}

// ─────────────────────────────────────────────────────────────
// 主题材料池（只读）
//
// 这一步只到"判定试验"：材料登记、段落编号、小模型判定、只读查看。
// 还没有到期释放、没有覆盖检查、也没有摘要产出——面板上不出现任何写入口，
// 正是因为它现在能做的只有"看"。
// ─────────────────────────────────────────────────────────────

export type MaterialState = "pending" | "judging" | "judged" | "stalled";
export type MaterialJudgementKind = "assign" | "propose" | "defer" | "no_need" | "reject";
export type MaterialTopicStatus = "candidate" | "active" | "archived";

/** 判定模型配置情况。`configured: false` 是"暂停判定"，不是错误——T1 照常保存。 */
export interface MaterialJudgeState {
  configured: boolean;
  role: string;
  reason?: string;
  model?: string;
  max_input_tokens?: number | null;
}

export interface MaterialPoolOverview {
  persona_id: string;
  total: number;
  by_state: Partial<Record<MaterialState, number>>;
  with_unresolved: number;
  /** 其中"单独送出也装不下"的材料数。要人去调容量，不是等一等就会好。 */
  capacity_blocked: number;
  /** 已被新版替代 / 记忆不再活跃的材料数：留档，不参与判定，也不占待判名额。 */
  not_current: number;
  topics: Partial<Record<MaterialTopicStatus, number>>;
  age_buckets: { lt_1h: number; lt_24h: number; lt_7d: number; gte_7d: number };
  last_activity_at: string | null;
  judge: MaterialJudgeState;
  judge_enabled_setting: boolean;
}

export interface MaterialQueueItem {
  id: string;
  memory_id: string;
  revision_id: string;
  state: MaterialState;
  paragraph_count: number;
  unresolved_refs: number[];
  blocked_refs: number[];
  judge_attempts: number;
  judge_failures: number;
  last_error: string | null;
  registered_at: string;
}

export interface MaterialExcerpt {
  ref: number;
  text: string;
}

export interface MaterialJudgementItem {
  id: string;
  material_id: string;
  memory_id: string;
  memory_title: string;
  revision_id: string;
  topic_id: string | null;
  topic_name: string | null;
  topic_status: MaterialTopicStatus | null;
  judgement: MaterialJudgementKind;
  is_current: boolean;
  paragraph_refs: number[];
  excerpts: MaterialExcerpt[];
  reason: string;
  decided_by: string;
  material_state: MaterialState;
  paragraph_count: number;
  unresolved_refs: number[];
  blocked_refs: number[];
  judge_failures: number;
  last_error: string | null;
  created_at: string;
  last_checked_at: string;
}

export const getMaterialPool = (personaId: string) =>
  request<MaterialPoolOverview>(
    `/daily/personas/${encodeURIComponent(personaId)}/material-pool`,
  );

export const getMaterialPoolQueue = (personaId: string, limit = 20) =>
  request<{ total: number; items: MaterialQueueItem[] }>(
    `/daily/personas/${encodeURIComponent(personaId)}/material-pool/queue?limit=${limit}`,
  );

export const listMaterialPoolJudgements = (personaId: string, limit = 50, offset = 0) =>
  request<{ total: number; items: MaterialJudgementItem[] }>(
    `/daily/personas/${encodeURIComponent(personaId)}` +
      `/material-pool/judgements?limit=${limit}&offset=${offset}`,
  );

/**
 * 主题综合与到期。
 *
 * 契约只读：这里没有"建摘要""释放""改判"之类的写入口。本步的写入口只有
 * 后台循环与内部恢复函数，界面不提供。
 */
export interface TopicDigestModelState {
  configured: boolean;
  role: string;
  reason?: string;
  model?: string;
  max_input_tokens?: number | null;
}

export interface TopicDigestLastRun {
  status: string;
  reason: string | null;
  error: string | null;
  started_at: string;
  finished_at: string | null;
}

export interface TopicDigestCandidate {
  id: string;
  name: string;
  round_no: number;
  round_started_at: string;
  round_expires_at: string;
  /** 本轮还有多少份材料值得送综合（已排除换版/改判/已终态处理）。 */
  pending_materials: number;
  /** 本轮一共收过多少份材料。两个数不一样时，差额是"已处理"或"已失效"。 */
  total_materials: number;
  decline_count: number;
  last_declined_at: string | null;
  /** 非空表示暂停在这里等人工处理：调用次数用尽、容量装不下、产物待处理。 */
  blocked_reason: string | null;
  blocked_at: string | null;
  days_pending: number;
  last_run: TopicDigestLastRun | null;
  threshold: { min_materials: number; min_paragraphs: number };
}

export interface TopicDigestActive {
  id: string;
  name: string;
  promoted_at: string | null;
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
  candidates: TopicDigestCandidate[];
  active: TopicDigestActive[];
  digest: TopicDigestModelState;
  digest_enabled_setting: boolean;
  /** 后台进程心跳：跟 digest_enabled_setting 是两件事。 */
  worker: WorkerHeartbeatState;
  candidate_ttl_days: number;
}

export interface TopicDigestSource {
  material_id: string;
  memory_id: string;
  memory_title: string;
  /** 摘要依据的那一版 T1。经 daily_memory_sources 可追到 T0 原话。 */
  material_revision_id: string;
  judgement_id: string;
  /** 发布时冻结的引用段号：之后补判/改判不会改写它。 */
  cited_paragraphs: number[];
  paragraph_count: number;
  conversation_id: string | null;
}

export interface TopicDigestDetail {
  topic: { id: string; name: string; status: string; promoted_at: string | null };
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
}

export const getTopicDigests = (personaId: string) =>
  request<TopicDigestsOverview>(
    `/daily/personas/${encodeURIComponent(personaId)}/topics`,
  );

export const getTopicDigest = (personaId: string, topicId: string) =>
  request<TopicDigestDetail>(
    `/daily/personas/${encodeURIComponent(personaId)}/topics/${encodeURIComponent(topicId)}/digest`,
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

export const stopDailyTurn = (conversationId: string) =>
  request<{ stop_requested: boolean }>(`/daily/conversations/${encodeURIComponent(conversationId)}/stop`, { method: "POST" });

export interface DatabaseMaintenance {
  wal_bytes: number;
  checkpoint_mode: string;
  idle_interval_seconds: number;
}

export const getDatabaseMaintenance = () => request<DatabaseMaintenance>("/maintenance");

// Chat streams are presentation records, never extra chat messages.
export interface ChatSegment { model_request_id: string; text: string; phase: string }
export interface ChatTool { call_id: string; name: string; status: string }
export interface ChatStreamState {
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
  skip = false, assetIds: string[] = []) => request<ChatStreamState>(
    `/daily/conversations/${encodeURIComponent(conversationId)}/turns/start`,
    { method: "POST", body: JSON.stringify({ content, idempotency_key: key,
      skip_distillation_check: skip, asset_ids: assetIds }) });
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

export interface ChatGPTAccount {
  id: string; email: string; label: string; plan_enabled: boolean; connected: boolean; needs_reconnect: boolean;
}
export const listChatGPTAccounts = () => request<{ accounts: ChatGPTAccount[] }>("/daily/chatgpt/accounts").then(r => r.accounts);
export const listChatGPTModels = (accountId: string, signal?: AbortSignal) => request<{ models: { id: string; name: string }[] }>(`/daily/chatgpt/accounts/${encodeURIComponent(accountId)}/models`, { signal }).then(r => r.models);
export const disconnectChatGPT = (accountId: string) => request<{ disconnected: boolean; revocation_confirmed: boolean }>(`/daily/chatgpt/accounts/${encodeURIComponent(accountId)}`, { method: "DELETE" });
export const checkChatGPT = (account_id: string, model: string) => request<{ completed: boolean; message: string }>("/daily/chatgpt/check", { method: "POST", body: JSON.stringify({ account_id, model }) });
export async function downloadChatGPTConnector(): Promise<void> {
  const token = getApiToken();
  const response = await fetch(BASE + "/daily/chatgpt/connector", { headers: token ? { Authorization: `Bearer ${token}` } : {} });
  if (!response.ok) await throwApiError(response);
  const url = URL.createObjectURL(await response.blob());
  const anchor = document.createElement("a");
  anchor.href = url; anchor.download = "aevora-chatgpt-connector.zip"; anchor.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export type ChatGPTLogin = {
  id: string; state: "waiting" | "authorizing" | "receiving" | "connected" | "cancelled" | "expired" | "failed";
  expires_at: number; message: string; account_id?: string; launch_uri?: string;
};
export const startChatGPTLogin = (account_id?: string) => request<ChatGPTLogin>("/daily/chatgpt/login", {
  method: "POST", body: JSON.stringify({ origin: window.location.origin, account_id }),
});
export const getChatGPTLogin = (id: string, signal?: AbortSignal) => request<ChatGPTLogin>(`/daily/chatgpt/login/${encodeURIComponent(id)}`, { signal });
export const cancelChatGPTLogin = (id: string) => request<ChatGPTLogin>(`/daily/chatgpt/login/${encodeURIComponent(id)}`, { method: "DELETE" });
export async function downloadChatGPTLogin(id: string): Promise<void> {
  const token = getApiToken();
  const response = await fetch(BASE + `/daily/chatgpt/login/${encodeURIComponent(id)}/windows`, { headers: token ? { Authorization: `Bearer ${token}` } : {} });
  if (!response.ok) await throwApiError(response);
  const url = URL.createObjectURL(await response.blob());
  const anchor = document.createElement("a");
  anchor.href = url; anchor.download = "Aevora-ChatGPT-Login.exe"; anchor.click();
  setTimeout(() => URL.revokeObjectURL(url), 60000);
}

// Memory browser uses the same authenticated client as the existing panels.
export type MemoryKind = "batch" | "memory" | "card" | "material" | "topic" | "cognition" | "core" | "run" | "user" | "assistant";
export interface MemoryLink { kind: MemoryKind; id: string; title: string; relation?: string; revision_id?: string | null; expected_sha256?: string }
export interface MemoryItem extends MemoryLink { status: string; created_at: string }
export interface MemoryRevision { id: string; title: string; revision_no: number; state: string; created_at: string }
export interface MemoryHistory { items: MemoryRevision[]; has_more: boolean }
export interface MemoryDetail extends MemoryLink {
  status: string; body: string; edit_body: string; body_limit?: number; editable: boolean; revision_no?: number; revision_state?: string;
  conversation_id?: string; notes: string[]; links: MemoryLink[]; link_total?: number; links_has_more?: boolean;
  records: {title: string; text: string}[]; records_truncated?: boolean; history: MemoryHistory;
}
const memoryPath = (persona: string) => `/daily/personas/${encodeURIComponent(persona)}/memory-center`;
export const getMemoryOverview = (persona: string, signal: AbortSignal) => request<{counts: Record<string, number>}>(memoryPath(persona), {signal});
export const listMemoryItems = (persona: string, kind: MemoryKind, offset: number, q: string, conversation: string, signal: AbortSignal, filters: {status:string;since:string;until:string}) =>
  request<{items: MemoryItem[]; total: number; has_more: boolean}>(`${memoryPath(persona)}/items/${kind}?${new URLSearchParams({offset: String(offset), q, ...filters, ...(conversation ? {conversation} : {})})}`, {signal});
export const getMemoryDetail = (persona: string, item: MemoryLink, signal: AbortSignal, linkOffset = 0) =>
  request<MemoryDetail>(`${memoryPath(persona)}/items/${item.kind}/${encodeURIComponent(item.id)}?${new URLSearchParams({link_offset: String(linkOffset), ...(item.revision_id ? {revision: item.revision_id} : {}), ...(item.expected_sha256 ? {expected_sha256: item.expected_sha256} : {})})}`, {signal});
export const getMemoryHistory = (persona: string, item: MemoryLink, offset: number, signal: AbortSignal) =>
  request<MemoryHistory>(`${memoryPath(persona)}/items/${item.kind}/${encodeURIComponent(item.id)}/revisions?offset=${offset}`, {signal});
export const correctMemoryText = (persona: string, item: MemoryLink, body: {title: string; body: string; expected_revision_id: string; idempotency_key: string}) =>
  request<{id: string; revision_id: string}>(`${memoryPath(persona)}/items/${item.kind}/${encodeURIComponent(item.id)}/revisions`, {method: "POST", body: JSON.stringify(body)});

export interface MemoryPrompt {
  key: string; label: string; role: string; group: string; description: string; availability: string;
  body: string; revision: string; saved_at: string | null; fixed: string; max_body_chars: number;
  previous: {body: string; revision: string; saved_at: string} | null;
}
export const getMemoryPrompts = (signal?: AbortSignal) => request<{items: MemoryPrompt[]}>("/daily/memory-prompts", {signal});
export const saveMemoryPrompt = (key: string, body: {body: string; expected_revision: string; request_id: string}) =>
  request<MemoryPrompt>(`/daily/memory-prompts/${encodeURIComponent(key)}`, {method:"PUT", body:JSON.stringify(body)});
export const rollbackMemoryPrompt = (key: string, body: {expected_revision: string; request_id: string}) =>
  request<MemoryPrompt>(`/daily/memory-prompts/${encodeURIComponent(key)}/rollback`, {method:"POST", body:JSON.stringify(body)});

export type StarcoreCategory = "action" | "reply" | "recovered";
export type StarcoreNotice = {
  id:number; category:StarcoreCategory; kind:string; title:string; body:string;
  persona_id:string|null; persona_name:string|null; conversation_id:string|null; conversation_name:string|null;
  source_kind:string; source_id:string; message_id:string|null;
  created_at:string; updated_at:string; read_at:string|null; resolved_at:string|null; target:string|null;
};
export type StarcoreCounts = Record<StarcoreCategory,{total:number;unread:number}>;
export const getStarcoreCounts = (signal?:AbortSignal) => request<StarcoreCounts>("/starcore/counts",{signal});
export const getStarcoreNotices = (category:StarcoreCategory,before?:number,signal?:AbortSignal) => request<{items:StarcoreNotice[];next_before:number|null}>(`/starcore/notifications?${new URLSearchParams({category,...(before?{before:String(before)}:{})})}`,{signal});
export const readStarcoreNotices = (ids:number[]) => request<{ok:boolean}>("/starcore/read",{method:"POST",body:JSON.stringify({ids})});
export const seeAssistantReplies = (conversation:string,message_ids:string[],signal?:AbortSignal) => request<{ok:boolean}>(`/starcore/conversations/${encodeURIComponent(conversation)}/seen`,{method:"POST",body:JSON.stringify({message_ids}),signal});
