/** Shared authenticated transport, error identities and request keys. */

export const BASE = "/api";

const TOKEN_KEY = "aevora_access_token";

/**
 * 生成一轮聊天的幂等键。
 *
 * `crypto.randomUUID` 只在安全上下文（HTTPS 或 localhost）里存在。自托管常用
 * `http://<局域网/Tailscale IP>` 直连，那里 `isSecureContext === false`、
 * 该函数是 undefined——直接调用会在发送函数第一行抛 TypeError，请求根本发不
 * 出去，界面表现为"点发送没反应"。此处退到 `getRandomValues` 手拼 UUID v4。
 */
export function newIdempotencyKey(): string {
  const c = globalThis.crypto;
  if (c && typeof c.randomUUID === "function") return c.randomUUID();
  if (c && typeof c.getRandomValues === "function") {
    const bytes = c.getRandomValues(new Uint8Array(16));
    bytes[6] = (bytes[6] & 0x0f) | 0x40; // version 4
    bytes[8] = (bytes[8] & 0x3f) | 0x80; // variant 10xx
    const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
  }
  // 没有 Web Crypto 的旧环境：只用于去重标识，不做加密用途。
  return `turn-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 12)}`;
}

export const getApiToken = () => window.sessionStorage.getItem(TOKEN_KEY) ?? "";

export const setApiToken = (value: string) => {
  if (value) window.sessionStorage.setItem(TOKEN_KEY, value);
  else window.sessionStorage.removeItem(TOKEN_KEY);
};

export class ApiError extends Error {
  status: number;
  code: string;
  detail: Record<string, unknown>;

  constructor(status: number, code: string, message: string, detail: Record<string, unknown>) {
    super(message);
    this.status = status;
    this.code = code;
    this.detail = detail;
  }
}


/** 已积累足够的未整理对话：聊天提交被挡回，先蒸馏再重发（草稿与幂等键仍在）。 */
export class DistillationRequired extends Error {
  detail: Record<string, unknown>;

  constructor(message: string, detail: Record<string, unknown>) {
    super(message);
    this.detail = detail;
  }
}

/** 把非 2xx 响应翻成异常。普通 JSON 请求与上传共用，避免两处语义漂移。 */
export async function throwApiError(response: Response): Promise<never> {
  const text = await response.text();
  let data: Record<string, unknown> = {};
  try {
    const parsed: unknown = text ? JSON.parse(text) : {};
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) data = parsed as Record<string, unknown>;
  } catch { /* Gateways may return HTML or truncated JSON. Keep the HTTP error. */ }
  const error = (data.error && typeof data.error === "object" ? data.error : {}) as Record<string, unknown>;
  if (!error.code && Array.isArray(data.detail)) {
    // Keep field paths and validation messages, never the echoed input/ctx payload.
    const fields = data.detail.filter((item) => item && typeof item === "object").map((item) => ({
      field: Array.isArray(item.loc) ? item.loc.filter((part: unknown) => typeof part === "string" || typeof part === "number").join(".") : "",
      message: typeof item.msg === "string" ? item.msg : "输入不合法",
    }));
    throw new ApiError(response.status, "validation_error",
      fields.map((item) => `${item.field}: ${item.message}`).join("；") || "输入不合法", { fields });
  }
  const detail = (error.detail ?? {}) as Record<string, unknown>;

  if (error.code === "distillation_required") {
    throw new DistillationRequired(
      String(error.message ?? "需要先整理记忆"),
      detail,
    );
  }
  throw new ApiError(
    response.status,
    String(error.code ?? "http_error"),
    String(error.message ?? (response.statusText || `HTTP ${response.status}`)),
    detail,
  );
}

export async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const headers = new Headers(init?.headers);
  if (init?.body && !headers.has("Content-Type")) headers.set("Content-Type", "application/json");
  const token = getApiToken();
  if (token) headers.set("Authorization", `Bearer ${token}`);
  const response = await fetch(`${BASE}${path}`, {
    ...init,
    headers,
  });

  if (response.status === 204) {
    return undefined as T;
  }

  if (!response.ok) {
    await throwApiError(response);
  }

  const text = await response.text();
  return (text ? JSON.parse(text) : {}) as T;
}

export const getAccessStatus = () => request<{ token_required: boolean }>("/access");
