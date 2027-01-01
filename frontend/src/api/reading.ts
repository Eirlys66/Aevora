/** Train Reading Room API client (phase 1: quiet reading). */

import { BASE, getApiToken, newIdempotencyKey, request, throwApiError } from "./client";

export type ReadingBookStatus = "want_to_read" | "reading" | "paused" | "finished";
export type ReadingThemeKey =
  | "follow"
  | "ember"
  | "parchment"
  | "moonlight"
  | "pine"
  | "deep_sea"
  | "ink_night";
export type ReadingColorKey = "brass" | "sage" | "clay" | "ink" | "slate" | "rose";
export type ReadingHighlightStyle = "highlight" | "underline" | "wavy";

export interface ReadingVersionMeta {
  id: string;
  version_number: number;
  chapter_count: number;
  paragraph_count: number;
  total_chars: number;
  created_at: string;
}

export interface ReadingProgress {
  space_id?: string;
  chapter_index: number;
  para_index: number;
  char_offset: number;
  quote_preview: string;
  prefix_context?: string;
  suffix_context?: string;
  anchor_status?: "exact" | "relocated" | "unmatched";
  furthest_chapter_index?: number;
  furthest_para_index?: number;
  furthest_char_offset?: number;
  read_ranges?: number[][];
  read_spans?: number[][];
  progress_ratio: number;
  revision: number;
  updated_at: string;
}

export interface ReadingSpace {
  id: string;
  book_id?: string;
  space_kind: "solo" | "coread" | "persona_own";
  persona_id: string | null;
  persona_label?: string | null;
  status: "active" | "revoked" | "archived";
  reading_status: ReadingBookStatus;
  persona_access_allowed: boolean;
  boundary_mode: "accompany" | "independent";
  allow_ahead: boolean;
  free_reading_enabled?: boolean;
  allow_auto_note?: boolean;
  allow_auto_reply?: boolean;
  persona_reading_state?: string;
  persona_visible_in_shelf: boolean;
  current_round: number;
  perm_version: number;
  updated_at: string;
  user_progress?: ReadingProgress | null;
  partner_progress?: ReadingProgress | null;
}

export interface ReadingBook {
  arrival?: { source: string; source_name?: string; work_id: string; edition?: string; persona_label: string; received_at: string };
  id: string;
  title: string;
  author: string;
  format: "epub" | "txt";
  source_sha256: string;
  source_filename: string;
  current_version_id: string | null;
  has_cover: boolean;
  owner_status: ReadingBookStatus;
  category: string;
  tags: string[];
  description: string;
  import_status: "pending" | "ready" | "failed";
  import_error: string;
  txt_encoding: string | null;
  txt_chapter_pattern: string | null;
  visibility: "private" | "shared";
  deleted_at: string | null;
  created_at: string;
  updated_at: string;
  version: ReadingVersionMeta | null;
  spaces: ReadingSpace[];
  active_space_id?: string | null;
  waiting_bookmarks_count?: number;
  unread_replies_count?: number;
}

export interface ReadingHomeSummary {
  featured: ReadingBook | null;
  counts: {
    coread: number;
    mine: number;
    persona: number;
    trash: number;
    excerpts: number;
  };
}

export interface ReadingChapterSummary {
  chapter_index: number;
  title: string;
  paragraph_start: number;
  paragraph_count: number;
  char_count: number;
  discussion_count?: number;
  partner_private_note_count?: number;
}

export interface ReadingParagraph {
  id: string;
  chapter_index: number;
  para_index: number;
  chapter_para_index: number;
  block_type: "p" | "h1" | "h2" | "h3" | "blockquote" | "image" | "hr";
  text: string;
  char_count: number;
  resource_id: string | null;
  image_alt: string;
}

