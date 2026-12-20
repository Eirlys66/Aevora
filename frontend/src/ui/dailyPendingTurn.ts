/** 刷新后接管"整理仍在进行"的轮询间隔：状态以服务端为准，完成后就地更新提示。 */
export const DISTILL_POLL_INTERVAL_MS = 2000;

export function pendingStorageKey(conversationId: string) {
  return `aevora_daily_pending:${conversationId}`;
}

export function savePendingTurn(conversationId: string, content: string, key: string, assetIds: string[], draftEdited = false, quoteKey = "") {
  try {
    window.sessionStorage.setItem(
      pendingStorageKey(conversationId),
      JSON.stringify({ content, key, assetIds, draftEdited, quoteKey }),
    );
  } catch {
    // Memory-only retry still works if browser storage is unavailable.
  }
}

export function clearPendingTurn(conversationId: string) {
  try {
    window.sessionStorage.removeItem(pendingStorageKey(conversationId));
  } catch {
    // A stale retry key is harmless after the server has completed the turn.
  }
}

export function readPendingTurn(conversationId: string) {
  try {
    const raw = window.sessionStorage.getItem(pendingStorageKey(conversationId));
    if (!raw) return null;
    const value = JSON.parse(raw) as { content?: unknown; key?: unknown; assetIds?: unknown; draftEdited?: unknown; quoteKey?: unknown };
    const assetIds = Array.isArray(value.assetIds)
      ? value.assetIds.filter((item): item is string => typeof item === "string") : [];
    return typeof value.content === "string" && typeof value.key === "string"
      ? { conversationId, content: value.content, key: value.key, assetIds, quoteKey:typeof value.quoteKey==="string"?value.quoteKey:"", draftEdited: value.draftEdited === true }
      : null;
  } catch {
    return null;
  }
}

// ── 附件（方案 §10：输入区多图预览、文件卡片、移除、失败提示、单独发送）──
