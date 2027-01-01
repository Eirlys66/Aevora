import { useEffect, useState } from "react";
import type { DailyHomeCard } from "../api";
import { ChatIcon, ChatOverlay } from "./ChatChrome";
import type { DailyPanel } from "./ChatNavigation";
import "./ChatFunctionCenter.css";

type ThemeMode = "light" | "dark";

type FeatureEntry = {
  id: DailyPanel;
  label: string;
  shortLabel?: string;
  detail: string;
  group: "memory" | "persona" | "workshop";
};

const FEATURE_ENTRIES: FeatureEntry[] = [
  { id: "memoryCenter", label: "记忆总览", detail: "追溯对话如何成为记忆，查看正文与版本", group: "memory" },
  { id: "topicDigest", label: "主题摘要", detail: "查看逐渐积累的主题脉络", group: "memory" },
  { id: "greenhouse", label: "温室花房", detail: "反思心语、自我认知与核心记忆的生长车厢", group: "memory" },
  { id: "album", label: "相册", detail: "回看对话里珍藏的图片", group: "memory" },
  { id: "bookshop", label: "沿途书店", detail: "看看他想读的书和最近带回来的书", group: "memory" },
  { id: "readingRoom", label: "读书室", detail: "静读、共读与摘抄的阅读车厢", group: "memory" },
  { id: "worldbook", label: "世界书", detail: "人格设定与常驻资料", group: "persona" },
  { id: "userProfile", label: "用户近况", detail: "所有人格共享的近期生活与安排", group: "persona" },
  { id: "tools", label: "工具包", detail: "查看工具与连接配置", group: "workshop" },
  { id: "models", label: "模型配置", detail: "日常区共用的模型连接与人格绑定", group: "workshop" },
  { id: "domains", label: "域", detail: "查看与管理主题范围", group: "workshop" },
  { id: "memoryPrompts", label: "记忆提示词", detail: "全局整理要求，查看、修改与回退", group: "workshop" },
];

const ENTRY_MAP = Object.fromEntries(FEATURE_ENTRIES.map((e) => [e.id, e])) as Record<DailyPanel, FeatureEntry>;

const GROUPS: { key: FeatureEntry["group"]; title: string; subtitle: string }[] = [
  { key: "memory", title: "记忆与成长", subtitle: "时间沉淀下来的痕迹" },
  { key: "persona", title: "人格与生活", subtitle: "设定与日常近况" },
  { key: "workshop", title: "工坊与配置", subtitle: "连接、规则与提示词" },
];

type HotspotDef = {
  id: DailyPanel;
  x: number; // percentage from left
  y: number; // percentage from top
  align?: "center" | "left" | "right";
};

const STANDARD_HOTSPOTS: HotspotDef[] = [
  { id: "bookshop", x: 55, y: 49 },
  { id: "memoryCenter", x: 27.5, y: 45.2 },
  { id: "worldbook", x: 90.5, y: 39.2, align: "right" },
  { id: "greenhouse", x: 13.5, y: 60.2, align: "left" },
  { id: "tools", x: 77.5, y: 68.2 },
  { id: "album", x: 30.5, y: 92.5 },
  { id: "userProfile", x: 72.5, y: 92.5 },
];

const DEFAULT_HOTSPOTS: HotspotDef[] = [
  { id: "bookshop", x: 64, y: 71 },
  { id: "memoryCenter", x: 35, y: 61.5 },
  { id: "worldbook", x: 87, y: 63, align: "right" },
  { id: "greenhouse", x: 14, y: 69.5, align: "left" },
  { id: "tools", x: 76, y: 78 },
  { id: "album", x: 25, y: 92 },
  { id: "userProfile", x: 72, y: 94 },
];

const DOCK_IDS: DailyPanel[] = ["readingRoom", "topicDigest", "models", "domains", "memoryPrompts"];

