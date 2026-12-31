import { getApiToken, request, throwApiError } from "./client";
const tokenHeader = (): Record<string, string> => { const t = getApiToken(); return t ? { Authorization: `Bearer ${t}` } : {}; };

export type MemorialItemKind =
  | "favorite_quote"
  | "favorite_character"
  | "first_divergence"
  | "book_review"
  | "one_liner";

export interface ReadingCompletionSummary {
  joint_completed: boolean;
  joint_completed_at: string | null;
  first_joint_completed_at?: string | null;
  ever_joint_completed?: boolean;
  completed_rounds?: number[];
  current_round?: number;
  current_round_joint_completed?: boolean;
  user_completed_at: string | null;
  persona_completed_at: string | null;
  user_note: string;
  persona_note: string;
}

export interface ReadingCalendarDay {
  date: string;
  user_active_seconds: number;
  persona_chars: number;
  is_joint_day: boolean;
}

export interface PartnerPrivateNoteChapter {
  chapter_index: number;
  chapter_title: string;
  count: number;
}

export interface PartnerReadingTraces {
  space_id: string;
  book_id: string;
  book_title: string;
  persona_id: string;
  persona_label: string;
  round_number: number;
  highlight_count: number;
  shared_note_count: number;
  private_note_count: number;
  excerpt_count: number;
  private_note_chapters: PartnerPrivateNoteChapter[];
}

export interface ReadingStatsResponse {
  scope: { persona_id: string | null; space_id: string | null };
  human: { active_seconds_total: number; active_sessions: number; deep_read_chapters: number };
  persona: {
    deep_read_chars: number;
    deep_read_paragraphs: number;
    skimmed_count: number;
    deep_read_sessions: number;
    avg_latency_ms: number;
  };
  background_organize: { organized_records_count: number; counted_as_joint_reading: boolean };
  calendar_days: ReadingCalendarDay[];
  completed_books: Array<{
    space_id: string;
    book_id: string;
    title: string;
    author: string;
    joint_completed_at: string | null;
    is_first_joint_book: boolean;
  }>;
  partner_traces?: PartnerReadingTraces | null;
  book_traces?: PartnerReadingTraces[];
}

export interface ReadingMemorialBookItem extends ReadingCompletionSummary {
  space_id: string;
  book_id: string;
  persona_id: string;
  persona_label: string;
  title: string;
  author: string;
  has_cover: boolean;
  memorial_count: number;
  invitation_count: number;
  is_first_joint_book: boolean;
}

export interface ReadingMemorialEntry {
  id: string;
  space_id: string;
  book_id: string;
  persona_id: string | null;
  kind: MemorialItemKind;
  author_kind: "user" | "persona" | "both";
  author_label: string;
  title: string;
  body: string;
  source_kind: string;
  source_id: string | null;
  anchor_para_index: number | null;
  is_hidden: boolean;
  created_at: string;
  source_valid: boolean;
  source_route: string;
  source_unavailable_reason: string;
}

export interface ReadingMemorialSourceOption {
  source_kind: "highlight" | "annotation" | "journal";
  source_id: string;
  label: string;
  preview: string;
  anchor_para_index: number | null;
}

export interface ReadingMemorialSourcesResponse {
  highlights: ReadingMemorialSourceOption[];
  annotations: ReadingMemorialSourceOption[];
  journals: ReadingMemorialSourceOption[];
}

export interface ReadingMemorialPageResponse {
  space_id: string;
  book: { id: string; title: string; author: string; has_cover: boolean };
  persona_id: string | null;
  persona_label: string;
  is_first_joint_book: boolean;
  completion: ReadingCompletionSummary;
  items: ReadingMemorialEntry[];
  calendar_days: ReadingCalendarDay[];
  invitations: Array<{ id: string; sender_kind: string; status: string; created_at: string }>;
  partner_traces?: PartnerReadingTraces | null;
}

export interface ReadingBackupPreviewResponse {
  valid: boolean;
  schema_version: string;
  table_counts: Record<string, number>;
  file_count: number;
  conflicts: { existing_books: string[]; existing_spaces: string[]; missing_personas: string[]; missing_conversations?: string[] };
  modified_database: boolean;
}

