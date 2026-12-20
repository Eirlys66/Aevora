/** Workspace projects, tasks, shared events and repair-zone Codex APIs. */
import type { EventItem, Meta, Project, Task } from "../types";
import { BASE, getApiToken, request, throwApiError } from "./client";

// ── 元信息 ──────────────────────────────────────────────
export const getMeta = () => request<Meta>("/meta");

// ── 项目 ────────────────────────────────────────────────
export const listProjects = () =>
  request<{ projects: Project[] }>("/projects").then((r) => r.projects);

export const createProject = (name: string, goal: string) =>
  request<Project>("/projects", {
    method: "POST",
    body: JSON.stringify({ name, goal }),
  });

// ── 任务 ────────────────────────────────────────────────
export const listTasks = (projectId: string) =>
  request<{ tasks: Task[] }>(`/projects/${projectId}/tasks`).then((r) => r.tasks);

export const createTask = (projectId: string, title: string, goal: string) =>
  request<Task>(`/projects/${projectId}/tasks`, {
    method: "POST",
    body: JSON.stringify({ title, goal }),
  });

export const getTask = (taskId: string) => request<Task>(`/tasks/${taskId}`);

// ── 共享事件 ────────────────────────────────────────────
export const listEvents = (taskId: string, after = 0, limit = 200) =>
  request<{ events: EventItem[]; next_cursor: number; has_more: boolean }>(
    `/events?task_id=${encodeURIComponent(taskId)}&after=${after}&limit=${limit}`,
  );

export async function streamTaskEvents(
  taskId: string,
  after: number,
  signal: AbortSignal,
  onEvent: (seq: number) => void,
): Promise<void> {
  const headers = new Headers();
  if (getApiToken()) headers.set("Authorization", `Bearer ${getApiToken()}`);
  const response = await fetch(
    `${BASE}/events/stream?task_id=${encodeURIComponent(taskId)}&after=${after}`,
    { headers, signal },
  );
  if (!response.ok) await throwApiError(response);
  if (!response.body) return;
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  try {
    while (true) {
      const { value, done } = await reader.read();
      buffer += decoder.decode(value, { stream: !done });
      const blocks = buffer.split("\n\n");
      buffer = blocks.pop() ?? "";
      for (const block of blocks) {
        const idLine = block.split("\n").find((line) => line.startsWith("id:"));
        const seq = Number(idLine?.slice(3).trim());
        if (Number.isFinite(seq) && seq > 0) onEvent(seq);
      }
      if (done) break;
    }
  } finally { reader.releaseLock(); }
}

// ── 产物 ────────────────────────────────────────────────

// ── 修理区独立 Codex ────────────────────────────────────
export interface DatabaseMaintenance {
  wal_bytes: number;
  checkpoint_mode: string;
  idle_interval_seconds: number;
}

export const getDatabaseMaintenance = () => request<DatabaseMaintenance>("/maintenance");

export interface CodexItem {
  id: string; type: 'agentMessage'|'commandExecution'|'fileChange'|'dynamicToolCall';
  text: string; status?: string; command?: string; exit_code?: number|null;
  changes?: {path:string; kind:unknown; diff:string}[]; truncated?:boolean;
}

export interface CodexRun {
  id:string; key:string; content:string; status:string; items:CodexItem[]; turn:string|null;
  error:string; created:string; updated:string; model:string; actual_model:string; effort?:string; actual_effort?:string; phase:string; activity:string; error_code:string; truncated:boolean;
  has_process:boolean; detail_loaded:boolean; controls:{id:string;key:string;content:string;status:string;created:string}[];
}

export interface CodexHistory {
  runs:CodexRun[]; thread_id:string|null; busy_elsewhere:boolean; history_limited:boolean; next_before:string|null;
}

export interface CodexConnection {
  available:boolean; logged_in:boolean; work_root:string; branch:string;
  model:string; memory:string; publish_allowed:boolean; selected_model:string; selected_effort?:string;
  models:{id:string;name:string;is_default:boolean;reasoning_efforts?:string[];default_reasoning_effort?:string}[]; account_state:string; checking:boolean; catalog_error:string; checked_at:string|null; heartbeat:string;
}

export const codexStatus = () => request<CodexConnection>('/workspace/codex/status');

export const codexHistory = (task:string,before?:string) => request<CodexHistory>(`/workspace/codex/tasks/${encodeURIComponent(task)}${before?'?'+new URLSearchParams({before}):''}`);

export const codexDetail = (task:string,run:string) => request<CodexRun>(`/workspace/codex/tasks/${encodeURIComponent(task)}/turns/${encodeURIComponent(run)}`);

export const codexSelectModel = (model:string) => request<{selected_model:string;selected_effort?:string}>('/workspace/codex/model',{method:'PUT',body:JSON.stringify({model})});

export const codexSelectEffort = (model:string,effort:string) => request<{selected_model:string;selected_effort:string}>('/workspace/codex/reasoning-effort',{method:'PUT',body:JSON.stringify({model,effort})});

export const codexRefreshModels = () => request<CodexConnection>('/workspace/codex/models/refresh',{method:'POST'});

export const codexSteer = (task:string,run:string,content:string,key:string) => request<{id:string;status:string}>(`/workspace/codex/tasks/${encodeURIComponent(task)}/turns/${encodeURIComponent(run)}/steer`,{method:'POST',body:JSON.stringify({content,idempotency_key:key})});

export const codexSend = (task:string, content:string, key:string) => request<{run_id:string;created:boolean}>(
  `/workspace/codex/tasks/${encodeURIComponent(task)}/turns`,{method:'POST',body:JSON.stringify({content,idempotency_key:key})});

export const codexStop = (task:string, run:string) => request<{requested:boolean}>(
  `/workspace/codex/tasks/${encodeURIComponent(task)}/turns/${encodeURIComponent(run)}/stop`,{method:'POST'});
