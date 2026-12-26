/** Tool experience management API client (personal/shared scopes, revisions, review & evidence). */
import { request } from "./client";

export interface ToolExperienceEvidenceSummary {
  execution_id: string;
  tool_name: string;
  status: string;
  error_code?: string | null;
  created_at: string;
}

export interface ToolExperienceItem {
  id: string;
  package_id: string;
  tool_id?: string | null;
  tool_name?: string | null;
  applies_sha256?: string | null;
  body: string;
  body_sha256: string;
  evidence_execution_id?: string | null;
  evidence_source: "execution_verified" | "execution_failed" | "user_correction" | "unverified";
  evidence_summary?: ToolExperienceEvidenceSummary | null;
  status: "draft" | "proposed" | "published" | "superseded" | "retired";
  is_stale: boolean;
  effective_status: string;
  scope: "personal" | "shared";
  persona_id?: string | null;
  author_kind: "user" | "ai" | "system";
  author_persona_id?: string | null;
  source_experience_id?: string | null;
  revision: number;
  has_previous: boolean;
  previous_body?: string | null;
  previous_revision?: number | null;
  previous_updated_at?: string | null;
  retired_reason?: string | null;
  reviewed_at?: string | null;
  reviewed_by?: string | null;
  created_at: string;
  updated_at: string;
}

export interface ToolExperienceTabCounts {
  personal: number;
  shared: number;
  proposed: number;
  inactive: number;
}

export interface ToolExperienceListResponse {
  experiences: ToolExperienceItem[];
  total: number;
  cursor: number;
  next_cursor?: number | null;
  has_more: boolean;
  counts?: ToolExperienceTabCounts;
}

export async function listToolExperiences(
  packageId: string,
  params?: {
    persona_id?: string;
    tool_name?: string;
    scope?: "personal" | "shared";
    status?: "active" | "proposed" | "retired" | "stale" | "inactive" | "all";
    query?: string;
    limit?: number;
    cursor?: number;
  },
  options?: { signal?: AbortSignal },
): Promise<ToolExperienceListResponse> {
  const qs = new URLSearchParams();
  if (params?.persona_id) qs.set("persona_id", params.persona_id);
  if (params?.tool_name) qs.set("tool_name", params.tool_name);
  if (params?.scope) qs.set("scope", params.scope);
  if (params?.status) qs.set("status", params.status);
  if (params?.query) qs.set("query", params.query);
  if (params?.limit) qs.set("limit", String(params.limit));
  if (params?.cursor) qs.set("cursor", String(params.cursor));
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  return request<ToolExperienceListResponse>(
    `/daily/tool-packages/${encodeURIComponent(packageId)}/experiences${suffix}`,
    options?.signal ? { signal: options.signal } : undefined,
  );
}

export async function createToolExperience(
  packageId: string,
  payload: {
    body: string;
    tool_key?: string | null;
    scope: "personal" | "shared";
    persona_id?: string | null;
    publish_now?: boolean;
  },
): Promise<ToolExperienceItem> {
  return request<ToolExperienceItem>(
    `/daily/tool-packages/${encodeURIComponent(packageId)}/experiences`,
    {
      method: "POST",
      body: JSON.stringify({
        body: payload.body,
        tool_key: payload.tool_key || null,
        author: "user",
        scope: payload.scope,
        persona_id: payload.scope === "personal" ? payload.persona_id || null : null,
        publish_now: payload.publish_now ?? true,
      }),
    },
  );
}

export async function getToolExperienceDetail(experienceId: string): Promise<ToolExperienceItem> {
  return request<ToolExperienceItem>(`/daily/tool-experiences/${encodeURIComponent(experienceId)}`);
}

export async function reviseToolExperience(
  experienceId: string,
  payload: { body: string; expected_revision: number },
): Promise<ToolExperienceItem> {
  return request<ToolExperienceItem>(`/daily/tool-experiences/${encodeURIComponent(experienceId)}`, {
    method: "PATCH",
    body: JSON.stringify(payload),
  });
}

export async function retireToolExperience(
  experienceId: string,
  payload: { expected_revision?: number; reason?: string },
): Promise<ToolExperienceItem> {
  return request<ToolExperienceItem>(`/daily/tool-experiences/${encodeURIComponent(experienceId)}/retire`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function restoreToolExperience(experienceId: string): Promise<ToolExperienceItem> {
  return request<ToolExperienceItem>(`/daily/tool-experiences/${encodeURIComponent(experienceId)}/restore`, {
    method: "POST",
  });
}

export async function rollbackToolExperience(
  experienceId: string,
  expectedRevision: number,
): Promise<ToolExperienceItem> {
  return request<ToolExperienceItem>(`/daily/tool-experiences/${encodeURIComponent(experienceId)}/rollback`, {
    method: "POST",
    body: JSON.stringify({ expected_revision: expectedRevision }),
  });
}

export async function publishSharedToolExperience(
  experienceId: string,
  payload: { body?: string; tool_key?: string | null; package_level?: boolean },
): Promise<ToolExperienceItem> {
  return request<ToolExperienceItem>(
    `/daily/tool-experiences/${encodeURIComponent(experienceId)}/publish-shared`,
    {
      method: "POST",
      body: JSON.stringify(payload),
    },
  );
}

export async function unshareToolExperience(
  experienceId: string,
  reason = "用户撤销共享",
): Promise<ToolExperienceItem> {
  return request<ToolExperienceItem>(
    `/daily/tool-experiences/${encodeURIComponent(experienceId)}/unshare`,
    {
      method: "POST",
      body: JSON.stringify({ reason }),
    },
  );
}

export async function reviewToolExperience(
  experienceId: string,
  payload: { publish: boolean; expected_sha256: string; actor?: string },
): Promise<ToolExperienceItem> {
  return request<ToolExperienceItem>(
    `/daily/tool-experiences/${encodeURIComponent(experienceId)}/review`,
    {
      method: "POST",
      body: JSON.stringify({ ...payload, actor: payload.actor ?? "owner" }),
    },
  );
}