export async function recordReadingActivity(
  spaceId: string,
  body: { engagement_kind?: "deep_read" | "skimmed"; active_seconds: number; chapter_index?: number | null },
  opts?: { keepalive?: boolean },
): Promise<void> {
  const res = await fetch(`/api/reading/spaces/${encodeURIComponent(spaceId)}/activity`, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...tokenHeader() },
    body: JSON.stringify({ engagement_kind: body.engagement_kind ?? "deep_read", active_seconds: Math.max(0, Math.round(body.active_seconds)), chapter_index: body.chapter_index ?? null }),
    keepalive: Boolean(opts?.keepalive),
  });
  if (!res.ok) return throwApiError(res);
}

export function getReadingStats(params: { persona_id?: string; space_id?: string } = {}): Promise<ReadingStatsResponse> {
  const sp = new URLSearchParams();
  if (params.persona_id) sp.set("persona_id", params.persona_id);
  if (params.space_id) sp.set("space_id", params.space_id);
  const qs = sp.toString();
  return request(`/reading/stats${qs ? `?${qs}` : ""}`);
}

export function listReadingMemorials(personaId: string): Promise<{ books: ReadingMemorialBookItem[]; joint_completed_count: number }> {
  return request(`/reading/memorials?persona_id=${encodeURIComponent(personaId)}`);
}

export function listReadingMemorialSources(spaceId: string): Promise<ReadingMemorialSourcesResponse> {
  return request(`/reading/spaces/${encodeURIComponent(spaceId)}/memorial/sources`);
}

export function getReadingMemorialPage(spaceId: string, includeHidden = false): Promise<ReadingMemorialPageResponse> {
  return request(`/reading/spaces/${encodeURIComponent(spaceId)}/memorial?include_hidden=${includeHidden ? "true" : "false"}`);
}

export function markReadingCompleted(spaceId: string, evidenceNote = ""): Promise<ReadingCompletionSummary & { space_id: string }> {
  return request(`/reading/spaces/${encodeURIComponent(spaceId)}/complete`, {
    method: "POST",
    body: JSON.stringify({ evidence_note: evidenceNote }),
  });
}

export function addReadingMemorialItem(
  spaceId: string,
  body: {
    kind: MemorialItemKind;
    title?: string;
    body: string;
    author_kind?: "user" | "both";
    source_kind?: string;
    source_id?: string | null;
    anchor_para_index?: number | null;
  },
): Promise<{ item: ReadingMemorialEntry }> {
  return request(`/reading/spaces/${encodeURIComponent(spaceId)}/memorial/items`, {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export function setReadingMemorialItemHidden(itemId: string, isHidden: boolean): Promise<{ id: string; is_hidden: boolean }> {
  return request(`/reading/memorial/items/${encodeURIComponent(itemId)}`, {
    method: "PATCH",
    body: JSON.stringify({ is_hidden: isHidden }),
  });
}

export function deleteReadingMemorialItem(itemId: string): Promise<{ deleted: boolean }> {
  return request(`/reading/memorial/items/${encodeURIComponent(itemId)}`, { method: "DELETE" });
}

export function exportReadingData(params: {
  persona_id?: string;
  space_id?: string;
  fmt: "json" | "markdown";
  include_private: boolean;
}): Promise<{ format: string; filename: string; content?: string; data?: unknown }> {
  const sp = new URLSearchParams({ fmt: params.fmt, include_private: params.include_private ? "true" : "false" });
  if (params.persona_id) sp.set("persona_id", params.persona_id);
  if (params.space_id) sp.set("space_id", params.space_id);
  return request(`/reading/export?${sp.toString()}`);
}

export async function downloadReadingBackupZip(): Promise<Blob> {
  const res = await fetch("/api/reading/backup/export", { method: "POST", headers: tokenHeader() });
  if (!res.ok) return throwApiError(res);
  return res.blob();
}

export async function previewReadingBackup(file: File): Promise<ReadingBackupPreviewResponse> {
  const form = new FormData();
  form.append("file", file);
  const res = await fetch("/api/reading/backup/preview", { method: "POST", headers: tokenHeader(), body: form });
  if (!res.ok) return throwApiError(res);
  return res.json();
}

export async function restoreReadingBackup(
  file: File,
  confirm: boolean,
): Promise<{
  restored: boolean;
  restored_files: number;
  anchor_check: { highlights_total: number; highlights_verified: number; mismatched_ids?: string[] };
}> {
  const form = new FormData();
  form.append("file", file);
  const res = await fetch(`/api/reading/backup/restore?confirm=${confirm ? "true" : "false"}`, {
    method: "POST",
    headers: tokenHeader(),
    body: form,
  });
  if (!res.ok) return throwApiError(res);
  return res.json();
}
