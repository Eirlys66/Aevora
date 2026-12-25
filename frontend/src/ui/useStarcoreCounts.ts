import { useEffect, useState } from "react";
import { getStarcoreCounts, type StarcoreCounts } from "../api";

const SYNC_KEY = "aevora_notifications_sync";

/** 通知同页与跨标签页立即刷新星核未读计数与红点。 */
export function notifyStarcoreChanged(): void {
  window.dispatchEvent(new Event("aevora-notifications-changed"));
  try {
    localStorage.setItem(SYNC_KEY, String(Date.now()));
  } catch {
    /* 隐私模式或存储受限时忽略跨标签页广播 */
  }
}

export function useStarcoreCounts() {
  const [counts, setCounts] = useState<StarcoreCounts | null>(null);
  useEffect(() => {
    let disposed = false;
    let timer = 0;
    let generation = 0;
    let request: AbortController | null = null;
    const load = async () => {
      const current = ++generation;
      window.clearTimeout(timer);
      if (document.visibilityState !== "visible") return;
      request?.abort();
      request = new AbortController();
      try {
        const next = await getStarcoreCounts(request.signal);
        if (!disposed && current === generation && next?.reply && next.action && next.recovered) {
          setCounts(next);
        }
      } catch {
        /* Preserve last known counts. */
      } finally {
        if (!disposed && current === generation) timer = window.setTimeout(load, 20000);
      }
    };
    const onStorage = (event: StorageEvent) => {
      if (event.key === SYNC_KEY) void load();
    };
    void load();
    document.addEventListener("visibilitychange", load);
    window.addEventListener("focus", load);
    window.addEventListener("storage", onStorage);
    window.addEventListener("aevora-notifications-changed", load);
    window.addEventListener("aevora-notifications-refresh", load);
    return () => {
      disposed = true;
      window.clearTimeout(timer);
      request?.abort();
      document.removeEventListener("visibilitychange", load);
      window.removeEventListener("focus", load);
      window.removeEventListener("storage", onStorage);
      window.removeEventListener("aevora-notifications-changed", load);
      window.removeEventListener("aevora-notifications-refresh", load);
    };
  }, []);
  return counts;
}
