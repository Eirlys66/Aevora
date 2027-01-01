import { useState } from "react";
import type { BookWish, FulfilledBookWish } from "../../api/readingBookshop";

function formatDate(iso: string) {
  return new Date(iso).toLocaleDateString("zh-CN");
}

function UrlClue({ url }: { url: string }) {
  const [copy, setCopy] = useState("");
  async function copyUrl() {
    try {
      await navigator.clipboard.writeText(url);
      setCopy("已复制");
    } catch {
      setCopy("请长按或选中文字复制");
    }
  }
  return (
    <div className="shop-hint">
      <small>参考网址 · 未核实线索</small>
      <span dir="auto">{url}</span>
      <button type="button" className="rr-btn" onClick={copyUrl}>复制网址</button>
      {copy && <small role="status">{copy}</small>}
    </div>
  );
}

export function WishSlip({ item, onPick }: { item: BookWish; onPick: () => void }) {
  return (
    <article className="shop-slip">
      <time dateTime={item.created_at}>{formatDate(item.created_at)}</time>
      {item.title && <h4>{item.title}</h4>}
      {(item.author || item.edition) && <small>{[item.author, item.edition].filter(Boolean).join(" · ")}</small>}
      {item.reason && <p>{item.reason}</p>}
      {item.url_hint && <UrlClue url={item.url_hint} />}
      <button type="button" className="rr-btn is-primary" onClick={onPick}>替他带回来</button>
    </article>
  );
}

export function FulfilledWishSlip({
  item,
  onOpen,
}: {
  item: FulfilledBookWish;
  onOpen: (spaceId: string, bookId: string) => void;
}) {
  const metaLine = [item.author, item.edition].filter(Boolean).join(" · ");
  const dateLine = `留下 ${formatDate(item.created_at)} · 带回 ${formatDate(item.received_at)}`;
  return (
    <article className="shop-wish-fulfilled">
      <div className="shop-wish-head">
        <span className="shop-wish-badge">已带回</span>
        <small className="shop-wish-meta">{dateLine}</small>
      </div>
      {item.title && <h4>{item.title}</h4>}
      {metaLine && <small>{metaLine}</small>}
      {item.reason && <p>{item.reason}</p>}
      {item.url_hint && <UrlClue url={item.url_hint} />}
      {item.can_open && item.space_id && item.book_id ? (
        <button
          type="button"
          className="rr-btn"
          onClick={() => onOpen(item.space_id!, item.book_id!)}
        >
          打开《{item.book_title || item.title || "这本书"}》
        </button>
      ) : (
        <small className="shop-wish-meta">该书暂不可打开</small>
      )}
    </article>
  );
}
