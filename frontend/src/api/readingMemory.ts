/** Train Reading Room phase 3 API client (organizer, summaries, facts, journals, resume, reread). */

import { request } from "./client";

export interface ReadingOrganizerStatus {
  role: string;
  title: string;
  configured: boolean;
  model: string;
  endpoint_host: string;
  disclosure_acknowledged: boolean;
  borrows_primary_model: boolean;
}

export interface ReadingChapterSummaryItem {
  id: string;
  space_id: string;
  book_id: string;
  version_id: string;
  round_number: number;
  chapter_index: number;
  chapter_title: string;
  covered_end_para: number;
  covered_end_char: number;
  summary_text: string;
  key_points: string[];
  sources: Array<{ kind: string; chapter_index?: number; start_para?: number; end_para?: number; id?: string }>;
  model_role: string;
  model_name: string;
  is_manual_override: boolean;
  is_stale: boolean;
  coverage_complete?: boolean;
  coverage_ratio?: number;
  chunks_sent?: number;
  chunks_total?: number;
  generated_at: string;
  updated_at: string;
}

export interface ReadingStageSummaryItem {
  id: string;
  round_number: number;
  stage_start_chapter: number;
  stage_end_chapter: number;
  summary_text: string;
  sources: Array<{ kind: string; chapter_index?: number; id?: string }>;
  is_manual_override: boolean;
  is_stale: boolean;
  coverage_complete?: boolean;
  coverage_ratio?: number;
  chunks_sent?: number;
  chunks_total?: number;
  updated_at: string;
}

export interface ReadingDigestItem {
  id: string;
  round_number: number;
  scope_kind: "space" | "chapter";
  chapter_index: number | null;
  digest_text: string;
  open_threads: Array<{ highlight_id: string; annotation_id: string; body: string }>;
  is_manual_override: boolean;
  is_stale: boolean;
  updated_at: string;
}

export interface ReadingFactItem {
  id: string;
  entity_kind: "character" | "event" | "setting" | "relationship" | "clue";
  entity_name: string;
  fact_key: string;
  fact_value: string;
  known_at_chapter: number;
  known_at_para: number;
  known_at_char: number;
  fact_version: number;
  source_excerpt: string;
  is_manual_override: boolean;
}

export interface ReadingJournalItem {
  id: string;
  round_number: number;
  author_kind: "user" | "persona";
  author_id: string;
  visibility: "private" | "space";
  title: string;
  body: string;
  model_role: string;
  model_name: string;
  is_generated: boolean;
  created_at: string;
  updated_at: string;
}

export interface ReadingRoundItem {
  id: string;
  round_number: number;
  status: "active" | "completed";
  snapshot: { completed_round?: number; completed_at?: string; progress?: Array<Record<string, unknown>> };
  started_at: string;
  completed_at: string | null;
}

export interface ReadingAgedAnnotationItem {
  highlight_id: string;
  round_number: number;
  chapter_index: number;
  start_para_index: number;
  start_char_offset: number;
  quote_text: string;
  note_text: string;
  spoiler_hidden: boolean;
  created_at: string;
  annotations: Array<{ id: string; author_kind: string; body: string; round_number: number; created_at: string }>;
}

export interface ReadingResumeContext {
  space_id: string;
  round: { current_round: number; total_rounds: number };
  organizer: ReadingOrganizerStatus;
  engagement_counts: { organized: number; skimmed: number; deep_read: number };
  used_fallback: boolean;
  bookmarks: Array<{ id: string; kind: string; status: string; chapter_index: number; para_index: number; message: string }>;
  pending_questions: Array<{ id: string; highlight_id: string; body: string; chapter_index?: number }>;
  latest_journals: Array<{ id: string; author_kind: string; title: string; body: string; round_number: number; created_at: string }>;
  recent_chapter_summaries: Array<{ id: string; chapter_index: number; chapter_title: string; summary_text: string; is_manual_override: boolean }>;
  stage_summaries: Array<{ id: string; stage_start_chapter: number; stage_end_chapter: number; summary_text: string }>;
  facts: Array<{ id: string; entity_kind: string; entity_name: string; fact_key: string; fact_value: string; known_at_chapter: number; fact_version: number }>;
  annotation_digests: Array<{ id: string; scope_kind: string; chapter_index: number | null; digest_text: string; is_stale: boolean }>;
  fallback_excerpts: Array<{ chapter_index: number; para_index: number; slice_start_cp: number; text: string }>;
  budget_trimmed?: boolean;
}

export const getReadingOrganizer = (spaceId: string) =>
  request<ReadingOrganizerStatus>(`/reading/spaces/${encodeURIComponent(spaceId)}/organizer`);

export const ackReadingOrganizerDisclosure = (spaceId: string) =>
  request<ReadingOrganizerStatus>(`/reading/spaces/${encodeURIComponent(spaceId)}/organizer/ack-disclosure`, { method: "POST" });

