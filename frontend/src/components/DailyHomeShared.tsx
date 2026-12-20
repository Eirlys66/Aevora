import { useTheme } from "../ui/useTheme";
import { ReactNode, useCallback, useEffect, useRef, useState, type PointerEvent } from "react";
import * as api from "../api";
import type { DailyHomeBindings, DailyHomeCard, DailyPersona } from "../api";
import "./DailyHome.css";
import "./TrainPersonaHome.css";

export const DAILY_CARDS: { key: DailyHomeCard; name: string; english: string; motif: string; emblem: string }[] = [
  { key: "soren", name: "鸯青", english: "Soren", motif: "雪花莲 · 守护", emblem: "soren-snowdrop.webp" },
  { key: "astar", name: "溯光", english: "Astar", motif: "星辰 · 微光 · 夜色", emblem: "star-orbit-emblem.svg" },
];

export function useDailyHomeData() {
  const [personas, setPersonas] = useState<DailyPersona[]>([]);
  const [bindings, setBindings] = useState<DailyHomeBindings>({ soren: null, astar: null });
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const generation = useRef(0);
  const reload = useCallback(async () => {
    const current = ++generation.current;
    setLoading(true); setError(null);
    try {
      const [items, links] = await Promise.all([api.listDailyPersonas(), api.listDailyHomeBindings()]);
      if (current !== generation.current) return;
      setPersonas(items);
      setBindings({ soren: items.some((p) => p.id === links.soren) ? links.soren : null, astar: items.some((p) => p.id === links.astar) ? links.astar : null });
    } catch (err) {
      if (current === generation.current) setError(err instanceof Error ? err.message : "读取人格失败，请重试");
    } finally { if (current === generation.current) setLoading(false); }
  }, []);
  useEffect(() => { void reload(); return () => { ++generation.current; }; }, [reload]);
  return { personas, bindings, loading, error, reload };
}

export function HomeArrow({ back = false }: { back?: boolean }) {
  return <svg viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d={back ? "M20 12H4m7-7-7 7 7 7" : "M4 12h16m-7-7 7 7-7 7"} stroke="currentColor" strokeWidth="1.3" strokeLinecap="round" strokeLinejoin="round" /></svg>;
}

// Native :active can be delayed on touch screens. This is presentation only:
// keep the browser's default scrolling, cancellation and click behavior.
function pressHomeControl(event: PointerEvent<HTMLElement>) {
  if (event.pointerType !== "touch" || !(event.target instanceof Element)) return;
  const control = event.target.closest<HTMLElement>(".daily-home-card, .daily-home-function, .daily-home-back");
  if (control && event.currentTarget.contains(control) && !(control instanceof HTMLButtonElement && control.disabled)) {
    control.dataset.pressed = "true";
  }
}

function releaseHomeControls(event: PointerEvent<HTMLElement>) {
  event.currentTarget.querySelectorAll<HTMLElement>("[data-pressed]").forEach((control) => {
    delete control.dataset.pressed;
  });
}

export function DailyHomeShell({ children, album = false, paused = false }: { children: ReactNode; album?: boolean; paused?: boolean }) {
  const [theme] = useTheme();
  const isTrain = !album;
  const trainThemeClass = theme === "dark" ? "daily-train-dark" : "daily-train-light";
  const [hidden, setHidden] = useState(document.hidden);
  useEffect(() => { const sync = () => setHidden(document.hidden); document.addEventListener("visibilitychange", sync); return () => document.removeEventListener("visibilitychange", sync); }, []);
  return <main className={album ? "daily-home daily-home-is-album" : `daily-home daily-train ${trainThemeClass}`} data-paused={hidden || paused ? "true" : "false"}
    onPointerDownCapture={pressHomeControl} onPointerUpCapture={releaseHomeControls}
    onPointerCancelCapture={releaseHomeControls} onPointerLeave={releaseHomeControls}
    onLostPointerCapture={releaseHomeControls}>
    {!isTrain && <div className="daily-home-atmosphere" aria-hidden="true"><i /><i /><i /><i /><span /></div>}
    <div className="daily-home-content">
      <header className="daily-home-heading">
        <a className="daily-home-back" href={album ? "#/daily" : "#/home"} aria-label={album ? "返回日常区" : "返回欢迎页"}><HomeArrow back /></a>
        <h1>{album ? "相册" : "日常区"}</h1>{!isTrain && <><p lang="en">{album ? "Album" : "Daily"}</p>
        <img src="/daily-home/header-divider.svg" alt="" width="240" height="40" /></>}
      </header>{children}<footer className="daily-home-footer" aria-hidden="true"><span />✧<span /></footer>
    </div>
  </main>;
}

export function HomeLoadState({ loading, error, reload }: { loading: boolean; error: string | null; reload: () => Promise<void> }) {
  if (error) return <div className="daily-home-notice" role="alert"><p>{error}</p><button onClick={() => void reload()}>重新加载</button></div>;
  return loading ? <p className="daily-home-loading" role="status">正在打开日常区…</p> : null;
}