export interface ReadingHighlight {
  id: string;
  space_id: string;
  book_id: string;
  book_title?: string;
  book_author?: string;
  persona_label?: string | null;
  version_id: string;
  round_number: number;
  author_kind: "user" | "persona";
  author_id: string;
  style: ReadingHighlightStyle;
  color_key: ReadingColorKey;
  is_excerpt: boolean;
  visibility: "private" | "space";
  chapter_index: number;
  start_para_index: number;
  start_char_offset: number;
  end_para_index: number;
  end_char_offset: number;
  quote_text: string;
  note_text: string;
  anchor_status: "exact" | "relocated" | "unmatched";
  created_at: string;
  updated_at: string;
}

export interface ReadingPreferences {
  book_id: string;
  theme_key: ReadingThemeKey;
  layout_mode: "scroll" | "paged";
  page_columns: 1 | 2;
  font_family: string;
  custom_font_id: string | null;
  custom_font_name: string;
  font_size: number;
  line_height: number;
  paragraph_spacing: number;
  page_margin: number;
  brightness: number;
  user_highlight_color: ReadingColorKey;
  persona_highlight_color: ReadingColorKey;
  hide_annotations: boolean;
  hide_partner_position: boolean;
}

export interface ReadingCustomFont {
  id: string;
  name: string;
  mime_type: string;
  byte_size: number;
  created_at: string;
}

export interface ReadingRecommendation {
  id: string;
  book_id: string | null;
  title: string;
  author: string;
  reason: string;
  from_kind: "user" | "persona";
  from_id: string;
  to_kind: "user" | "persona";
  to_id: string;
  status: "pending" | "accepted" | "dismissed";
  created_at: string;
  updated_at: string;
}

export interface TxtPreviewResult {
  encoding: string;
  chapter_pattern: string;
  chapter_count: number;
  paragraph_count: number;
  chapters: Array<{
    chapter_index: number;
    title: string;
    paragraph_count: number;
    preview: string;
  }>;
  truncated: boolean;
}

export interface ReadingSearchHit {
  chapter_index: number;
  chapter_title: string;
  para_index: number;
  char_offset: number;
  match_length: number;
  snippet: string;
}

export interface ReadingDeletionImpact {
  book_id: string;
  title: string;
  in_trash: boolean;
  versions: number;
  spaces: number;
  highlights: number;
  resources: number;
  invitations?: number;
  memorial_items?: number;
}

export interface ReadingPartnerPreview {
  available: boolean;
  partner: ReadingProgress | null;
  chapter_title: string;
  snippet: string;
}

export interface ReadingSpaceMeta {
  space_id: string;
  book_id: string;
  space_kind: "solo" | "coread" | "persona_own";
  persona_id: string | null;
  space_status: string;
  boundary_mode: "accompany" | "independent" | string;
  allow_ahead?: boolean;
  free_reading_enabled?: boolean;
  allow_auto_note?: boolean;
  allow_auto_reply?: boolean;
  persona_reading_state?: string;
  current_round: number;
  perm_version: number;
  title: string;
  author: string;
  format: "epub" | "txt";
  has_cover: boolean;
  version: ReadingVersionMeta | null;
}

async function fetchMultipart<T>(path: string, form: FormData): Promise<T> {
  const token = getApiToken();
  const headers = new Headers();
  if (token) headers.set("Authorization", `Bearer ${token}`);
  const res = await fetch(`${BASE}${path}`, { method: "POST", headers, body: form });
  if (!res.ok) await throwApiError(res);
  return (await res.json()) as T;
}

export async function fetchReadingBinaryUrl(path: string, signal?: AbortSignal): Promise<string> {
  const token = getApiToken();
  const headers = new Headers();
  if (token) headers.set("Authorization", `Bearer ${token}`);
  const res = await fetch(`${BASE}${path}`, { headers, signal });
  if (!res.ok) await throwApiError(res);
  const blob = await res.blob();
  return URL.createObjectURL(blob);
}

export function getReadingHome(personaId?: string): Promise<ReadingHomeSummary> {
  const qs = personaId ? `?persona_id=${encodeURIComponent(personaId)}` : "";
  return request(`/reading/home${qs}`);
}

