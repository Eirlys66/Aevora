/** Daily model, search, subscription login and tool package settings. */
import { BASE, getApiToken, request, throwApiError } from "./client";

export interface ModelConnectionChoice {
  temperature?: number | null;
  reasoning_effort?: string | null; background_reasoning_effort?: string | null;
  base_url?: string | null; model?: string | null; account_id?: string | null;
  max_input_tokens?: number | null; hard_input_tokens?: number | null; model_context_tokens?: number | null;
  credential_configured?: boolean;
}

export interface DailyModelProfile {
  temperature?: number | null;
  reasoning_effort?: string; background_reasoning_effort?:string; reasoning_options?: string[];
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
  /** 精排协议（仅 reranker）：chat = 聊天模型打分，api = 专用 rerank 接口。 */
  protocol?: "chat" | "api" | null;
  /** 精排阈值（0–1）：两种协议尺度不同，各自校准。 */
  threshold?: number | null;
}

export interface DailyModelPreset {
  id: string;
  label: string;
  base_url: string;
  key_hint: string;
  updated_at: string;
}

export const listModelProfiles = () =>
  request<{ profiles: DailyModelProfile[]; roles: Record<string, string>; presets?: DailyModelPreset[] }>("/daily/model-profiles");

export const deleteModelPreset = (presetId: string) =>
  request<{ deleted: string; presets: DailyModelPreset[] }>(`/daily/model-api-presets/${encodeURIComponent(presetId)}`, {
    method: "DELETE",
  });

export const getReasoningOptions = (model: string, provider: string, signal?: AbortSignal) => request<{options:string[]}>(`/daily/model-reasoning-options?${new URLSearchParams({model,provider})}`,{signal});

export const saveModelProfile = (role: string, body: {
  temperature?: number | null;
  reasoning_effort?: string; background_reasoning_effort?:string;
  provider: string; base_url: string; model: string; api_key?: string; preset_id?: string; clear_credential?: boolean;
  account_id?: string; model_context_tokens?: number | null;
  max_input_tokens?: number | null;
  hard_input_tokens?: number | null;
}) => request<DailyModelProfile>(`/daily/model-profiles/${encodeURIComponent(role)}`, {
  method: "PUT", body: JSON.stringify(body),
});

/** 搜索 API 不是聊天角色：没有模型名，也没有容量字段。 */
export interface SearchApiSettings {
  mode: "deepseek" | "alternative" | "hybrid";
  source: "tavily" | "searxng";
  tavily_configured: boolean;
  searxng_url: string;
  can_fetch: boolean;
  configured: boolean;
  base_url: string;
  credential_configured: boolean;
  count: number;
  default_base_url: string;
  default_count: number;
}

export const getSearchApi = () => request<SearchApiSettings>("/daily/search-api");

export const saveSearchApi = (body: {
  mode?: SearchApiSettings["mode"]; source?: SearchApiSettings["source"];
  tavily_key?: string; clear_tavily?: boolean; searxng_url?: string;
  base_url?: string; api_key?: string; clear_credential?: boolean; count?: number;
}) => request<SearchApiSettings>("/daily/search-api", {
  method: "PUT", body: JSON.stringify(body),
});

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
  on_demand?: boolean;
  status?: string;
  catalog_revision?: number;
  restricted_tools?: DailyToolPackageRestriction[];
  validation_warnings?: DailyToolPackageRestriction[];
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
  enabled: boolean; fixed_injection: boolean; on_demand?: boolean; allowed_tools: string[];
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
