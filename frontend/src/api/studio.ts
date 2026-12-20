/** Persona Studio & Private Gallery API client (A4). */
import { request } from "./client";

export interface StudioVersion {
  id: string;
  creation_id: string;
  persona_id: string;
  version_no: number;
  source_kind: "self" | "codex" | "rollback";
  snapshot_rel_path: string;
  entry_path: string;
  content_sha256: string;
  file_count: number;
  total_bytes: number;
  check_status: "pending" | "passed" | "failed";
  review_status: "unreviewed" | "accepted" | "rework" | "deferred";
  review_note: string;
  reviewed_at: string | null;
  created_at: string;
}

export interface StudioCreation {
  id: string;
  persona_id: string;
  title: string;
  summary: string;
  kind: string;
  lifecycle_status: "active" | "paused" | "archived";
  delegation_status: string;
  entry_path: string;
  cover_path: string;
  workspace_rel_path: string;
  latest_version_id: string | null;
  published_version_id: string | null;
  published_at: string | null;
  session_id: string | null;
  created_at: string;
  updated_at: string;
  archived_at: string | null;
  versions?: StudioVersion[];
  rework_streak?: number;
  rework_warning?: string | null;
}

export interface GalleryItem {
  id: string;
  persona_id: string;
  persona_label: string;
  title: string;
  summary: string;
  kind: string;
  published_version_id: string;
  published_version_no: number;
  published_sha256: string;
  published_entry_path: string;
  published_at: string | null;
  updated_at: string;
  cover_url: string | null;
}

export interface ViewTicket {
  ticket: string;
  creation_id: string;
  version_id: string;
  content_sha256: string;
  entry_path: string;
  expires_at: number;
  url: string;
}

export function listStudioCreations(personaId?: string): Promise<{ creations: StudioCreation[]; total: number }> {
  const q = personaId ? `?persona_id=${encodeURIComponent(personaId)}` : "";
  return request(`/studio/creations${q}`);
}

export function getStudioCreation(creationId: string): Promise<StudioCreation> {
  return request(`/studio/creations/${encodeURIComponent(creationId)}`);
}

export function listStudioFiles(creationId: string): Promise<{
  creation_id: string;
  workspace_rel_path: string;
  content_sha256: string;
  file_count: number;
  total_bytes: number;
  files: { path: string; size: number }[];
}> {
  return request(`/studio/creations/${encodeURIComponent(creationId)}/files`);
}

export function readStudioFile(creationId: string, path: string): Promise<{
  path: string;
  size: number;
  encoding: string;
  content: string;
}> {
  return request(`/studio/creations/${encodeURIComponent(creationId)}/file?path=${encodeURIComponent(path)}`);
}

export function previewStudioCreation(creationId: string, versionId?: string): Promise<{
  creation_id: string;
  version_id: string;
  check_status: "passed" | "failed";
  errors: string[];
  warnings: string[];
}> {
  return request(`/studio/creations/${encodeURIComponent(creationId)}/preview`, {
    method: "POST",
    body: JSON.stringify(versionId ? { version_id: versionId } : {}),
  });
}

export function setStudioVisibility(
  creationId: string,
  action: "publish" | "unpublish" | "rollback",
  options?: { version_id?: string; reason?: string; actor?: "owner" | "persona" },
): Promise<StudioCreation> {
  return request(`/studio/creations/${encodeURIComponent(creationId)}/visibility`, {
    method: "POST",
    body: JSON.stringify({ action, actor: options?.actor ?? "owner", version_id: options?.version_id, reason: options?.reason ?? "" }),
  });
}

export function listStudioGallery(params?: { persona_id?: string; kind?: string; sort?: string }): Promise<{ items: GalleryItem[]; total: number }> {
  const sp = new URLSearchParams();
  if (params?.persona_id && params.persona_id !== "all") sp.set("persona_id", params.persona_id);
  if (params?.kind && params.kind !== "all") sp.set("kind", params.kind);
  if (params?.sort) sp.set("sort", params.sort);
  const qs = sp.toString();
  return request(`/studio/gallery${qs ? `?${qs}` : ""}`);
}

export function issueGalleryViewTicket(creationId: string): Promise<ViewTicket> {
  return request(`/studio/gallery/${encodeURIComponent(creationId)}/view-ticket`, { method: "POST" });
}

export function issueVersionViewTicket(creationId: string, versionId: string): Promise<ViewTicket> {
  return request(
    `/studio/creations/${encodeURIComponent(creationId)}/versions/${encodeURIComponent(versionId)}/view-ticket`,
    { method: "POST" },
  );
}

export interface StudioCodexEvent {
  seq: number;
  type: string;
  at: string;
  data: Record<string, unknown>;
}