export function listReadingBooks(params: {
  scope?: string;
  personaId?: string;
  status?: string;
  q?: string;
  category?: string;
  tag?: string;
} = {}): Promise<{ books: ReadingBook[] }> {
  const sp = new URLSearchParams();
  if (params.scope) sp.set("scope", params.scope);
  if (params.personaId) sp.set("persona_id", params.personaId);
  if (params.status) sp.set("status", params.status);
  if (params.q) sp.set("q", params.q);
  if (params.category) sp.set("category", params.category);
  if (params.tag) sp.set("tag", params.tag);
  const qs = sp.toString();
  return request(`/reading/books${qs ? `?${qs}` : ""}`);
}

export function previewReadingTxt(file: File, encoding?: string, chapterPattern?: string): Promise<TxtPreviewResult> {
  const form = new FormData();
  form.append("file", file);
  if (encoding) form.append("encoding", encoding);
  if (chapterPattern) form.append("chapter_pattern", chapterPattern);
  return fetchMultipart("/reading/books/preview-txt", form);
}

export function importReadingBook(opts: {
  file: File;
  title?: string;
  author?: string;
  category?: string;
  tags?: string[];
  description?: string;
  encoding?: string;
  chapterPattern?: string;
  duplicateAction?: "check" | "reuse" | "new_version" | "create_new";
  targetBookId?: string;
  shelfPersonaId?: string;
  wishId?: string;
}): Promise<{ status: string; book?: ReadingBook; existing_book?: ReadingBook; message?: string; error?: string }> {
  const form = new FormData();
  form.append("file", opts.file);
  if (opts.title) form.append("title", opts.title);
  if (opts.author) form.append("author", opts.author);
  if (opts.category) form.append("category", opts.category);
  if (opts.tags && opts.tags.length > 0) form.append("tags_json", JSON.stringify(opts.tags));
  if (opts.description) form.append("description", opts.description);
  if (opts.encoding) form.append("encoding", opts.encoding);
  if (opts.chapterPattern) form.append("chapter_pattern", opts.chapterPattern);
  form.append("duplicate_action", opts.duplicateAction ?? "check");
  if (opts.shelfPersonaId) form.append("shelf_persona_id", opts.shelfPersonaId);
  if (opts.wishId) form.append("wish_id", opts.wishId);
  if (opts.targetBookId) form.append("target_book_id", opts.targetBookId);
  return fetchMultipart("/reading/books/import", form);
}

export function patchReadingBook(bookId: string, body: Partial<{ title: string; author: string; category: string; description: string; tags: string[]; owner_status: ReadingBookStatus }>): Promise<{ book: ReadingBook }> {
  return request(`/reading/books/${encodeURIComponent(bookId)}`, { method: "PATCH", body: JSON.stringify(body) });
}

export function reparseReadingBook(bookId: string, body: { encoding?: string; chapter_pattern?: string } = {}): Promise<{ status: string; book: ReadingBook }> {
  return request(`/reading/books/${encodeURIComponent(bookId)}/reparse`, { method: "POST", body: JSON.stringify(body) });
}

export function uploadReadingCover(bookId: string, file: File): Promise<{ book: ReadingBook }> {
  const form = new FormData();
  form.append("file", file);
  return fetchMultipart(`/reading/books/${encodeURIComponent(bookId)}/cover`, form);
}

export function trashReadingBook(bookId: string): Promise<{ book: ReadingBook }> {
  return request(`/reading/books/${encodeURIComponent(bookId)}/trash`, { method: "POST" });
}

export function restoreReadingBook(bookId: string): Promise<{ book: ReadingBook }> {
  return request(`/reading/books/${encodeURIComponent(bookId)}/restore`, { method: "POST" });
}

export function getReadingDeletionImpact(bookId: string): Promise<ReadingDeletionImpact> {
  return request(`/reading/books/${encodeURIComponent(bookId)}/deletion-impact`);
}

