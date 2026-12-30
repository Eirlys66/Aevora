import { request } from "./client";
import type { ReadingDoorState } from "./readingCoread";

export interface ReadingAutonomyPolicy {
  persona_id: string;
  enabled: boolean;
  allow_auto_note: boolean;
  allow_auto_reply: boolean;
  allow_daily_mention: boolean;
  quiet_hours_respect: boolean;
  allowed_window_enabled: boolean;
  allowed_window_start: string;
  allowed_window_end: string;
  timezone: string;
  daily_session_limit: number;
  daily_char_limit: number;
  per_session_char_limit: number;
  daily_cost_limit_usd: number;
  updated_at: string | null;
}

export interface ReadingAutonomyUsageToday {
  local_date: string;
  sessions_used: number;
  chars_used: number;
  cost_used_usd: number;
  daily_session_limit: number;
  daily_char_limit: number;
  per_session_char_limit: number;
  daily_cost_limit_usd: number;
  cost_limit_active?: boolean;
  remaining_chars: number;
}

export interface ReadingAutonomySpaceItem {
  space_id: string;
  book_id: string;
  title: string;
  boundary_mode: "accompany" | "independent" | string;
  allow_ahead: boolean;
  free_reading_enabled: boolean;
  allow_auto_note: boolean;
  allow_auto_reply: boolean;
  persona_reading_state: "active" | "paused_by_persona" | "shelved_by_persona" | string;
}

export interface ReadingAutonomyStatus {
  policy: ReadingAutonomyPolicy;
  door: ReadingDoorState;
  allowed_now: boolean;
  block_reason: string;
  usage_today: ReadingAutonomyUsageToday;
  recent_records: Array<{
    id: string;
    space_id: string | null;
    wake_source: string;
    action_kind: string;
    chars_consumed: number;
    estimated_cost_usd: number;
    created_at: string;
  }>;
  eligible_spaces: ReadingAutonomySpaceItem[];
}

export function getReadingAutonomyStatus(personaId: string): Promise<ReadingAutonomyStatus> {
  return request(`/reading/autonomy/policies/${encodeURIComponent(personaId)}`);
}

export function updateReadingAutonomyPolicy(
  personaId: string,
  patch: Partial<Omit<ReadingAutonomyPolicy, "persona_id" | "updated_at">>,
): Promise<ReadingAutonomyStatus> {
  return request(`/reading/autonomy/policies/${encodeURIComponent(personaId)}`, {
    method: "PUT",
    body: JSON.stringify(patch),
  });
}

export function getOrganizeWorkerState(): Promise<{ enabled: boolean }> {
  return request("/reading/autonomy/organize-worker");
}

export function setOrganizeWorkerState(enabled: boolean): Promise<{ enabled: boolean }> {
  return request("/reading/autonomy/organize-worker", {
    method: "PUT",
    body: JSON.stringify({ enabled }),
  });
}
