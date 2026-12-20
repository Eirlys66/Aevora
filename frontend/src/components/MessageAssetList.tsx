import { useEffect, useRef, useState } from "react";
import * as api from "../api";
import type { DailyMessageAsset } from "../api";

/** 历史消息里的附件渲染：图片走缩略图 + 点击放大，文件显示卡片 + 下载。 */
export default function MessageAssetList({ personaId, assets }: { personaId: string; assets: DailyMessageAsset[] }) {
  const [urls, setUrls] = useState<Record<string, string>>({});
  const [lightbox, setLightbox] = useState<{url: string; name: string} | null>(null);
  const request = useRef(0);
  const urlsRef = useRef<string[]>([]);
  const containerRef = useRef<HTMLDivElement>(null);
  // Polling replaces asset objects even when their IDs are unchanged.
  const imageIdsKey = JSON.stringify(assets.filter((asset) => asset.kind === "image").map((asset) => asset.asset_id));

  useEffect(() => {
    let current = true;
    let started = false;
    const imageIds: string[] = JSON.parse(imageIdsKey);
    setUrls({});
    const load = () => {
      if (started || !current) return;
      started = true;
      imageIds.forEach((assetId) => {
        api.fetchDailyAssetUrl(personaId, assetId, "thumbnail").then((url) => {
          if (!current) { URL.revokeObjectURL(url); return; }
          urlsRef.current.push(url);
          setUrls((old) => ({ ...old, [assetId]: url }));
        }).catch(() => { /* 单张加载失败显示占位 */ });
      });
    };
    const observer = imageIds.length && typeof IntersectionObserver !== "undefined"
      ? new IntersectionObserver((entries) => {
        if (entries.some((entry) => entry.isIntersecting)) {
          observer?.disconnect();
          load();
        }
      }, { rootMargin: "300px" }) : null;
    if (observer && containerRef.current) observer.observe(containerRef.current);
    else load();
    return () => {
      current = false;
      observer?.disconnect();
      urlsRef.current.forEach((url) => URL.revokeObjectURL(url));
      urlsRef.current = [];
    };
  }, [imageIdsKey, personaId]);

  useEffect(() => {
    return () => { if (lightbox) URL.revokeObjectURL(lightbox.url); };
  }, [lightbox]);

  useEffect(() => {
    setLightbox(null);
    return () => { request.current++; };
  }, [personaId, imageIdsKey]);

  const openOriginal = (assetId: string) => {
    const sequence = ++request.current;
    api.fetchDailyAssetUrl(personaId, assetId, "content").then((url) => {
      if (sequence !== request.current) { URL.revokeObjectURL(url); return; }
      setLightbox({url, name: assets.find(a => a.asset_id === assetId)?.original_filename ?? assetId});
    }).catch(() => { /* 打不开就保持现状 */ });
  };
  const closeLightbox = () => {
    request.current++;
    setLightbox(null);
  };

  if (assets.length === 0) return null;
  return (
    <div className="daily-message-assets" ref={containerRef}>
      {assets.filter((asset) => asset.kind === "image").map((asset) => (
        <button
          key={asset.asset_id} type="button" className="daily-message-image"
          title="查看原图" onClick={() => openOriginal(asset.asset_id)}
        >
          {urls[asset.asset_id]
            ? <img src={urls[asset.asset_id]} alt={asset.original_filename ?? "图片"} loading="lazy" />
            : <span className="daily-asset-loading">…</span>}
        </button>
      ))}
      {assets.filter((asset) => asset.kind === "file").map((asset) => (
        <div key={asset.asset_id} className="daily-asset-card">
          <span className="daily-asset-icon">📄</span>
          <span className="daily-asset-name">{asset.original_filename ?? asset.asset_id}</span>
          <small>{asset.size_bytes < 1024 * 1024
            ? `${(asset.size_bytes / 1024).toFixed(1)} KB`
            : `${(asset.size_bytes / 1024 / 1024).toFixed(1)} MB`}</small>
          <button
            type="button" className="daily-icon-btn small-icon" title="下载"
            onClick={() => void api.downloadDailyAsset(
              personaId, asset.asset_id, asset.original_filename ?? asset.asset_id,
            )}
          >↓</button>
        </div>
      ))}
      {lightbox && <div
        className="daily-modal-backdrop" role="dialog" aria-modal="true" aria-label="查看图片"
        onMouseDown={(event) => { if (event.target === event.currentTarget) closeLightbox(); }}
      >
        <div className="daily-album-lightbox">
          <header><span>原图</span><button className="daily-icon-btn" onClick={closeLightbox}>×</button></header>
          <img src={lightbox.url} alt="原图" />
          <a className="daily-secondary" href={lightbox.url} download={lightbox.name}>下载原图</a>
        </div>
      </div>}
    </div>
  );
}
