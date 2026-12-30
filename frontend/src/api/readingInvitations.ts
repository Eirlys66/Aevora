import { request } from "./client";

export type ReadingInvitationStatus = "pending" | "later" | "accepted" | "declined";
export type ReadingInvitationAction = "accepted" | "later" | "declined";

export interface ReadingInvitationBookSnapshot {
  book_id_ref?: string;
  title: string;
  author: string;
  version_number: number;
  source_format?: string;
  chapter_count?: number;
  has_cover: boolean;
}

export interface ReadingInvitationEvent {
  id: string;
  invitation_id: string;
  actor_kind: "user" | "persona";
  actor_id: string;
  actor_label: string;
  action: "sent" | "accepted" | "later" | "declined";
  note: string;
  created_at: string;
}

export interface ReadingInvitation {
  id: string;
  book_id: string | null;
  book_version_id: string | null;
  persona_id: string;
  persona_label: string;
  sender_kind: "user" | "persona";
  sender_id: string;
  sender_label: string;
  recipient_kind: "user" | "persona";
  recipient_id: string;
  recipient_label: string;
  status: ReadingInvitationStatus;
  invitation_text: string;
  book_snapshot: ReadingInvitationBookSnapshot;
  conversation_id: string | null;
  chat_message_id: string | null;
  chat_message_role: "user" | "assistant" | null;
  space_id: string | null;
  accepted_at: string | null;
  created_at: string;
  updated_at: string;
  year_month: string;
  latest_response_note: string;
  latest_response_at: string;
  latest_response_actor_label: string;
  event_count: number;
  book_state: "active" | "trashed" | "deleted";
  book_accessible: boolean;
  can_accept?: boolean;
  version_changed?: boolean;
  invited_version_number?: number;
  current_version_number?: number;
  version_change_notice?: string;
  can_preview_book: boolean;
  can_open_book: boolean;
  book_unavailable_reason: string;
  space_revoked: boolean;
  chat_link_valid: boolean;
  chat_link_reason: string;
  events?: ReadingInvitationEvent[];
  idempotent_replay?: boolean;
  already_accepted?: boolean;
}

export interface ReadingInvitationPreview {
  persona_id: string;
  persona_label: string;
  book_snapshot: ReadingInvitationBookSnapshot;
  existing_space_id: string | null;
  previous_count: number;
  conversations: Array<{ id: string; title: string; updated_at: string }>;
  grants_reading_access: boolean;
}

export interface ReadingInvitationListResponse {
  invitations: ReadingInvitation[];
  counts: { all: number; pending: number; later: number; accepted: number; declined: number };
  total_matched?: number;
  has_more?: boolean;
}

export interface ReadingInvitationDetailResponse {
  invitation: ReadingInvitation;
  book_history: ReadingInvitation[];
  book_completed: boolean;
}

export function previewReadingInvitation(bookId: string, personaId: string): Promise<ReadingInvitationPreview> {
  return request("/reading/invitations/preview", {
    method: "POST",
    body: JSON.stringify({ book_id: bookId, persona_id: personaId }),
  });
}

export function sendReadingInvitation(payload: {
  book_id: string;
  persona_id: string;
  invitation_text: string;
  conversation_id?: string | null;
  idempotency_key?: string;
  post_to_chat?: boolean;
}): Promise<{ invitation: ReadingInvitation }> {
  return request("/reading/invitations", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function listReadingInvitations(params: {
  persona_id: string;
  direction?: "all" | "received" | "sent";
  status?: ReadingInvitationStatus | "";
  q?: string;
  book_id?: string;
  limit?: number;
  offset?: number;
}): Promise<ReadingInvitationListResponse> {
  const sp = new URLSearchParams({ persona_id: params.persona_id });
  if (params.direction) sp.set("direction", params.direction);
  if (params.status) sp.set("status", params.status);
  if (params.q && params.q.trim()) sp.set("q", params.q.trim());
  if (params.book_id) sp.set("book_id", params.book_id);
  if (typeof params.limit === "number") sp.set("limit", String(params.limit));
  if (typeof params.offset === "number") sp.set("offset", String(params.offset));
  return request(`/reading/invitations?${sp.toString()}`);
}

export function getReadingInvitationDetail(
  invitationId: string,
  personaId?: string,
): Promise<ReadingInvitationDetailResponse> {
  const qs = personaId ? `?persona_id=${encodeURIComponent(personaId)}` : "";
  return request(`/reading/invitations/${encodeURIComponent(invitationId)}${qs}`);
}

export function respondReadingInvitation(
  invitationId: string,
  action: ReadingInvitationAction,
  note = "",
): Promise<{ invitation: ReadingInvitation }> {
  return request(`/reading/invitations/${encodeURIComponent(invitationId)}/respond`, {
    method: "POST",
    body: JSON.stringify({ action, note }),
  });
}

export function getBookInvitationHistory(
  bookId: string,
  personaId: string,
): Promise<{ book_id: string; persona_id: string; invitations: ReadingInvitation[] }> {
  return request(`/reading/invitations/book/${encodeURIComponent(bookId)}?persona_id=${encodeURIComponent(personaId)}`);
}
