import { request } from "./client";
import type { CognitionReviewOverview, ReflectionCard, ReflectionOverview } from "./memory";

export interface GreenhouseT3Item {
  id: string;
  title: string;
  body_preview: string;
  status: "active" | "inactive" | string;
  review_miss_count: number;
  resolved_kind: string | null;
  resolved_into: string | null;
  revision_no: number;
  group_id: number | null;
  group_size: number;
  updated_at: string;
}

export interface GreenhouseT4Item {
  id: string;
  title: string;
  body: string;
  residency_state: "resident" | "pending_review" | "nonresident" | string;
  revision_no: number;
  t3_links: { t3_id: string; title?: string }[];
  updated_at: string;
}

export interface GreenhouseReflectionRun {
  id: string;
  status: string;
  card_count: number;
  started_at: string;
  finished_at: string | null;
}

export interface GreenhouseOverview {
  model: { configured: boolean; model: string; role: string };
  reflection: {
    overview: ReflectionOverview;
    pending_cards: ReflectionCard[];
    reviewed_cards: ReflectionCard[];
    recent_reviews: GreenhouseReflectionRun[];
  };
  t3: {
    active_count: number;
    inactive_count: number;
    items: GreenhouseT3Item[];
  };
  t4: {
    resident_count: number;
    resident_limit: number;
    resident_chars_used: number;
    resident_chars_limit: number;
    pending_review_count: number;
    nonresident_count: number;
    items: GreenhouseT4Item[];
  };
  review: CognitionReviewOverview;
  introspect?: {
    enabled: boolean;
    runs: {
      id: string;
      run_date: string;
      trigger_source: string;
      status: string;
      candidate_atom_count: number;
      selected_quote_count: number;
      conversation_id?: string | null;
      turn_id?: string | null;
      created_t3_ids: string[];
      revised_t3_ids: string[];
      reason?: string;
      error?: string;
      created_at: string;
    }[];
  };
}

export interface T3Detail {
  id: string;
  persona_id: string;
  title: string;
  body: string;
  status: string;
  current_revision_id: string;
  revision_no: number;
  review_miss_count?: number;
  resolved_kind?: string | null;
  resolved_into?: string | null;
  linked_group?: { id: string; title: string; status: string }[];
  sources?: { kind: string; id: string; title?: string; content?: string }[];
  updated_at?: string;
}

export interface T4Detail {
  id: string;
  persona_id: string;
  title: string;
  body: string;
  status: string;
  residency_state: string;
  current_revision_id: string;
  revision_no: number;
  t3_links?: { t3_id: string; title?: string }[];
  updated_at?: string;
}

export interface RevisionItem {
  id: string;
  title: string;
  revision_no: number;
  state: string;
  created_at: string;
}

const enc = (id: string) => encodeURIComponent(id);

export const getGreenhouse = (personaId: string, signal?: AbortSignal) =>
  request<GreenhouseOverview>(`/daily/personas/${enc(personaId)}/greenhouse`, { signal });

export const runCognitionReviewNow = (personaId: string) =>
  request<Record<string, unknown>>(`/daily/personas/${enc(personaId)}/cognition-review/run`, { method: "POST" });

export const runCognitionIntrospectNow = (personaId: string) =>
  request<{
    run_id: string;
    status: string;
    reason?: string;
    candidate_atoms?: number;
    selected_quotes?: number;
    error?: string;
  }>(`/daily/personas/${enc(personaId)}/cognition-introspect/run`, { method: "POST" });

export const runCoreResidencyReviewNow = (personaId: string) =>
  request<{ reviewed: boolean; reason?: string; resident_ids?: string[] }>(
    `/daily/personas/${enc(personaId)}/core-memories/review-residency`,
    { method: "POST" },
  );

export const getSelfAwarenessDetail = (id: string) =>
  request<T3Detail>(`/daily/self-awareness/${enc(id)}`);

export const getSelfAwarenessRevisions = (id: string) =>
  request<{ revisions: RevisionItem[] }>(`/daily/self-awareness/${enc(id)}/revisions`);

export const createSelfAwareness = (personaId: string, body: { title: string; body: string; idempotency_key: string }) =>
  request<T3Detail>(`/daily/personas/${enc(personaId)}/self-awareness`, { method: "POST", body: JSON.stringify(body) });

export const reviseSelfAwareness = (
  id: string,
  body: { title: string; body: string; expected_revision_id: string; idempotency_key: string },
) =>
  request<T3Detail>(`/daily/self-awareness/${enc(id)}/revisions`, { method: "POST", body: JSON.stringify(body) });

export const setSelfAwarenessStatus = (id: string, status: "active" | "inactive") =>
  request<T3Detail>(`/daily/self-awareness/${enc(id)}/status`, { method: "PATCH", body: JSON.stringify({ status }) });

export const mergeSelfAwareness = (
  targetId: string,
  body: { source_t3_ids: string[]; title: string; body: string; expected_revision_id: string; idempotency_key: string },
) =>
  request<T3Detail>(`/daily/self-awareness/${enc(targetId)}/merge`, { method: "POST", body: JSON.stringify(body) });

export const getCoreMemoryDetail = (id: string) =>
  request<T4Detail>(`/daily/core-memories/${enc(id)}`);

export const getCoreMemoryRevisions = (id: string) =>
  request<{ revisions: RevisionItem[] }>(`/daily/core-memories/${enc(id)}/revisions`);

export const createCoreMemory = (
  personaId: string,
  body: { title: string; body: string; t3_ids: string[]; idempotency_key: string },
) =>
  request<T4Detail>(`/daily/personas/${enc(personaId)}/core-memories`, { method: "POST", body: JSON.stringify(body) });

export const reviseCoreMemory = (
  id: string,
  body: { title: string; body: string; expected_revision_id: string; idempotency_key: string },
) =>
  request<T4Detail>(`/daily/core-memories/${enc(id)}/revision`, { method: "PATCH", body: JSON.stringify(body) });

export const deleteCoreMemory = (id: string) =>
  request<{ deleted?: boolean }>(`/daily/core-memories/${enc(id)}`, { method: "DELETE" });
