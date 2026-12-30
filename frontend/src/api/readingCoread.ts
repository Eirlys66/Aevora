/** Train Reading Room phase 2 API client (door locks, threads, 3 interactions, bookmarks, notifications). */

import { newIdempotencyKey, request } from "./client";
import type { ReadingHighlight } from "./reading";

export interface ReadingDoorState {
  scope_key: string;
  is_locked: boolean;
  lock_kind: "open" | "manual" | "scheduled_pause";
  reason: string;
  resume_at: string | null;
  resume_timezone: string;
  lock_version: number;
  updated_by: string;
  updated_at: string;
}

export interface ReadingAnnotation {
  id: string;
  highlight_id: string;
  space_id: string;
  book_id: string;
  round_number: number;
  parent_id: string | null;
  author_kind: "user" | "persona";
  author_id: string;
  body: string;
  interaction_mode: "note" | "leave_for_partner" | "ask_now" | "partner_reply";
  visibility: "private" | "space";
  reply_state: "none" | "pending_partner" | "replied" | "seen";
  pending_for_persona_id: string | null;
  created_at: string;
  updated_at: string;
}

export interface ReadingThreadResponse {
  highlight: ReadingHighlight;
  space: { space_id?: string; id?: string; space_kind: string; persona_id: string | null; title?: string };
  replies: ReadingAnnotation[];
  thread_state: "open" | "pending_partner" | "replied";
}

export interface ReadingBookmark {
  id: string;
  space_id: string;
  book_id: string;
  version_id: string;
  kind: "wait" | "note";
  proposer_kind: "user" | "persona";
  proposer_id: string;
  waiting_for_kind: "user" | "persona" | "both";
  chapter_index: number;
  para_index: number;
  char_offset: number;
  quote_preview: string;
  message: string;
  status: "active" | "partner_arrived" | "both_arrived" | "released" | "cancelled";
  arrived_notified_at: string | null;
  released_by_kind: string | null;
  released_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface ReadingNotification {
  id: string;
  space_id: string;
  book_id: string;
  book_title?: string;
  persona_id: string | null;
  kind: "reply" | "bookmark_arrived" | "note";
  highlight_id: string | null;
  bookmark_id: string | null;
  event_count: number;
  status: "unread" | "seen" | "replied" | "dismissed";
  preview_hidden: boolean;
  invalid_reason: string | null;
  latest_actor_label: string;
  latest_snippet: string;
  updated_at: string;
}

export interface OpenNotificationResult {
  valid: boolean;
  notice_id: string;
  reason?: string;
  message?: string;
  space_id?: string;
  book_id?: string;
  book_title?: string;
  highlight_id?: string | null;
  bookmark_id?: string | null;
  para_index?: number | null;
  kind?: string;
  status?: string;
}

export interface SendToChatPreview {
  highlight_id: string;
  space_id: string;
  book_id: string;
  book_title: string;
  persona_id: string | null;
  return_link: string;
  preview_text: string;
  conversations: Array<{ id: string; title: string; updated_at: string }>;
}

export function getReadingDoor(): Promise<{ door: ReadingDoorState }> {
  return request("/reading/door");
}

export function lockReadingDoor(reason = ""): Promise<{ door: ReadingDoorState }> {
  return request("/reading/door/lock", { method: "PUT", body: JSON.stringify({ reason }) });
}

export function pauseReadingDoor(resumeAt: string, reason = "今晚先不读了", resumeTimezone = "Asia/Shanghai"): Promise<{ door: ReadingDoorState }> {
  return request("/reading/door/pause", { method: "PUT", body: JSON.stringify({ resume_at: resumeAt, reason, resume_timezone: resumeTimezone }) });
}

export function openReadingDoor(): Promise<{ door: ReadingDoorState }> {
  return request("/reading/door/open", { method: "POST" });
}

export function getHighlightThread(highlightId: string): Promise<ReadingThreadResponse> {
  return request(`/reading/highlights/${encodeURIComponent(highlightId)}/thread`);
}

export function addThreadReply(highlightId: string, body: string, opts: { parentId?: string; visibility?: "private" | "space" } = {}): Promise<{ reply: ReadingAnnotation }> {
  return request(`/reading/highlights/${encodeURIComponent(highlightId)}/replies`, {
    method: "POST",
    body: JSON.stringify({ body, parent_id: opts.parentId, visibility: opts.visibility ?? "space", idempotency_key: newIdempotencyKey() }),
  });
}

export function leaveHighlightForPartner(highlightId: string, body: string, parentId?: string): Promise<{ reply: ReadingAnnotation }> {
  return request(`/reading/highlights/${encodeURIComponent(highlightId)}/leave-for-partner`, {
    method: "POST",
    body: JSON.stringify({ body, parent_id: parentId, idempotency_key: newIdempotencyKey() }),
  });
}

export function askPartnerOnHighlight(highlightId: string, question: string, parentId?: string): Promise<{ question: ReadingAnnotation; reply: ReadingAnnotation }> {
  return request(`/reading/highlights/${encodeURIComponent(highlightId)}/ask`, {
    method: "POST",
    body: JSON.stringify({ question, parent_id: parentId, idempotency_key: newIdempotencyKey() }),
  });
}

export function previewSendHighlightToChat(highlightId: string, note = ""): Promise<SendToChatPreview> {
  return request(`/reading/highlights/${encodeURIComponent(highlightId)}/send-to-chat/preview`, {
    method: "POST",
    body: JSON.stringify({ persona_id: "", note }),
  });
}

export function confirmSendHighlightToChat(highlightId: string, personaId: string, conversationId?: string, note = ""): Promise<{ sent: boolean; chat_route: string; return_link: string; conversation_id: string }> {
  return request(`/reading/highlights/${encodeURIComponent(highlightId)}/send-to-chat`, {
    method: "POST",
    body: JSON.stringify({ persona_id: personaId, conversation_id: conversationId || null, note }),
  });
}

export function listReadingBookmarks(spaceId: string): Promise<{ bookmarks: ReadingBookmark[] }> {
  return request(`/reading/spaces/${encodeURIComponent(spaceId)}/bookmarks`);
}

export function createReadingBookmark(spaceId: string, body: { para_index: number; char_offset?: number; kind?: "wait" | "note"; message?: string; waiting_for_kind?: "user" | "persona" | "both" }): Promise<{ bookmark: ReadingBookmark }> {
  return request(`/reading/spaces/${encodeURIComponent(spaceId)}/bookmarks`, {
    method: "POST",
    body: JSON.stringify({ ...body, idempotency_key: newIdempotencyKey() }),
  });
}

export function releaseReadingBookmark(bookmarkId: string): Promise<{ bookmark: ReadingBookmark }> {
  return request(`/reading/bookmarks/${encodeURIComponent(bookmarkId)}/release`, { method: "POST" });
}

export function deleteReadingBookmark(bookmarkId: string): Promise<{ deleted: boolean }> {
  return request(`/reading/bookmarks/${encodeURIComponent(bookmarkId)}`, { method: "DELETE" });
}

export function listReadingNotifications(onlyUnread = false): Promise<{ notifications: ReadingNotification[] }> {
  return request(`/reading/notifications${onlyUnread ? "?only_unread=true" : ""}`);
}

export function openReadingNotification(noticeId: string): Promise<OpenNotificationResult> {
  return request(`/reading/notifications/${encodeURIComponent(noticeId)}/open`, { method: "POST" });
}
