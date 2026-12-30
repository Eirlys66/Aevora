/** Daily personas, worldbook and domains. */
import { request } from "./client";

export interface DailyPersona {
  id: string;
  label: string;
  ai_persona: string;
  user_persona: string;
  core_revision: number;
  status: string;
  activity_enabled?: boolean;
  chat_model_role?: "assistant_primary" | "assistant_secondary";
  created_at: string;
  updated_at: string;
}

export type WorldbookMode = "active" | "on_demand" | "disabled";

export interface DailyPersonaCore {
  id: string;
  label: string;
  ai_persona: string;
  user_persona: string;
  core_revision: number;
  status: string;
  created_at: string;
  updated_at: string;
}

export interface WorldbookBlockSummary {
  id: string;
  persona_id: string;
  title: string;
  preview: string;
  char_count: number;
  mode: WorldbookMode;
  sort_order: number;
  revision: number;
  can_move_up: boolean;
  can_move_down: boolean;
  created_at: string;
  updated_at: string;
}

export interface WorldbookBlockDetail {
  id: string;
  persona_id: string;
  title: string;
  content: string;
  char_count: number;
  mode: WorldbookMode;
  sort_order: number;
  revision: number;
  created_at: string;
  updated_at: string;
}

export interface WorldbookBlockListResponse {
  blocks: WorldbookBlockSummary[];
  total: number;
  total_all: number;
  active_count: number;
  on_demand_count: number;
  disabled_count: number;
  offset: number;
  limit: number;
  has_more: boolean;
  next_offset: number;
}

/** 域分类：含 7 个内置系统域（system_key）与用户自由新建的自定义域。 */
export interface DailyDomain {
  id: string;
  system_key?: string | null;
  conflict_rule?: string | null;
  name: string;
  scope: string | null;
  aliases: string[];
  status: string;
  origin: "model" | "human";
  /** 「其他」：现有分类都不合适时的兜底桶，界面要单独提示。 */
  is_fallback: boolean;
  last_used_at: string | null;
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

export const updateDailyPersona = (id: string, body: Partial<DailyPersona> & { expected_revision?: number }) =>
  request<DailyPersona>(`/daily/personas/${encodeURIComponent(id)}`, {
    method: "PATCH", body: JSON.stringify(body),
  });

export const getDailyPersonaCore = (personaId: string) =>
  request<DailyPersonaCore>(`/daily/personas/${encodeURIComponent(personaId)}/core`);

export const updateDailyPersonaCore = (
  personaId: string,
  body: { label?: string; ai_persona?: string; user_persona?: string; expected_revision: number },
) =>
  request<DailyPersonaCore>(`/daily/personas/${encodeURIComponent(personaId)}/core`, {
    method: "PATCH", body: JSON.stringify(body),
  });

export const listWorldbookBlocks = (
  personaId: string,
  params?: { mode?: WorldbookMode; offset?: number; limit?: number },
) => {
  const qs = new URLSearchParams();
  if (params?.mode) qs.set("mode", params.mode);
  if (params?.offset !== undefined) qs.set("offset", String(params.offset));
  if (params?.limit !== undefined) qs.set("limit", String(params.limit));
  const query = qs.toString() ? `?${qs.toString()}` : "";
  return request<WorldbookBlockListResponse>(
    `/daily/personas/${encodeURIComponent(personaId)}/worldbook-blocks${query}`,
  );
};

export const createWorldbookBlock = (
  personaId: string,
  body: { title: string; content: string; mode: WorldbookMode; idempotency_key?: string },
) =>
  request<WorldbookBlockDetail>(`/daily/personas/${encodeURIComponent(personaId)}/worldbook-blocks`, {
    method: "POST", body: JSON.stringify(body),
  });

export const getWorldbookBlock = (personaId: string, blockId: string) =>
  request<WorldbookBlockDetail>(
    `/daily/personas/${encodeURIComponent(personaId)}/worldbook-blocks/${encodeURIComponent(blockId)}`,
  );

export const updateWorldbookBlock = (
  personaId: string,
  blockId: string,
  body: { title?: string; content?: string; mode?: WorldbookMode; expected_revision: number },
) =>
  request<WorldbookBlockDetail>(
    `/daily/personas/${encodeURIComponent(personaId)}/worldbook-blocks/${encodeURIComponent(blockId)}`,
    { method: "PATCH", body: JSON.stringify(body) },
  );

export const moveWorldbookBlock = (
  personaId: string,
  blockId: string,
  body: { direction: "up" | "down"; expected_revision: number },
) =>
  request<{ moved: boolean; items: WorldbookBlockDetail[] }>(
    `/daily/personas/${encodeURIComponent(personaId)}/worldbook-blocks/${encodeURIComponent(blockId)}/move`,
    { method: "POST", body: JSON.stringify(body) },
  );

export const deleteWorldbookBlock = (personaId: string, blockId: string, expectedRevision: number) =>
  request<void>(
    `/daily/personas/${encodeURIComponent(personaId)}/worldbook-blocks/${encodeURIComponent(blockId)}?expected_revision=${expectedRevision}`,
    { method: "DELETE" },
  );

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

export const setDailyPersonaChatModelRole = (
  personaId: string,
  chatModelRole: "assistant_primary" | "assistant_secondary",
) =>
  request<{ persona_id: string; chat_model_role: "assistant_primary" | "assistant_secondary" }>(
    `/daily/personas/${encodeURIComponent(personaId)}/chat-model-role`,
    { method: "PUT", body: JSON.stringify({ chat_model_role: chatModelRole }) },
  );

export const setPersonaActivity = (id: string, enabled: boolean) =>
  request<{ persona_id: string; activity_enabled: boolean }>(
    `/daily/personas/${encodeURIComponent(id)}/activity`,
    { method: "PUT", body: JSON.stringify({ enabled }) },
  );
