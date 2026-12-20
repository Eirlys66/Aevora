import { request } from './client';
import type { ChatStreamState } from './chat';

export interface ToolApproval {
  id: string; tool_id: string | null; conversation_id: string; turn_id: string;
  status: 'pending' | 'approved' | 'rejected' | 'expired';
  requested_at: string; expires_at: string | null; actionable: boolean; can_resume: boolean;
  // 资格判断与后端执行校验同源：approvable=可批准/可拒绝，resumable=已批准且可安全续跑，
  // history=仅历史（ineligible_reason 说明失效原因）。失效行不再提供操作按钮。
  can_approve: boolean; can_reject: boolean;
  eligibility: 'approvable' | 'resumable' | 'history'; ineligible_reason: string | null;
  resumed_attempt_id: string | null; resume_status?: string | null;
  display: {tool_name: string; package_id: string; arguments: Record<string, unknown>} | null;
}
export interface ToolApprovalStatus {
  approvals: ToolApproval[]; pending_count: number; server_time: string;
}
export const getToolApprovalStatus = (conversationId: string, signal?: AbortSignal) =>
  request<ToolApprovalStatus>(`/daily/conversations/${encodeURIComponent(conversationId)}/tool-status`, {signal});
export const decideToolApproval = (id: string, approved: boolean) =>
  request<ToolApproval & {stream?: ChatStreamState}>(`/daily/tool-approvals/${encodeURIComponent(id)}`, {
    method: 'POST', body: JSON.stringify({approved}),
  });