function FeatureIcon({ id }: { id: DailyPanel }) {
  const paths: Record<DailyPanel, string> = {
    memoryCenter: "M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18ZM12 3c2.8 2.4 4.2 5.4 4.2 9s-1.4 6.6-4.2 9M12 3c-2.8 2.4-4.2 5.4-4.2 9s1.4 6.6 4.2 9M3.5 12h17",
    topicDigest: "M4 5h16M4 10h11M4 15h14M4 20h9",
    greenhouse: "M12 21v-7m0 0c0-4 3.5-7 7-7-0.4 3.8-3 7-7 7Zm0 0c0-3.2-2.6-5.5-5.8-5.8.3 3.2 2.4 5.8 5.8 5.8ZM7 21h10",
    album: "M4 5h16a1 1 0 0 1 1 1v12a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1Zm0 11 4.5-4.5 3.5 3.5 3-3 5 5M15.5 9.5h.01",
    bookshop: "M3 4h5v16H3zM9 4h4v16H9zM15 5l4-1 3 15-4 1zM4 8h3m3 8h2",
    readingRoom: "M4 5.5A2.5 2.5 0 0 1 6.5 3H12v17H6.5A2.5 2.5 0 0 0 4 22V5.5Zm16 0A2.5 2.5 0 0 0 17.5 3H12v17h5.5a2.5 2.5 0 0 1 2.5 2V5.5Z",
    worldbook: "M5 4h11a3 3 0 0 1 3 3v13H7a2 2 0 0 0-2 2V4Zm0 15a2 2 0 0 1 2-2h12M9 8h6M9 12h4",
    userProfile: "M5 6h14v12H5V6Zm0 2 7 5 7-5",
    tools: "M14.5 4.5a5 5 0 0 0-6.2 6.6L3.8 15.6a2 2 0 1 0 2.8 2.8l4.5-4.5a5 5 0 0 0 6.6-6.2l-2.6 2.6-2.8-2.8 2.2-3Z",
    models: "M12 3 4 7.5v9L12 21l8-4.5v-9L12 3Zm0 9 8-4.5M12 12v9M12 12 4 7.5",
    domains: "M4 6a2 2 0 0 1 2-2h4l2 2h6a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6Z",
    memoryPrompts: "M15.5 4.5 19.5 8.5 9 19H5v-4L15.5 4.5ZM13 7l4 4",
    reflectionReview: "M12 4v16M4 12h16",
    cognitionReview: "M12 4v16M4 12h16",
  };
  return (
    <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d={paths[id]} />
    </svg>
  );
}

function resolveCabinArt(card: DailyHomeCard | undefined, theme: ThemeMode): { src: string; isFallback: boolean; hotspots: HotspotDef[] } {
  const mode = theme === "dark" ? "dark" : "light";
  if (card === "soren") {
    return { src: `/function-center/soren-${mode}.webp`, isFallback: false, hotspots: STANDARD_HOTSPOTS };
  }
  if (card === "astar") {
    return { src: `/function-center/astar-${mode}.webp`, isFallback: false, hotspots: STANDARD_HOTSPOTS };
  }
  return { src: "/function-center/default-light.webp", isFallback: true, hotspots: DEFAULT_HOTSPOTS };
}

