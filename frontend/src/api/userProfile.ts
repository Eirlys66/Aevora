import { request } from './client';

export interface UserRecentEntry {
  key: string; topic: string; content: string; next_step?: string;
  category: string; subcategory?: string; kind: string; status: string; sustained?: boolean;
  sources: string[]; source_ts: string; updated_at: string; included: boolean;
  available_at?: string | null; due_at?: string | null; expires_at?: string | null;
}
export interface UserRecentState {included: boolean; text: string; phase: string; expires_at: string; event_at: string; sources: string[]}
export interface UserProfileView {
  revision: number; epoch: number; enabled: boolean; updated_at: string | null;
  items: UserRecentEntry[]; current_state: UserRecentState | null;
  preview: string; preview_tokens: number; queue: Record<string, number>;
  jobs: {seq: number; job_key: string; kind: string; epoch: number; status: string; attempts: number; error: string}[];
  initialization: {id: string; window_start: string; window_end: string; total_batches: number; total_sources: number; batches: Record<string, number>} | null;
  model: {configured: boolean; model: string}; worker: {running: boolean; enabled: boolean};
}
const URL = '/daily/user-profile';
export const getUserProfile = (signal?: AbortSignal) => request<UserProfileView>(URL, {signal});
export const changeUserProfile = (body: {expected_revision: number; request_id: string; op: string; value?: unknown}) => request<UserProfileView>(URL, {method: 'PUT', body: JSON.stringify(body)});
export const initializeUserProfile = (body: {expected_revision: number; request_id: string}) => request<UserProfileView>(URL + '/initialize', {method: 'POST', body: JSON.stringify(body)});
export const retryUserProfileJob = (seq: number) => request<UserProfileView>(`${URL}/jobs/${seq}/retry`, {method: 'POST'});
export const getUserProfileSource = (id: string, signal?: AbortSignal) => request<{id:string; content:string; created_at:string; persona_id:string; conversation_id:string; sha256:string}>(`${URL}/sources/${encodeURIComponent(id)}`, {signal});
