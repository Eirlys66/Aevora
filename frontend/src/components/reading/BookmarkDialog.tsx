import { useState } from "react";
import { createReadingBookmark, type ReadingBookmark } from "../../api/readingCoread";
import { errorMessage } from "../../format";

export default function BookmarkDialog({
  spaceId,
  paraIndex,
  charOffset,
  preview,
  onCreated,
  onClose,
  onError,
}: {
  spaceId: string;
  paraIndex: number;
  charOffset: number;
  preview: string;
  onCreated: (bm: ReadingBookmark) => void;
  onClose: () => void;
  onError: (msg: string | null) => void;
}) {
  const [kind, setKind] = useState<"wait" | "note">("wait");
  const [message, setMessage] = useState("等我一起读到这里再往下翻");
  const [busy, setBusy] = useState(false);

  async function submit() {
    setBusy(true);
    try {
      const res = await createReadingBookmark(spaceId, {
        para_index: paraIndex,
        char_offset: charOffset,
        kind,
        message,
        waiting_for_kind: "persona",
      });
      onCreated(res.bookmark);
      onClose();
    } catch (e) {
      onError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="rr-modal-scrim" onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <section className="rr-modal" role="dialog" aria-modal="true" aria-label="夹入共同书签">
        <header className="rr-modal-head">
          <h2>夹入共同书签</h2>
          <button type="button" className="rr-btn is-icon" onClick={onClose}>×</button>
        </header>
        {preview && <blockquote className="rr-quote">{preview}</blockquote>}
        <div className="rr-row">
          <button type="button" className={`rr-btn${kind === "wait" ? " is-active" : ""}`} onClick={() => setKind("wait")}>等我一起读</button>
          <button type="button" className={`rr-btn${kind === "note" ? " is-active" : ""}`} onClick={() => setKind("note")}>普通留言</button>
        </div>
        <p className="rr-muted" style={{ margin: 0 }}>
          {kind === "wait" ? "最早未解除的等待书签会停住对方继续阅读，翻页不会自动清除，需你确认后解除。" : "仅作本句留言，不阻挡对方继续阅读。"}
        </p>
        <textarea className="rr-textarea" value={message} onChange={(e) => setMessage(e.target.value)} placeholder="写一句书签留言…" />
        <div className="rr-actions" style={{ justifyContent: "flex-end" }}>
          <button type="button" className="rr-btn" onClick={onClose}>取消</button>
          <button type="button" className="rr-btn is-primary" disabled={busy} onClick={() => void submit()}>{busy ? "保存中…" : "夹入书签"}</button>
        </div>
      </section>
    </div>
  );
}
