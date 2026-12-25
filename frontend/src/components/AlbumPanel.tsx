/**
 * 日常区图片相册（方案 §10 最低功能）。
 *
 * 分页缩略图、放大原图、按发送方筛选、会话筛选、时间、回到来源消息。
 * 只查询日常区图片，不聚合工作区产物或其他区域的资源。
 *
 * 缩略图与原图经 fetch(blob) 中转（`<img>` 无法携带 Authorization 头），
 * 每张图的 object URL 在组件卸载时统一回收。
 */
import { useCallback, useEffect, useRef, useState } from "react";
import * as api from "../api";
import type { DailyAlbumItem, DailyConversation } from "../api";
import "./AlbumPanel.css";
import AlbumSettings from "./AlbumSettings";

type Props = {
  personaId: string;
  conversations: DailyConversation[];
  onError: (message: string | null) => void;
  onJumpToMessage: (conversationId: string, messageId: string) => void;
};

const PAGE_SIZE = 24;

function formatBytes(size: number): string {
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`;
  return `${(size / 1024 / 1024).toFixed(1)} MB`;
}

export default function AlbumPanel({ personaId, conversations, onError, onJumpToMessage }: Props) {
  const [items, setItems] = useState<DailyAlbumItem[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [origin, setOrigin] = useState<"" | "user_upload" | "model_generated">("");
  const [conversationFilter, setConversationFilter] = useState("");
  const [loading, setLoading] = useState(true);
  const [lightbox, setLightbox] = useState<DailyAlbumItem | null>(null);
  const [thumbUrls, setThumbUrls] = useState<Record<string, string>>({});
  const [lightboxUrl, setLightboxUrl] = useState<string | null>(null);
  const [lightboxError, setLightboxError] = useState<string | null>(null);
  const urlsRef = useRef<string[]>([]);
  const requestedRef = useRef<Set<string>>(new Set());

  const trackUrl = useCallback((url: string) => {
    urlsRef.current.push(url);
    return url;
  }, []);

  // 列表加载
  useEffect(() => {
    let current = true;
    setLoading(true);
    api.listDailyAlbum(personaId, {
      conversationId: conversationFilter || undefined,
      origin: origin || undefined,
      page,
      pageSize: PAGE_SIZE,
    }).then((result) => {
      if (!current) return;
      setItems(result.items);
      setTotal(result.total);
      setLoading(false);
    }).catch((error) => {
      if (!current) return;
      setLoading(false);
      onError(error instanceof Error ? error.message : "相册加载失败");
    });
    return () => { current = false; };
  }, [personaId, page, origin, conversationFilter, onError]);

  // 缩略图加载：item 集合变化时为每张图取缩略图 object URL（每张只请求一次）
  useEffect(() => {
    let current = true;
    items.forEach((item) => {
      if (requestedRef.current.has(item.id)) return;
      requestedRef.current.add(item.id);
      api.fetchDailyAssetUrl(personaId, item.id, "thumbnail").then((url) => {
        if (!current) { URL.revokeObjectURL(url); return; }
        trackUrl(url);
        setThumbUrls((old) => ({ ...old, [item.id]: url }));
      }).catch(() => { /* 单张失败留占位，不打断整个相册 */ });
    });
    return () => { current = false; };
  }, [items, personaId, trackUrl]);

  // 放大原图（切换时立即清旧图避免与新配文错位，失败显式提示）
  useEffect(() => {
    if (!lightbox) { setLightboxUrl(null); setLightboxError(null); return; }
    let current = true;
    setLightboxUrl(null);
    setLightboxError(null);
    api.fetchDailyAssetUrl(personaId, lightbox.id, "content").then((url) => {
      if (!current) { URL.revokeObjectURL(url); return; }
      trackUrl(url);
      setLightboxUrl(url);
    }).catch(() => {
      if (!current) return;
      setLightboxUrl(null);
      setLightboxError("原图加载失败，请稍后重试或点击下载原图。");
    });
    return () => { current = false; };
  }, [lightbox, personaId, trackUrl]);

  // 组件卸载时回收全部 object URL
  useEffect(() => () => {
    urlsRef.current.forEach((url) => URL.revokeObjectURL(url));
    urlsRef.current = [];
  }, []);

  const pageCount = Math.max(1, Math.ceil(total / PAGE_SIZE));

  const changeFilter = (apply: () => void) => {
    apply();
    setPage(1); // 换筛选回第一页
  };

  const albumItemKey = (it: DailyAlbumItem) => it.binding_id ?? it.id;
  const lightboxIndex = lightbox ? items.findIndex((it) => albumItemKey(it) === albumItemKey(lightbox)) : -1;
  const openPrev = () => { if (lightboxIndex > 0) setLightbox(items[lightboxIndex - 1]); };
  const openNext = () => { if (lightboxIndex >= 0 && lightboxIndex < items.length - 1) setLightbox(items[lightboxIndex + 1]); };

  useEffect(() => {
    if (!lightbox) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "ArrowLeft") { event.preventDefault(); openPrev(); }
      else if (event.key === "ArrowRight") { event.preventDefault(); openNext(); }
      else if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); setLightbox(null); }
    };
    document.addEventListener("keydown", onKey, true);
    return () => document.removeEventListener("keydown", onKey, true);
  }, [lightbox, lightboxIndex, items]);

  return (
    <div className="daily-album">
      <AlbumSettings key={personaId} personaId={personaId} />
      <div className="daily-album-toolbar">
        <div className="daily-album-pills" role="group" aria-label="来源筛选">
          {([["", "全部"], ["user_upload", "我发的"], ["model_generated", "TA 发的"]] as const).map(([val, text]) => (
            <button
              key={val || "all"}
              type="button"
              className="daily-album-pill"
              aria-pressed={origin === val}
              onClick={() => changeFilter(() => setOrigin(val))}
            >
              {text}
            </button>
          ))}
        </div>
        <div className="daily-album-right">
          <select
            className="daily-select"
            value={conversationFilter}
            onChange={(event) => changeFilter(() => setConversationFilter(event.target.value))}
            aria-label="会话筛选"
          >
            <option value="">全部会话</option>
            {conversations.map((conversation) => (
              <option key={conversation.id} value={conversation.id}>
                {conversation.title || "新会话"}
              </option>
            ))}
          </select>
          <span className="daily-album-count">{total} 张图片</span>
        </div>
      </div>

      {loading ? <p className="daily-muted">加载中…</p>
        : items.length === 0 ? <p className="daily-muted daily-empty-list">相册还是空的。聊天中发送的图片会出现在这里。</p>
        : <div className="daily-album-grid">
          {items.map((item) => (
            <figure key={item.binding_id ?? item.id} className="daily-album-cell" onClick={() => setLightbox(item)}>
              {thumbUrls[item.id]
                ? <img src={thumbUrls[item.id]} alt={item.original_filename ?? "图片"} loading="lazy" />
                : <div className="daily-album-placeholder">…</div>}
              <figcaption>
                <span className={`daily-album-origin ${item.origin}`}>
                  {item.assistant_message_id ? "TA" : "我"}
                </span>
                <time>{new Date(item.sent_at ?? item.created_at).toLocaleString()}</time>
              </figcaption>
            </figure>
          ))}
        </div>}

      {pageCount > 1 && <div className="daily-album-pager">
        <button className="daily-secondary" disabled={page <= 1 || loading} onClick={() => setPage(page - 1)}>上一页</button>
        <span>{page} / {pageCount}</span>
        <button className="daily-secondary" disabled={page >= pageCount || loading} onClick={() => setPage(page + 1)}>下一页</button>
      </div>}

      {lightbox && <div
        className="daily-modal-backdrop"
        role="dialog" aria-modal="true" aria-label="查看图片"
        onMouseDown={(event) => { if (event.target === event.currentTarget) setLightbox(null); }}
      >
        <div className="daily-album-lightbox">
          <header>
            <span>
              {lightbox.assistant_message_id ? "TA 发的" : "我发的"} · {new Date(lightbox.sent_at ?? lightbox.created_at).toLocaleString()}
              {lightboxIndex >= 0 ? ` · ${lightboxIndex + 1} / ${items.length}` : ""}
            </span>
            <button className="daily-icon-btn" onClick={() => setLightbox(null)} aria-label="关闭查看大图">×</button>
          </header>
          <div className="daily-album-lightbox-stage">
            {items.length > 1 && (
              <button type="button" className="daily-album-nav is-prev" disabled={lightboxIndex <= 0} onClick={openPrev} aria-label="上一张">‹</button>
            )}
            {lightboxUrl
              ? <img src={lightboxUrl} alt={lightbox.original_filename ?? "图片"} />
              : lightboxError
                ? <p className="daily-model-error" role="alert">{lightboxError}</p>
                : <p className="daily-muted">原图加载中…</p>}
            {items.length > 1 && (
              <button type="button" className="daily-album-nav is-next" disabled={lightboxIndex < 0 || lightboxIndex >= items.length - 1} onClick={openNext} aria-label="下一张">›</button>
            )}
          </div>
          {lightbox.caption && <div className="daily-album-caption" aria-label="随图原文">{lightbox.caption}</div>}
          <footer>
            <small className="daily-muted">
              {lightbox.original_filename ? `${lightbox.original_filename} · ` : ""}
              {formatBytes(lightbox.size_bytes)} · {lightbox.mime_type}
            </small>
            <div className="daily-profile-actions">
              <button
                className="daily-secondary"
                disabled={!lightbox.source_message_id && !lightbox.assistant_message_id}
                title="在原会话中定位这条消息"
                onClick={() => {
                  const messageId = lightbox.source_message_id ?? lightbox.assistant_message_id;
                  if (!messageId) return;
                  const conversationId = lightbox.conversation_id;
                  setLightbox(null);
                  onJumpToMessage(conversationId, messageId);
                }}
              >回到来源消息</button>
              <button
                className="daily-secondary"
                onClick={() => void api.downloadDailyAsset(
                  personaId, lightbox.id, lightbox.original_filename ?? lightbox.id,
                )}
              >下载原图</button>
            </div>
          </footer>
        </div>
      </div>}
    </div>
  );
}
