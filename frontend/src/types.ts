/** 与后端契约对应的类型。改动 API 时这里要同步。 */

export type TaskPhase =
  | "discussion"
  | "proposal"
  | "authorized"
  | "executing"
  | "awaiting_review"
  | "accepted"
  | "failed"
  | "needs_verification"
  | "cancelled";

export type JobStatus =
  | "queued"
  | "leased"
  | "running"
  | "succeeded"
  | "failed"
  | "cancelled"
  | "needs_verification"
  | "not_implemented";

export interface Project {
  id: string;
  name: string;
  goal: string;
  work_root: string;
  current_summary: string;
  status: "active" | "archived";
  created_at: string;
  updated_at: string;
}

export interface Task {
  id: string;
  project_id: string;
  title: string;
  goal: string;
  done_criteria: string;
  phase: TaskPhase;
  current_proposal_id: string | null;
  created_at: string;
  updated_at: string;
}

export interface Job {
  id: string;
  task_id: string;
  authorization_id: string;
  proposal_id: string;
  executor: string;
  status: JobStatus;
  idempotency_key: string;
  attempt: number;
  max_attempts: number;
  lease_owner: string | null;
  lease_until: string | null;
  heartbeat_at: string | null;
  recovery_point: string;
  cancel_requested: number;
  result_summary: string;
  created_at: string;
  updated_at: string;
}

export interface Proposal {
  id: string;
  task_id: string;
  version: number;
  goal: string;
  scope: string;
  command_argv: string[];
  capabilities: string[];
  done_criteria: string;
  risk_notes: string;
  project_root: string;
  digest: string;
  status: "pending" | "confirmed" | "superseded";
  created_at: string;
  job: Job | null;
}

export interface Authorization {
  id: string;
  task_id: string;
  proposal_id: string;
  proposal_version: number;
  proposal_digest: string;
  kind: "proposal_confirm" | "default_consent";
  project_root: string;
  capabilities: string[];
  source: string;
  confirmed_by: string;
  confirmed_at: string;
  invalidated_at: string | null;
  invalidated_reason: string | null;
  is_active: boolean;
}

/**
 * 每日确认是**系统级**状态：整个 Aevora 每个自然日只问一次。
 * 不在授权行上，所以同一天换个任务不会再弹。
 */
export interface DailyAckState {
  scope: "global";
  day: string;
  confirmed: boolean;
  confirmed_at: string | null;
  task_id: string | null;
}

export interface Message {
  id: string;
  task_id: string;
  role: "user" | "assistant" | "system";
  author: string;
  content: string;
  attachments: string[];
  daily_ack_auth: string | null;
  created_at: string;
}

export interface TaskDetail extends Task {
  proposals: Proposal[];
  default_consent: Authorization | null;
  consent_history: Authorization[];
  latest_job: Job | null;
  daily_ack: DailyAckState;
}

/**
 * 产物：文件本体在服务器产物目录，库里只存元数据。
 * `rel_path` 是"项目内相对路径"，相对该项目自己的产物根。
 * 绝对存储路径后端不下发，下载一律走 `download_url`。
 */
export interface Artifact {
  id: string;
  project_id: string;
  task_id: string | null;
  job_id: string | null;
  filename: string;
  rel_path: string;
  content_type: string;
  kind: "upload" | "job_output";
  size_bytes: number;
  sha256: string;
  created_at: string;
  download_url: string;
}

export interface EventItem {
  seq: number;
  project_id: string | null;
  task_id: string | null;
  type: string;
  payload: Record<string, unknown>;
  actor: string;
  created_at: string;
}

export interface CapabilityMeta {
  risk: "low" | "high";
  label: string;
  note: string;
}

export interface Meta {
  app: string;
  release: string;
  owner: { id: string; display_name: string; timezone: string };
  paths: { root: string; projects: string; artifacts: string };
  artifacts: {
    dir: string;
    max_upload_bytes: number;
    kinds: string[];
    writable_kinds: string[];
    path_owner: string;
    download_disposition: string;
  };
  capabilities: {
    capabilities: Record<string, CapabilityMeta>;
    low_risk: string[];
    high_risk: string[];
    executable_in_release_1: string[];
  };
  executors: {
    registered: string[];
    null: { ready: boolean; reason: string };
    sandbox?: { ready: boolean; enabled: boolean; reason: string };
  };
  release_1_boundaries: string[];
}