export const getReadingResume = (spaceId: string, maxChars = 4000) =>
  request<ReadingResumeContext>(`/reading/spaces/${encodeURIComponent(spaceId)}/resume?max_chars=${maxChars}`);

export const listChapterSummaries = (spaceId: string, roundNumber?: number) =>
  request<{ items: ReadingChapterSummaryItem[] }>(`/reading/spaces/${encodeURIComponent(spaceId)}/summaries/chapters${roundNumber ? `?round_number=${roundNumber}` : ""}`);

export const generateChapterSummary = (spaceId: string, chapterIndex: number, force = false) =>
  request<{ summary: ReadingChapterSummaryItem; skipped_manual_override: boolean; facts_added: ReadingFactItem[] }>(
    `/reading/spaces/${encodeURIComponent(spaceId)}/summaries/chapters/${chapterIndex}`,
    { method: "POST", body: JSON.stringify({ force }) },
  );

export const editChapterSummary = (summaryId: string, summary_text: string) =>
  request<ReadingChapterSummaryItem>(`/reading/summaries/chapters/${encodeURIComponent(summaryId)}`, {
    method: "PATCH", body: JSON.stringify({ summary_text }),
  });

export const listStageSummaries = (spaceId: string) =>
  request<{ items: ReadingStageSummaryItem[] }>(`/reading/spaces/${encodeURIComponent(spaceId)}/summaries/stages`);

export const generateStageSummary = (spaceId: string, start_chapter: number, end_chapter: number, force = false) =>
  request<{ summary: ReadingStageSummaryItem; skipped_manual_override: boolean }>(
    `/reading/spaces/${encodeURIComponent(spaceId)}/summaries/stages`,
    { method: "POST", body: JSON.stringify({ start_chapter, end_chapter, force }) },
  );

export const editStageSummary = (summaryId: string, summary_text: string) =>
  request<ReadingStageSummaryItem>(`/reading/summaries/stages/${encodeURIComponent(summaryId)}`, {
    method: "PATCH", body: JSON.stringify({ summary_text }),
  });

export const listAnnotationDigests = (spaceId: string) =>
  request<{ items: ReadingDigestItem[] }>(`/reading/spaces/${encodeURIComponent(spaceId)}/digests`);

export const generateAnnotationDigest = (spaceId: string, chapter_index?: number, force = false) =>
  request<{ digest: ReadingDigestItem; skipped_manual_override: boolean }>(
    `/reading/spaces/${encodeURIComponent(spaceId)}/digests`,
    { method: "POST", body: JSON.stringify({ chapter_index: chapter_index ?? null, force }) },
  );

export const editAnnotationDigest = (digestId: string, digest_text: string) =>
  request<ReadingDigestItem>(`/reading/digests/${encodeURIComponent(digestId)}`, {
    method: "PATCH", body: JSON.stringify({ digest_text }),
  });

export const listReadingFacts = (spaceId: string, asOfChapter?: number, includeHistory = false) => {
  const qs = new URLSearchParams();
  if (asOfChapter !== undefined) qs.set("as_of_chapter", String(asOfChapter));
  if (includeHistory) qs.set("include_history", "true");
  const tail = qs.toString() ? `?${qs.toString()}` : "";
  return request<{ items: ReadingFactItem[] }>(`/reading/spaces/${encodeURIComponent(spaceId)}/facts${tail}`);
};

export const editReadingFact = (factId: string, fact_value: string) =>
  request<ReadingFactItem>(`/reading/facts/${encodeURIComponent(factId)}`, {
    method: "PATCH", body: JSON.stringify({ fact_value }),
  });

export const listReadingJournals = (spaceId: string, roundNumber?: number) =>
  request<{ items: ReadingJournalItem[] }>(`/reading/spaces/${encodeURIComponent(spaceId)}/journals${roundNumber ? `?round_number=${roundNumber}` : ""}`);

export const createReadingJournal = (spaceId: string, body: { title?: string; body: string; visibility?: "private" | "space" }) =>
  request<ReadingJournalItem>(`/reading/spaces/${encodeURIComponent(spaceId)}/journals`, {
    method: "POST", body: JSON.stringify(body),
  });

export const generatePersonaJournal = (spaceId: string, body: { title?: string; visibility?: "private" | "space"; prompt_hint?: string; include_prior_rounds?: boolean } = {}) =>
  request<ReadingJournalItem>(`/reading/spaces/${encodeURIComponent(spaceId)}/journals/generate-persona`, {
    method: "POST", body: JSON.stringify(body),
  });

export const deleteReadingJournal = (journalId: string) =>
  request<{ deleted: boolean; id: string }>(`/reading/journals/${encodeURIComponent(journalId)}`, { method: "DELETE" });

