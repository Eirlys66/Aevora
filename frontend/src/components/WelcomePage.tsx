import { useStarcoreCounts } from "../ui/useStarcoreCounts";
import { useEffect, useRef, useState, type PointerEvent } from "react";
import "./WelcomePage.css";
import AppearancePanel from "../ui/AppearancePanel";

type ConstructionArea = "创作区";

// Give touch presses immediate feedback without depending on delayed :active.
function pressCard(event: PointerEvent<HTMLElement>) {
  if (event.pointerType !== "touch" || !(event.target instanceof Element)) return;
  const card = event.target.closest<HTMLElement>(".welcome-starcore, .welcome-portal");
  if (card && event.currentTarget.contains(card)) card.dataset.pressed = "true";
}

function releaseCards(event: PointerEvent<HTMLElement>) {
  event.currentTarget.querySelectorAll<HTMLElement>("[data-pressed]").forEach(card => {
    delete card.dataset.pressed;
  });
}

function Arrow() {
  return <svg viewBox="0 0 24 24" fill="none" aria-hidden="true">
    <path d="M4 12h15m-6-6 6 6-6 6" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" strokeLinejoin="round" />
  </svg>;
}

export default function WelcomePage() {
  const notices = useStarcoreCounts();
  const [construction, setConstruction] = useState<ConstructionArea | null>(null);
  const [appearanceOpen, setAppearanceOpen] = useState(false);
  const [documentHidden, setDocumentHidden] = useState(() => document.hidden);
  const dialogRef = useRef<HTMLDialogElement>(null);

  useEffect(() => {
    const syncVisibility = () => setDocumentHidden(document.hidden);
    document.addEventListener("visibilitychange", syncVisibility);
    return () => document.removeEventListener("visibilitychange", syncVisibility);
  }, []);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (construction && !dialog.open) dialog.showModal();
    if (!construction && dialog.open) dialog.close();
  }, [construction]);

  return (
    <main className="welcome-page" data-motion-paused={documentHidden || construction !== null || appearanceOpen}>
      <div className="welcome-content">
        <button type="button" className="welcome-appearance-entry" aria-haspopup="dialog" onClick={() => setAppearanceOpen(true)}>
          <svg viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="M12 3a9 9 0 1 0 9 9 9 9 0 0 0-9-9Z" stroke="currentColor" strokeWidth="1.3" /><path d="M12 3a9 9 0 0 1 0 18Z" fill="currentColor" opacity=".35" /></svg>
          外观
        </button>
        <header className="welcome-intro">
          <div className="welcome-meteor-field" aria-hidden="true">
            {[1, 2, 3, 4, 5].map((number) => <span key={number} className={`welcome-meteor welcome-meteor-${number} welcome-motion`} />)}
          </div>
          <div className="welcome-lettering-wrap">
            <img className="welcome-lettering" src="/welcome/user-supplied-lettering.webp" alt="" aria-hidden="true" width="1774" height="887" fetchPriority="high" />
          </div>
          <div className="welcome-visually-hidden">
            <h1>Aevora</h1>
            <p>让过去有归处，让未来有可能</p>
          </div>
        </header>

        <nav className="welcome-portals" aria-label="探索 Aevora"
          onPointerDownCapture={pressCard} onPointerUpCapture={releaseCards}
          onPointerCancelCapture={releaseCards} onPointerLeave={releaseCards}
          onLostPointerCapture={releaseCards}>
          <a className="welcome-starcore" href="#/starcore">
            <span className="welcome-starcore-visual" aria-hidden="true">
              <img className="welcome-starcore-art" src="/welcome/starcore-overlay.webp" alt="" width="1254" height="1254" />
              <img className="welcome-starcore-glow welcome-motion" src="/welcome/starcore-overlay.webp" alt="" width="1254" height="1254" />
              <span className="welcome-starcore-aura welcome-motion" />
              <span className="welcome-starcore-orbit welcome-motion" />
            </span>
            <span className="welcome-starcore-copy">
              <span className="welcome-card-title">星核 <span className="welcome-title-star" aria-hidden="true">✦</span></span>
              <span className="welcome-starcore-subtitle">Aevora 系统动态</span>
              <span className="welcome-starcore-action"><span>{notices ? `${notices.reply.unread} 条未读回复 · ${notices.action.total} 项待处理` : "听见星光的回响"}</span><span className="welcome-arrow"><Arrow /></span></span>
            </span>
          </a>

          <a className="welcome-portal welcome-portal-daily" href="#/daily">
            <img className="welcome-portal-moon" src="/welcome/moon-cloud-overlay.webp" alt="" width="1254" height="1254" />
            <span className="welcome-portal-icon welcome-icon-daily" aria-hidden="true" />
            <span className="welcome-portal-copy">
              <span className="welcome-card-title">日常区</span>
              <span className="welcome-card-english" lang="en">Daily</span>
              <span className="welcome-card-description">对话 · 记忆 · 陪伴</span>
            </span>
            <span className="welcome-arrow"><Arrow /></span>
          </a>

          <a className="welcome-portal welcome-portal-work" href="#/workspace">
            <img className="welcome-portal-moon welcome-portal-planet-work" src="/welcome/work-ringed-planet.webp" alt="" width="1254" height="1254" />
            <span className="welcome-portal-icon welcome-icon-work" aria-hidden="true" />
            <span className="welcome-portal-copy">
              <span className="welcome-card-title">工作区</span>
              <span className="welcome-card-english" lang="en">Work</span>
              <span className="welcome-card-description">任务 · 工具 · 执行</span>
            </span>
            <span className="welcome-arrow"><Arrow /></span>
          </a>

          <button type="button" className="welcome-portal welcome-portal-creation" onClick={() => setConstruction("创作区")}>
            <img className="welcome-portal-moon welcome-portal-planet-creation" src="/welcome/creation-cloud-planet.webp" alt="" width="1254" height="1254" />
            <span className="welcome-portal-icon welcome-icon-creation" aria-hidden="true" />
            <span className="welcome-portal-copy">
              <span className="welcome-card-title">创作区</span>
              <span className="welcome-card-english" lang="en">Creation</span>
              <span className="welcome-card-description">灵感 · 故事 · 世界</span>
            </span>
            <span className="welcome-arrow"><Arrow /></span>
          </button>
        </nav>
        <footer className="welcome-footer" aria-hidden="true"><span />✧<span /></footer>
      </div>

      <div className="welcome-bottom-fog" aria-hidden="true">
        <span className="welcome-fog-wisp welcome-fog-wisp-near welcome-motion" />
        <span className="welcome-fog-wisp welcome-fog-wisp-far welcome-motion" />
      </div>

      <dialog
        ref={dialogRef}
        className="welcome-construction"
        aria-labelledby="welcome-construction-title"
        aria-describedby="welcome-construction-description"
        onClose={() => setConstruction(null)}
        onClick={(event) => { if (event.target === event.currentTarget) setConstruction(null); }}
      >
        <div className="welcome-construction-inner">
          <span className="welcome-construction-star" aria-hidden="true">✦</span>
          <h2 id="welcome-construction-title">施工中</h2>
          <p id="welcome-construction-description">{construction}正在建设中，敬请期待。</p>
          <button type="button" autoFocus onClick={() => setConstruction(null)}>知道了</button>
        </div>
      </dialog>
      {appearanceOpen && <AppearancePanel onClose={() => setAppearanceOpen(false)} />}
    </main>
  );
}