export function deleteReadingBook(bookId: string, confirm: boolean, deleteInvitations = false): Promise<{ deleted: boolean }> {
  return request(`/reading/books/${encodeURIComponent(bookId)}?confirm=${confirm ? "true" : "false"}&delete_invitations=${deleteInvitations ? "true" : "false"}`, { method: "DELETE" });
}

export function inviteReadingSpace(
  bookId: string,
  personaId: string,
  boundaryMode: "accompany" | "independent" = "accompany",
  opts: { allow_ahead?: boolean; free_reading_enabled?: boolean } = {},
): Promise<{ space: ReadingSpace }> {
  return request(`/reading/books/${encodeURIComponent(bookId)}/spaces/invite`, {
    method: "POST",
    body: JSON.stringify({
      persona_id: personaId,
      boundary_mode: boundaryMode,
      allow_ahead: !!opts.allow_ahead,
      free_reading_enabled: !!opts.free_reading_enabled,
    }),
  });
}

export function openReadingChapter(
  spaceId: string,
  chapterIndex: number,
  opts?: { version_id?: string | null; round_number?: number | null },
): Promise<{ space_id: string; version_id?: string; round_number?: number; chapter_index: number; opened_chapters: number[] }> {
  const payload: Record<string, string | number> = {};
  if (opts?.version_id) payload.version_id = opts.version_id;
  if (typeof opts?.round_number === "number") payload.round_number = opts.round_number;
  return request(`/reading/spaces/${encodeURIComponent(spaceId)}/chapters/${chapterIndex}/open`, {
    method: "POST",
    ...(Object.keys(payload).length > 0 ? { body: JSON.stringify(payload) } : {}),
  });
}

export function patchReadingSpace(spaceId: string, body: Partial<{ status: "active" | "revoked" | "archived"; boundary_mode: "accompany" | "independent"; allow_ahead: boolean; free_reading_enabled: boolean; allow_auto_note: boolean; allow_auto_reply: boolean; reading_status: ReadingBookStatus; persona_access_allowed: boolean }>): Promise<{ space: ReadingSpace }> {
  return request(`/reading/spaces/${encodeURIComponent(spaceId)}`, { method: "PATCH", body: JSON.stringify(body) });
}

export function listReadingRecommendations(): Promise<{ recommendations: ReadingRecommendation[] }> {
  return request("/reading/recommendations");
}

export function createReadingRecommendation(body: { title: string; author?: string; reason?: string; book_id?: string | null; to_kind?: "user" | "persona"; to_id: string }): Promise<{ recommendation: ReadingRecommendation }> {
  return request("/reading/recommendations", { method: "POST", body: JSON.stringify(body) });
}

export function updateReadingRecommendation(recId: string, status: "pending" | "accepted" | "dismissed"): Promise<{ recommendation: ReadingRecommendation }> {
  return request(`/reading/recommendations/${encodeURIComponent(recId)}`, { method: "PATCH", body: JSON.stringify({ status }) });
}

export function getReadingToc(spaceId: string): Promise<{ space: ReadingSpaceMeta; chapters: ReadingChapterSummary[] }> {
  return request(`/reading/spaces/${encodeURIComponent(spaceId)}/toc`);
}

export function getReadingChapter(spaceId: string, chapterIndex: number): Promise<{ space: ReadingSpaceMeta; chapter: ReadingChapterSummary; paragraphs: ReadingParagraph[]; highlights: ReadingHighlight[] }> {
  return request(`/reading/spaces/${encodeURIComponent(spaceId)}/chapters/${chapterIndex}`);
}

export function searchReadingSpace(spaceId: string, q: string): Promise<{ results: ReadingSearchHit[] }> {
  return request(`/reading/spaces/${encodeURIComponent(spaceId)}/search?q=${encodeURIComponent(q)}`);
}

export function getReadingProgress(spaceId: string): Promise<{ space_id: string; self: ReadingProgress | null; partner: ReadingProgress | null }> {
  return request(`/reading/spaces/${encodeURIComponent(spaceId)}/progress`);
}

