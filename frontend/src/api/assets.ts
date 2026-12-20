/** Daily media, album and workspace artifact uploads. */
import { BASE, getApiToken, request, throwApiError } from "./client";

/** 消息上的一条附件引用（元数据不含存储路径）。 */
export interface DailyMessageAsset {
  source_message_id: string | null;
  assistant_message_id: string | null;
  asset_id: string;
  ordinal: number;
  purpose: string;
  kind: "image" | "file";
  mime_type: string;
  sha256: string;
  original_filename: string | null;
  size_bytes: number;
  extraction_status: string;
}

/** 相册列表里的一条图片资源（kind=image、已被消息引用）。 */
export interface DailyAlbumItem {
  binding_id?: string;
  caption?: string;
  sent_at?: string;
  id: string;
  conversation_id: string;
  kind: "image";
  origin: "user_upload" | "model_generated";
  mime_type: string;
  sha256: string;
  original_filename: string | null;
  size_bytes: number;
  extraction_status: string;
  created_at: string;
  /** 来源定位：该资源绑定到的回合与消息（「回到来源消息」用）。 */
  turn_id: string | null;
  source_message_id: string | null;
  assistant_message_id: string | null;
}

/** 日常区资源行元数据（daily_assets 序列化；不含存储路径）。 */
export interface DailyAssetMeta {
  id: string;
  conversation_id: string;
  kind: "image" | "file";
  origin: "user_upload" | "model_generated";
  mime_type: string;
  sha256: string;
  original_filename: string | null;
  size_bytes: number;
  extraction_status: string;
  status: string;
  created_at: string;
}

/**
 * 上传一个日常区附件（图片或文件），返回资源元数据。
 *
 * 不能走 `request()`：multipart 的 boundary 必须由浏览器生成。
 * 同会话同内容由服务端幂等去重——重试上传不会产生第二份资源。
 */
export async function uploadDailyAsset(
  conversationId: string, personaId: string, kind: "image" | "file", file: File,
): Promise<DailyAssetMeta> {
  const form = new FormData();
  form.append("persona_id", personaId);
  form.append("kind", kind);
  form.append("file", file, file.name);
  const response = await fetch(
    `${BASE}/daily/conversations/${encodeURIComponent(conversationId)}/assets`,
    { method: "POST", body: form, headers: getApiToken() ? { Authorization: `Bearer ${getApiToken()}` } : {} },
  );
  if (!response.ok) await throwApiError(response);
  const body = await response.json() as { asset: DailyAssetMeta };
  return body.asset;
}

/** 读取单个资源的元数据（刷新恢复待发附件列表用）。 */
export const getDailyAssetMeta = (personaId: string, assetId: string) =>
  request<{ asset: DailyAssetMeta }>(
    `/daily/assets/${encodeURIComponent(assetId)}?persona_id=${encodeURIComponent(personaId)}`,
  ).then((r) => r.asset);

/** 日常区图片相册（分页；只含已随消息发出的图片）。 */
export const listDailyAlbum = (
  personaId: string,
  options: { conversationId?: string; origin?: "user_upload" | "model_generated"; page?: number; pageSize?: number } = {},
) => {
  const params = new URLSearchParams();
  if (options.conversationId) params.set("conversation_id", options.conversationId);
  if (options.origin) params.set("origin", options.origin);
  params.set("page", String(options.page ?? 1));
  params.set("page_size", String(options.pageSize ?? 30));
  return request<{ items: DailyAlbumItem[]; total: number; page: number; page_size: number }>(
    `/daily/personas/${encodeURIComponent(personaId)}/album?${params.toString()}`,
  );
};

/**
 * 拉取资源字节并转成 object URL（缩略图或原件）。
 *
 * `<img>` 标签没法带 Authorization 头，所以用 fetch(blob) 中转。
 * 调用方负责在组件卸载时 `URL.revokeObjectURL`。
 */
export async function fetchDailyAssetUrl(
  personaId: string, assetId: string, variant: "content" | "thumbnail" = "thumbnail",
): Promise<string> {
  const response = await fetch(
    `${BASE}/daily/assets/${encodeURIComponent(assetId)}/${variant}?persona_id=${encodeURIComponent(personaId)}`,
    { headers: getApiToken() ? { Authorization: `Bearer ${getApiToken()}` } : {} },
  );
  if (!response.ok) await throwApiError(response);
  return URL.createObjectURL(await response.blob());
}

/** 下载/打开资源原件（浏览器直接访问；鉴权由 blob 中转完成）。 */
export async function downloadDailyAsset(personaId: string, assetId: string, filename: string): Promise<void> {
  const url = await fetchDailyAssetUrl(personaId, assetId, "content");
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  anchor.click();
  URL.revokeObjectURL(url);
}

/**
 * 上传一个文件。
 *
 * 这里**不能**走 `request()`：multipart 的 Content-Type 必须由浏览器带上
 * boundary，手写 `application/json` 会让后端解析失败。文件名只当名字用，
 * 存储路径由服务端生成。
 */
