export function formatTime(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleString("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}

export function shortId(id: string): string {
  return id.length > 12 ? `${id.slice(0, 8)}…` : id;
}

/** 字节数 → 人能读的大小。二进制单位，与后端的 25 MiB 上限对齐。 */
export function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) return "—";
  if (bytes < 1024) return `${bytes} B`;
  const units = ["KiB", "MiB", "GiB"];
  let value = bytes / 1024;
  let index = 0;
  while (value >= 1024 && index < units.length - 1) {
    value /= 1024;
    index += 1;
  }
  return `${value < 10 ? value.toFixed(1) : Math.round(value)} ${units[index]}`;
}

/** 事件类型 → 中文标签。未知类型原样显示，不隐藏。 */
const EVENT_LABELS: Record<string, string> = {
  "project.created": "项目已创建",
  "project.updated": "项目已更新",
  "task.created": "任务已创建",
  "task.phase_changed": "任务阶段变化",
  "message.created": "新消息",
  "proposal.created": "提交了新提案",
  "proposal.confirmed": "提案已确认",
  "proposal.superseded": "提案被新版本取代",
  "authorization.granted": "已授予授权",
  "authorization.invalidated": "授权已失效",
  "authorization.default_consent_daily_ack": "默认同意·每日首次确认",
  "job.enqueued": "作业已入队",
  "job.leased": "作业已被 Worker 领取",
  "job.status_changed": "作业状态变化",
  "job.cancel_requested": "请求取消作业",
  "job.verification_recorded": "作业已核实结案",
  "job.verification_revised": "核实结论被改判",
  "artifact.created": "新增文件/产物",
};

export function eventLabel(type: string): string {
  return EVENT_LABELS[type] ?? type;
}

const PHASE_LABELS: Record<string, string> = {
  discussion: "讨论中",
  proposal: "待确认提案",
  authorized: "已授权",
  executing: "执行中",
  awaiting_review: "待验收",
  accepted: "已验收",
  failed: "失败",
  needs_verification: "待核实",
  cancelled: "已取消",
};

export function phaseLabel(phase: string): string {
  return PHASE_LABELS[phase] ?? phase;
}

export function errorMessage(error: unknown): string {
  if (error instanceof Error) return error.message;
  return String(error);
}