export function updateReadingProgress(
  spaceId: string,
  body: {
    chapter_index: number;
    para_index: number;
    char_offset?: number;
    read_start_para?: number;
    read_end_para?: number;
    read_ranges?: number[][];
  read_spans?: number[][];
    mark_read?: boolean;
    expected_revision?: number;
  },
  opts?: { keepalive?: boolean },
): Promise<{ progress: ReadingProgress }> {
  return request(`/reading/spaces/${encodeURIComponent(spaceId)}/progress`, {
    method: "PUT",
    body: JSON.stringify(body),
    keepalive: opts?.keepalive,
  });
}

export function previewReadingPartner(spaceId: string): Promise<ReadingPartnerPreview> {
  return request(`/reading/spaces/${encodeURIComponent(spaceId)}/partner-preview`);
}

export function listReadingHighlights(spaceId: string, onlyExcerpts = false): Promise<{ highlights: ReadingHighlight[] }> {
  return request(`/reading/spaces/${encodeURIComponent(spaceId)}/highlights${onlyExcerpts ? "?only_excerpts=true" : ""}`);
}

export function createReadingHighlight(spaceId: string, body: { style: ReadingHighlightStyle; color_key: ReadingColorKey; is_excerpt?: boolean; visibility?: "private" | "space"; start_para_index: number; start_char_offset: number; end_para_index: number; end_char_offset: number; note_text?: string; idempotency_key?: string }): Promise<{ highlight: ReadingHighlight }> {
  return request(`/reading/spaces/${encodeURIComponent(spaceId)}/highlights`, {
    method: "POST",
    body: JSON.stringify({ ...body, idempotency_key: body.idempotency_key ?? newIdempotencyKey() }),
  });
}

export function patchReadingHighlight(highlightId: string, body: Partial<{ style: ReadingHighlightStyle; color_key: ReadingColorKey; visibility: "private" | "space"; is_excerpt: boolean; note_text: string }>): Promise<{ highlight: ReadingHighlight }> {
  return request(`/reading/highlights/${encodeURIComponent(highlightId)}`, { method: "PATCH", body: JSON.stringify(body) });
}

export function deleteReadingHighlight(
  highlightId: string,
  opts?: { ifNoReplies?: boolean },
): Promise<{ deleted: boolean }> {
  const qs = opts?.ifNoReplies ? "?if_no_replies=true" : "";
  return request(`/reading/highlights/${encodeURIComponent(highlightId)}${qs}`, { method: "DELETE" });
}

export function listReadingExcerpts(params: { bookId?: string; spaceId?: string; q?: string } = {}): Promise<{ excerpts: ReadingHighlight[] }> {
  const sp = new URLSearchParams();
  if (params.bookId) sp.set("book_id", params.bookId);
  if (params.spaceId) sp.set("space_id", params.spaceId);
  if (params.q) sp.set("q", params.q);
  const qs = sp.toString();
  return request(`/reading/excerpts${qs ? `?${qs}` : ""}`);
}

export function getReadingPreferences(bookId: string): Promise<{ preferences: ReadingPreferences }> {
  return request(`/reading/preferences/${encodeURIComponent(bookId || "__default__")}`);
}

export function saveReadingPreferences(bookId: string, body: Partial<ReadingPreferences>): Promise<{ preferences: ReadingPreferences }> {
  return request(`/reading/preferences/${encodeURIComponent(bookId || "__default__")}`, { method: "PUT", body: JSON.stringify(body) });
}

export function listReadingFonts(): Promise<{ fonts: ReadingCustomFont[] }> {
  return request("/reading/fonts");
}

export function uploadReadingFont(file: File, name?: string): Promise<{ font: ReadingCustomFont }> {
  const form = new FormData();
  form.append("file", file);
  if (name) form.append("name", name);
  return fetchMultipart("/reading/fonts", form);
}
