/** 现役工作区与修理区共享类型定义。 */

export interface Project {
  id: string;
  name: string;
  goal: string;
  status: string;
  work_root: string;
  created_at: string;
  updated_at: string;
  archived_at: string | null;
}

export interface Task {
  id: string;
  project_id: string;
  title: string;
  goal: string;
  done_criteria: string;
  created_at: string;
  updated_at: string;
}

export interface EventItem {
  seq: number;
  id: string;
  type: string;
  project_id: string | null;
  task_id: string | null;
  job_id: string | null;
  actor: string;
  payload: Record<string, unknown>;
  created_at: string;
}

export interface Meta {
  app: string;
  release: string;
  owner: {
    id: string;
    display_name: string;
    timezone: string;
  };
  paths: {
    root: string;
    projects: string;
    artifacts: string;
  };
}
