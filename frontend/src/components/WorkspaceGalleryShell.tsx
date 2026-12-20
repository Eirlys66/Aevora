import { useCallback, useEffect, useRef, useState } from "react";
import { listDailyPersonas } from "../api/personas";
import type { DailyPersona } from "../api/personas";
import { issueGalleryViewTicket, listStudioGallery } from "../api/studio";
import type { GalleryItem, ViewTicket } from "../api/studio";
import { errorMessage } from "../format";
import "./WorkspaceShells.css";

export default function WorkspaceGalleryShell() {
  const [personas, setPersonas] = useState<DailyPersona[]>([]);
  const [personaFilter, setPersonaFilter] = useState("all");
  const [kindFilter, setKindFilter] = useState("all");
  const [sortBy, setSortBy] = useState("updated_desc");
  const [items, setItems] = useState<GalleryItem[]>([]);
  const [activeItem, setActiveItem] = useState<GalleryItem | null>(null);
  const [ticket, setTicket] = useState<ViewTicket | null>(null);
  const [fullscreen, setFullscreen] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    listDailyPersonas().then((p) => { if (active) setPersonas(p); }).catch(() => {});
    return () => { active = false; };
  }, []);

  const gallerySeqRef = useRef(0);
  const openSeqRef = useRef(0);

  const loadGallery = useCallback(async () => {
    const seq = ++gallerySeqRef.current;
    try {
      const res = await listStudioGallery({ persona_id: personaFilter, kind: kindFilter, sort: sortBy });
      if (gallerySeqRef.current !== seq) return;
      setItems(res.items);
    } catch (err) {
      if (gallerySeqRef.current !== seq) return;
      setError(errorMessage(err));
    }
  }, [personaFilter, kindFilter, sortBy]);

  useEffect(() => {
    void loadGallery();
  }, [loadGallery]);

  const openItem = async (item: GalleryItem) => {
    const seq = ++openSeqRef.current;
    setError(null);
    try {
      const t = await issueGalleryViewTicket(item.id);
      if (openSeqRef.current !== seq) return;
      setActiveItem(item);
      setTicket(t);
    } catch (err) {
      if (openSeqRef.current !== seq) return;
      setError(errorMessage(err));
    }
  };

  return (
    <section className="gallery-shell" aria-label="作品馆">
      <div className="gallery-toolbar">
        <div>
          <strong>作品馆</strong>
          <span className="muted small" style={{ marginLeft: 8 }}>Aevora 私有展示范围</span>
        </div>
        <div className="gallery-filters">
          <select aria-label="按人格筛选" value={personaFilter} onChange={(e) => setPersonaFilter(e.target.value)}>
            <option value="all">全部人格</option>
            {personas.map((p) => <option key={p.id} value={p.id}>{p.label}</option>)}
          </select>
          <select aria-label="按类型筛选" value={kindFilter} onChange={(e) => setKindFilter(e.target.value)}>
            <option value="all">全部类型</option>
            <option value="web">网页</option>
            <option value="interactive">互动场景</option>
            <option value="animation">动画</option>
            <option value="game">小游戏</option>
            <option value="tool">实用工具</option>
            <option value="ebook">电子书</option>
            <option value="visualization">可视化</option>
          </select>
          <select aria-label="排序方式" value={sortBy} onChange={(e) => setSortBy(e.target.value)}>
            <option value="updated_desc">最近更新</option>
            <option value="updated_asc">最早更新</option>
          </select>
        </div>
      </div>

      {error && <div className="studio-notice">{error}</div>}

      {items.length === 0 ? (
        <div className="workspace-empty-card">
          <h3>暂时还没有展示中的作品</h3>
          <p>人格在工作室完成制作、验收并选择展示后，作品会以隔离来源在此开放浏览，支持全屏与移动端查看。</p>
        </div>
      ) : (
        <div className="gallery-grid">
          {items.map((item) => (
            <article key={item.id} className="gallery-card" onClick={() => void openItem(item)}>
              <div className="gallery-card-head">
                <strong>{item.title}</strong>
                <span className="studio-badge">{item.kind}</span>
              </div>
              <p className="muted small">{item.persona_label} · v{item.published_version_no} · {item.updated_at.slice(0, 10)}</p>
              {item.summary && <p className="small">{item.summary}</p>}
            </article>
          ))}
        </div>
      )}

      {activeItem && ticket && (
        <div className={`gallery-viewer-overlay${fullscreen ? " fullscreen" : ""}`} role="dialog" aria-label={activeItem.title}>
          <div className="gallery-viewer-bar">
            <strong>{activeItem.title} · {activeItem.persona_label}</strong>
            <div style={{ display: "flex", gap: 8 }}>
              <button type="button" className="btn tiny ghost" onClick={() => setFullscreen((v) => !v)}>
                {fullscreen ? "退出全屏" : "全屏"}
              </button>
              <button type="button" className="btn tiny" onClick={() => { setActiveItem(null); setTicket(null); setFullscreen(false); }}>
                关闭
              </button>
            </div>
          </div>
          <iframe
            className="gallery-viewer-iframe"
            title={activeItem.title}
            src={ticket.url}
            sandbox="allow-scripts"
            referrerPolicy="no-referrer"
          />
        </div>
      )}
    </section>
  );
}