export function ChatFunctionCenter({
  name,
  card,
  theme = "light",
  onClose,
  onOpen,
}: {
  name?: string;
  card?: DailyHomeCard;
  theme?: ThemeMode;
  onClose: () => void;
  onOpen: (panel: DailyPanel) => void;
}) {
  const [drawerOpen, setDrawerOpen] = useState(false);
  const art = resolveCabinArt(card, theme);
  const title = name ? `${name}的车厢` : "功能中心";

  useEffect(() => {
    if (!drawerOpen) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        setDrawerOpen(false);
      }
    };
    document.addEventListener("keydown", onKeyDown, true);
    return () => document.removeEventListener("keydown", onKeyDown, true);
  }, [drawerOpen]);

  const handleSelect = (panel: DailyPanel) => {
    setDrawerOpen(false);
    onOpen(panel);
  };

  return (
    <ChatOverlay title="功能中心" onClose={onClose}>
      <div className={`fc-root${theme === "dark" ? " is-dark" : ""}${art.isFallback && theme === "dark" ? " is-fallback-dark" : ""}`}>
        <div className="fc-backdrop" style={{ backgroundImage: `url(${art.src})` }} aria-hidden="true" />

        <header className="fc-topbar">
          <button type="button" className="fc-top-btn" onClick={onClose} aria-label="返回聊天">
            <ChatIcon name="back" />
          </button>
          <div className="fc-title-wrap">
            <h2>{title}</h2>
          </div>
          <button
            type="button"
            className={`fc-top-btn fc-drawer-toggle${drawerOpen ? " is-active" : ""}`}
            onClick={() => setDrawerOpen((v) => !v)}
            aria-expanded={drawerOpen}
            aria-label="展开全部功能"
          >
            <ChatIcon name="grid" />
            <span>全部</span>
          </button>
        </header>

        <main className="fc-viewport">
          <div className="fc-stage">
            <img className="fc-art" src={art.src} alt={`${title}场景`} draggable={false} />
            <div className="fc-stage-frame" aria-hidden="true" />
            <nav className="fc-hotspots" aria-label="车厢功能入口">
              {art.hotspots.map((spot) => {
                const entry = ENTRY_MAP[spot.id];
                return (
                  <button
                    key={spot.id}
                    type="button"
                    className={`fc-hotspot${spot.align ? ` is-${spot.align}` : ""}`}
                    style={{ left: `${spot.x}%`, top: `${spot.y}%` }}
                    onClick={() => handleSelect(spot.id)}
                    title={entry.detail}
                  >
                    <span className="fc-hotspot-label">{entry.label}</span>
                  </button>
                );
              })}
            </nav>
          </div>
        </main>

        <nav className="fc-dock" aria-label="工坊与配置快捷入口">
          {DOCK_IDS.map((id) => {
            const entry = ENTRY_MAP[id];
            return (
              <button key={id} type="button" className="fc-dock-pill" onClick={() => handleSelect(id)} title={entry.detail}>
                <FeatureIcon id={id} />
                <span>{entry.label}</span>
              </button>
            );
          })}
        </nav>

        {drawerOpen && (
          <div className="fc-sheet-scrim" onMouseDown={(e) => { if (e.target === e.currentTarget) setDrawerOpen(false); }}>
            <section className="fc-sheet" role="dialog" aria-modal="true" aria-label="全部功能">
              <header className="fc-sheet-head">
                <div>
                  <h3>车厢目录</h3>
                  <p>对话之外，也在这里慢慢积累。</p>
                </div>
                <button type="button" className="fc-sheet-close" onClick={() => setDrawerOpen(false)} aria-label="关闭目录">
                  <ChatIcon name="close" />
                </button>
              </header>
              <div className="fc-sheet-body">
                {GROUPS.map((group) => {
                  const items = FEATURE_ENTRIES.filter((item) => item.group === group.key);
                  return (
                    <div key={group.key} className="fc-group">
                      <div className="fc-group-head">
                        <h4>{group.title}</h4>
                        <span>{group.subtitle}</span>
                      </div>
                      <div className="fc-card-grid">
                        {items.map((entry) => (
                          <button key={entry.id} type="button" className="fc-card" onClick={() => handleSelect(entry.id)}>
                            <span className="fc-card-icon"><FeatureIcon id={entry.id} /></span>
                            <span className="fc-card-text">
                              <strong>{entry.label}</strong>
                              <small>{entry.detail}</small>
                            </span>
                          </button>
                        ))}
                      </div>
                    </div>
                  );
                })}
              </div>
            </section>
          </div>
        )}
      </div>
    </ChatOverlay>
  );
}
