import { useEffect, useRef, type ReactNode } from "react";
import type { DailyHomeCard } from "../api";

export function ChatIcon({ name }: { name: "menu" | "close" | "back" | "plus" | "settings" | "grid" | "chevron" | "star" | "image" | "file" | "send" | "recall" | "tools" }) {
  const paths = {
    menu: "M4 6h16M4 12h10M4 18h16", close: "m6 6 12 12M6 18 18 6",
    back: "m14 5-7 7 7 7M7 12h14", plus: "M12 4v16M4 12h16",
    settings: "M9 3h6l1 3 3 1 2 5-2 5-3 1-1 3H9l-1-3-3-1-2-5 2-5 3-1 1-3ZM12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8",
    grid: "M4 4h6v6H4ZM14 4h6v6h-6ZM4 14h6v6H4ZM14 14h6v6h-6Z",
    chevron: "m9 5 7 7-7 7", star: "m12 2 2.6 7.4L22 12l-7.4 2.6L12 22l-2.6-7.4L2 12l7.4-2.6Z",
    image: "M3 4h18v16H3ZM3 16l5-5 4 4 3-3 6 6M15 8h.01",
    file: "m8 13 6-6a3 3 0 0 1 4 4l-8 8a5 5 0 0 1-7-7l9-9",
    send: "M12 20V4m-7 7 7-7 7 7",
    tools: "M14 4a6 6 0 0 0-7 8L3 16a3 3 0 0 0 4 4l5-5a6 6 0 0 0 8-7l-4 4-4-4 4-4Z",
    recall: "M13 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h3M13 3v5h5M13 3l5 5v3M8 11h5M8 14h2m6-1 1.4 3.6L21 18l-3.6 1.4L16 23l-1.4-3.6L11 18l3.6-1.4Z",
  };
  return <svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" strokeWidth="1.35" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d={paths[name]} /></svg>;
}

export function ChatAvatar({ card, label, className = "" }: { card?: DailyHomeCard; label?: string; className?: string }) {
  return <span className={`chat-avatar ${className}`} aria-hidden="true">{card
    ? <img src={`/daily-home/${card}-character.webp`} alt="" /> : (label?.slice(0, 1) || "✦")}</span>;
}

/** One focus scope for the drawer and in-chat pages; restores the invoking control. */
export function ChatOverlay({ children, title, onClose, drawer = false }: { children: ReactNode; title: string; onClose: () => void; drawer?: boolean }) {
  const root = useRef<HTMLDivElement>(null);
  const close = useRef(onClose); close.current = onClose;
  const start = useRef<{ x: number; y: number } | null>(null);
  useEffect(() => {
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const el = root.current!;
    const scopes = Array.from(document.querySelectorAll<HTMLElement>(".chat-main, .chat-page-layer"))
      .filter((node) => !node.contains(el) && !el.contains(node));
    const original = scopes.map((node) => node.inert);
    scopes.forEach((node) => { node.inert = true; });
    el.focus();
    const key = (event: KeyboardEvent) => {
      if (event.defaultPrevented || el.closest("[inert]") || document.querySelector("dialog[open]")) return;
      if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); close.current(); }
      if (event.key !== "Tab") return;
      const items = Array.from(el.querySelectorAll<HTMLElement>("button:not(:disabled), a[href], input:not(:disabled), select:not(:disabled), textarea:not(:disabled), summary, [tabindex='0']"))
        .filter((node) => node.getClientRects().length > 0 && !node.closest("[inert]"));
      const first = items[0], last = items[items.length - 1];
      if (!first) { event.preventDefault(); el.focus(); }
      else if (event.shiftKey && (document.activeElement === first || !el.contains(document.activeElement) || document.activeElement === el)) { event.preventDefault(); last.focus(); }
      else if (!event.shiftKey && (document.activeElement === last || !el.contains(document.activeElement) || document.activeElement === el)) { event.preventDefault(); first.focus(); }
    };
    document.addEventListener("keydown", key);
    return () => { document.removeEventListener("keydown", key); scopes.forEach((node, i) => { node.inert = original[i]; }); if (previous?.isConnected && !previous.closest("[inert]")) previous.focus(); };
  }, []);
  return <div className={drawer ? "chat-overlay chat-drawer-layer" : "chat-overlay chat-page-layer"}
    onMouseDown={(event) => { if (event.target === event.currentTarget) onClose(); }}>
    <div className={drawer ? "chat-drawer" : "chat-page"} role="dialog" aria-modal="true" aria-label={title} tabIndex={-1} ref={root}
      onTouchStart={drawer ? (event) => { const point = event.touches[0]; start.current = { x: point.clientX, y: point.clientY }; } : undefined}
      onTouchEnd={drawer ? (event) => { const point = event.changedTouches[0], origin = start.current; start.current = null;
        if (origin && point.clientX - origin.x < -65 && Math.abs(point.clientY - origin.y) < 55) onClose(); } : undefined}>
      {children}
    </div>
  </div>;
}
