import { useCallback, useEffect, useState } from "react";
import { getStudioShareCard, issueGalleryViewTicket } from "../api/studio";
import type { StudioShareCardInfo, ViewTicket } from "../api/studio";
import "./WorkspaceShells.css";

const CARD_TTL_MS = 10_000;
const REVALIDATE_DEBOUNCE_MS = 1_500;

interface CacheEntry {
  data: StudioShareCardInfo;
  fetchedAt: number;
}

const cardCache = new Map<string, CacheEntry>();
const inFlightRequests = new Map<string, Promise<StudioShareCardInfo>>();
const subscribers = new Map<string, Set<(info: StudioShareCardInfo) => void>>();

function notifySubscribers(creationId: string, info: StudioShareCardInfo) {
  const subs = subscribers.get(creationId);
  if (!subs) return;
  for (const fn of subs) fn(info);
}

export function fetchStudioShareCardShared(
  creationId: string,
  opts?: { force?: boolean },
): Promise<StudioShareCardInfo> {
  const now = Date.now();
  const cached = cardCache.get(creationId);
  if (!opts?.force && cached && now - cached.fetchedAt < CARD_TTL_MS) {
    return Promise.resolve(cached.data);
  }
  const existing = inFlightRequests.get(creationId);
  if (existing) return existing;

  const req = getStudioShareCard(creationId)
    .then((res) => {
      cardCache.set(creationId, { data: res, fetchedAt: Date.now() });
      notifySubscribers(creationId, res);
      return res;
    })
    .catch(() => {
      const fallback: StudioShareCardInfo = { id: creationId, available: false, reason: "暂无法读取作品状态" };
      cardCache.set(creationId, { data: fallback, fetchedAt: Date.now() });
      notifySubscribers(creationId, fallback);
      return fallback;
    })
    .finally(() => {
      inFlightRequests.delete(creationId);
    });
  inFlightRequests.set(creationId, req);
  return req;
}

/** Notify all mounted cards for a creation to revalidate immediately (e.g. after unpublish/rollback). */
export function invalidateStudioShareCard(creationId: string): void {
  cardCache.delete(creationId);
  if (subscribers.get(creationId)?.size) {
    void fetchStudioShareCardShared(creationId, { force: true });
  }
}

export default function StudioShareCard({ creationId }: { creationId: string }) {
  const [card, setCard] = useState<StudioShareCardInfo | null>(() => cardCache.get(creationId)?.data ?? null);
  const [ticket, setTicket] = useState<ViewTicket | null>(null);
  const [fullscreen, setFullscreen] = useState(false);

  const refresh = useCallback((force = false) => {
    void fetchStudioShareCardShared(creationId, { force });
  }, [creationId]);

  useEffect(() => {
    let subs = subscribers.get(creationId);
    if (!subs) {
      subs = new Set();
      subscribers.set(creationId, subs);
    }
    const onUpdate = (info: StudioShareCardInfo) => {
      setCard(info);
      if (!info.available) {
        setTicket(null);
        setFullscreen(false);
      }
    };
    subs.add(onUpdate);
    refresh(false);

    let lastWake = 0;
    const onReactivate = () => {
      if (document.visibilityState === "hidden") return;
      const now = Date.now();
      if (now - lastWake < REVALIDATE_DEBOUNCE_MS) return;
      lastWake = now;
      refresh(true);
    };
    window.addEventListener("focus", onReactivate);
    document.addEventListener("visibilitychange", onReactivate);
    return () => {
      subs?.delete(onUpdate);
      if (subs && subs.size === 0) subscribers.delete(creationId);
      window.removeEventListener("focus", onReactivate);
      document.removeEventListener("visibilitychange", onReactivate);
    };
  }, [creationId, refresh]);

  if (!card) {
    return <div className="studio-share-card muted small">正在读取作品卡片…</div>;
  }

  if (!card.available) {
    return (
      <div className="studio-share-card unavailable">
        <strong>作品卡片不可用</strong>
        <span className="muted small">{card.reason || "该作品已撤下或暂不可用"}</span>
      </div>
    );
  }

  const handleOpen = async () => {
    try {
      const latest = await fetchStudioShareCardShared(creationId, { force: true });
      if (!latest.available) return;
      setTicket(await issueGalleryViewTicket(creationId));
    } catch {
      const unavailable: StudioShareCardInfo = { id: creationId, available: false, reason: "该作品已撤下或暂不可用" };
      cardCache.set(creationId, { data: unavailable, fetchedAt: Date.now() });
      notifySubscribers(creationId, unavailable);
    }
  };

  return (
    <>
      <button type="button" className="studio-share-card" onClick={() => void handleOpen()}>
        <div className="gallery-card-head">
          <strong>{card.title}</strong>
          <span className="studio-badge">{card.kind} · v{card.published_version_no}</span>
        </div>
        <span className="muted small">{card.persona_label} · 点击在隔离沙盒中打开</span>
        {card.summary && <span className="small">{card.summary}</span>}
      </button>

      {ticket && (
        <div className={`gallery-viewer-overlay${fullscreen ? " fullscreen" : ""}`} role="dialog" aria-label={card.title || "作品预览"}>
          <div className="gallery-viewer-bar">
            <strong>{card.title} · {card.persona_label}</strong>
            <div style={{ display: "flex", gap: 8 }}>
              <button type="button" className="btn tiny ghost" onClick={() => setFullscreen((v) => !v)}>
                {fullscreen ? "退出全屏" : "全屏"}
              </button>
              <button type="button" className="btn tiny" onClick={() => { setTicket(null); setFullscreen(false); }}>
                关闭
              </button>
            </div>
          </div>
          <iframe
            className="gallery-viewer-iframe"
            title={card.title || "作品"}
            src={ticket.url}
            sandbox="allow-scripts"
            referrerPolicy="no-referrer"
          />
        </div>
      )}
    </>
  );
}