export const listReadingRounds = (spaceId: string) =>
  request<{ items: ReadingRoundItem[] }>(`/reading/spaces/${encodeURIComponent(spaceId)}/rounds`);

export const startReadingReread = (spaceId: string, confirm = true) =>
  request<{ round: ReadingRoundItem; previous_round: number; current_round: number }>(
    `/reading/spaces/${encodeURIComponent(spaceId)}/reread`,
    { method: "POST", body: JSON.stringify({ confirm }) },
  );

export const listAgedAnnotations = (spaceId: string, revealPriorSpoilers = false) =>
  request<{ items: ReadingAgedAnnotationItem[] }>(
    `/reading/spaces/${encodeURIComponent(spaceId)}/aged-annotations?reveal_prior_spoilers=${revealPriorSpoilers ? "true" : "false"}`,
  );

export interface ReadingOrganizeJobItem {
  id: string;
  chapter_index: number;
  status: "queued" | "running" | "succeeded" | "failed" | "skipped_manual";
  attempts: number;
  last_error: string;
  summary_id: string | null;
  updated_at: string;
}

export interface ReadingAutoOrganizeState {
  enabled: boolean;
  background_enabled_by_default: boolean;
  incremental_available: boolean;
  auto_organize_available?: boolean;
  incremental_enabled: boolean;
  incremental_failed: boolean;
  incremental_scope: string;
  organizer: ReadingOrganizerStatus;
  counts: { queued: number; running: number; succeeded: number; failed: number; skipped_manual: number };
  jobs: ReadingOrganizeJobItem[];
}

export const getAutoOrganizeState = (spaceId: string) =>
  request<ReadingAutoOrganizeState>(`/reading/spaces/${encodeURIComponent(spaceId)}/auto-organize`);

export const setAutoOrganizeEnabled = (spaceId: string, enabled: boolean) =>
  request<ReadingAutoOrganizeState>(`/reading/spaces/${encodeURIComponent(spaceId)}/auto-organize`, {
    method: "PUT", body: JSON.stringify({ enabled }),
  });

export const setIncrementalOrganize = (spaceId: string, enabled: boolean, scope: string) =>
  request<ReadingAutoOrganizeState>(`/reading/spaces/${encodeURIComponent(spaceId)}/auto-organize/incremental`, {
    method: "PUT", body: JSON.stringify({ enabled, scope }),
  });

export const runAutoOrganizeQueue = (spaceId: string, limit = 3) =>
  request<{ processed: ReadingOrganizeJobItem[]; state: ReadingAutoOrganizeState }>(
    `/reading/spaces/${encodeURIComponent(spaceId)}/auto-organize/run`,
    { method: "POST", body: JSON.stringify({ limit }) },
  );

export const retryAutoOrganizeJob = (jobId: string) =>
  request<{ job: ReadingOrganizeJobItem; state: ReadingAutoOrganizeState }>(
    `/reading/auto-organize/jobs/${encodeURIComponent(jobId)}/retry`,
    { method: "POST" },
  );

export interface BookMemoryRow {
  id: string;
  title: string;
  body: string;
  chapter: number | null;
  private: boolean;
  stale: boolean;
  manual: boolean;
  candidate: boolean;
  excerpt: string | null;
}

export interface ReadingResumeSettings {
  resume_max_chars: number;
  default_resume_max_chars: number;
  allowed_options: number[];
}

export interface BookMemoryCategoryStat {
  key: string;
  label: string;
  candidate_count: number;
  included_count: number;
  shortened_count: number;
  dropped_count: number;
  status: "完整保留" | "部分缩短" | "部分未带入" | "无可用记忆";
}

export interface BookMemoryView {
  title: string;
  persona: string;
  round: number;
  reason: string;
  settings: ReadingResumeSettings;
  groups: Record<string, BookMemoryRow[]>;
  preview: {
    ahead: boolean;
    opened: number;
    configured_budget: number;
    budget: number;
    capped_by_model_window: boolean;
    model_max_input_tokens: number | null;
    size: number;
    tool_size: number;
    trimmed: boolean;
    overall_status: "完整保留" | "部分缩短" | "部分未带入" | "无可用记忆";
    categories: BookMemoryCategoryStat[];
    has_hidden_in_budget: boolean;
    chapter: number | null;
    bookmarks: string[];
    pending: string[];
    fallback: string[];
  } | null;
}

export const inspectBookMemory = (spaceId: string) =>
  request<BookMemoryView>(`/reading/spaces/${encodeURIComponent(spaceId)}/memory-view`);

export const getReadingResumeSettings = () =>
  request<ReadingResumeSettings>("/reading/resume-settings");

export const updateReadingResumeSettings = (resumeMaxChars: number) =>
  request<ReadingResumeSettings>("/reading/resume-settings", {
    method: "PUT",
    body: JSON.stringify({ resume_max_chars: resumeMaxChars }),
  });