export interface StudioCodexTurn {
  id: string;
  seq: number;
  request_id: string;
  actor: string;
  mode: "discuss" | "edit" | "system";
  prompt_text: string;
  reply_text: string;
  status: string;
  codex_thread_id: string | null;
  codex_model?: string | null;
  codex_reasoning_effort?: string | null;
  actual_codex_model?: string | null;
  actual_codex_reasoning_effort?: string | null;
  config_verification?: "verified" | "mismatch" | "user_specified" | "unrecorded";
  config_mismatch_detail?: string | null;
  result_version_id: string | null;
  error_message: string;
  events: StudioCodexEvent[];
  created_at: string;
  finished_at: string | null;
}

export interface StudioCodexChat {
  creation_id: string;
  session_id: string | null;
  active_thread_id: string | null;
  thread_generation: number;
  delegation_status?: string;
  has_handoff: boolean;
  threads: { id: string; generation: number; codex_thread_id: string; status: string; handoff_reason: string; created_at: string }[];
  turns: StudioCodexTurn[];
  total: number;
  has_older?: boolean;
  oldest_seq?: number | null;
  newest_seq?: number | null;
  page_mode?: string;
}

export interface StudioCodexChatOptions {
  q?: string;
  limit?: number;
  before_seq?: number;
  after_turn_seq?: number;
  page_mode?: "latest" | "asc";
}

export function readStudioCodexChat(
  creationId: string,
  queryOrOpts: string | StudioCodexChatOptions = "",
): Promise<StudioCodexChat> {
  const opts: StudioCodexChatOptions =
    typeof queryOrOpts === "string" ? { q: queryOrOpts } : (queryOrOpts || {});
  const sp = new URLSearchParams();
  if (opts.q && opts.q.trim()) sp.set("q", opts.q.trim());
  if (opts.limit) sp.set("limit", String(opts.limit));
  if (opts.before_seq) sp.set("before_seq", String(opts.before_seq));
  if (opts.after_turn_seq !== undefined) sp.set("after_turn_seq", String(opts.after_turn_seq));
  if (opts.page_mode) sp.set("page_mode", opts.page_mode);
  const qs = sp.toString() ? `?${sp.toString()}` : "";
  return request(`/studio/creations/${encodeURIComponent(creationId)}/codex/chat${qs}`);
}

export function interruptStudioCodex(
  creationId: string,
  opts?: { personaId?: string; turnId?: string },
): Promise<{ interrupted: boolean; turn_id: string | null; reason?: string }> {
  const payload: Record<string, unknown> = { actor: "owner" };
  if (opts?.personaId) payload.persona_id = opts.personaId;
  if (opts?.turnId) payload.turn_id = opts.turnId;
  return request(`/studio/creations/${encodeURIComponent(creationId)}/codex/interrupt`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export interface StudioRunningTask {
  turn_id: string;
  creation_id: string;
  creation_title: string;
  status: string;
  mode: string;
  created_at: string;
}

export interface PersonaStudioControls {
  persona_id: string;
  enabled: boolean;
  disabled_reason: "user_paused" | "auto_failure_guard" | null;
  disabled_at: string | null;
  disabled_detail: string;
  daily_limit: number;
  daily_used: number;
  daily_remaining: number;
  quota_summary: string;
  reset_at: string;
  consecutive_failures: number;
  failure_rounds_today: number;
  locked: boolean;
  locked_until: string | null;
  codex_model: string | null;
  codex_reasoning_effort: string | null;
  codex_config_valid: boolean;
  codex_config_verified?: boolean;
  codex_config_issue: string | null;
  codex_config_message: string | null;
  codex_host_enabled: boolean;
  codex_host_ready: boolean;
  codex_host_issues: string[];
  can_delegate: boolean;
  block_reason: string | null;
  block_message: string | null;
  running_task_count: number;
  running_tasks: StudioRunningTask[];
  pending_delivery_count: number;
}

export function getPersonaStudioControls(personaId: string): Promise<PersonaStudioControls> {
  return request(`/studio/personas/${encodeURIComponent(personaId)}/controls`);
}

export interface StudioCodexCatalogModel {
  id: string;
  name: string;
  reasoning_efforts: string[];
}

export interface StudioCodexCatalog {
  available: boolean;
  models: StudioCodexCatalogModel[];
  error: string;
}

export function getStudioCodexCatalog(refresh = false): Promise<StudioCodexCatalog> {
  const qs = refresh ? "?refresh=true" : "";
  return request(`/studio/codex/catalog${qs}`);
}

export function updatePersonaStudioControls(
  personaId: string,
  body: {
    enabled?: boolean;
    daily_delegation_limit?: number;
    codex_model?: string | null;
    codex_reasoning_effort?: string | null;
  },
): Promise<PersonaStudioControls> {
  return request(`/studio/personas/${encodeURIComponent(personaId)}/controls`, {
    method: "PATCH",
    body: JSON.stringify(body),
  });
}

export interface StudioShareCardInfo {
  id: string;
  available: boolean;
  reason?: string;
  persona_id?: string;
  persona_label?: string;
  title?: string;
  summary?: string;
  kind?: string;
  published_version_no?: number;
  updated_at?: string;
}

export function getStudioShareCard(creationId: string): Promise<StudioShareCardInfo> {
  return request(`/studio/cards/${encodeURIComponent(creationId)}`);
}
