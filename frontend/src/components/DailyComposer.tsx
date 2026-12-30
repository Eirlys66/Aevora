import { ClipboardEvent, FormEvent, useCallback, useEffect, useRef, useState } from "react";
import type { DailyMessage } from "../api";
import { ChatIcon } from "./ChatChrome";
import { saveChatDraft } from "../ui/chatPreferences";

export type ComposerAsset = {
  localKey: string;
  file?: File;
  kind: "image" | "file";
  previewUrl: string | null;
  /** ready = 已上传成功（assetId 有效）；error = 上传失败可重试/移除。 */
  state: "uploading" | "ready" | "error";
  assetId?: string;
  filename: string;
  sizeBytes: number;
  errorMessage?: string;
};

export function guessAssetKind(file: File): "image" | "file" {
  return file.type.startsWith("image/") ? "image" : "file";
}

export function DailyComposer({
  conversationId, draftSeed, composerAssets, busy, uploading, preserveDraft, sendMode,
  onRemoveAsset, onAddFiles, onStop, onSubmit, onEdit, hidden, quote, cancelQuote, onOpenReadingInvite,
}: {
  hidden: boolean;
  quote: DailyMessage | null;
  cancelQuote: () => void;
  conversationId: string;
  draftSeed: { seq: number; conversationId: string; value: string };
  composerAssets: ComposerAsset[];
  busy: boolean;
  uploading: boolean;
  preserveDraft: boolean;
  sendMode: "enter" | "modified";
  onRemoveAsset: (localKey: string) => void;
  onAddFiles: (files: FileList | null) => void;
  onStop: () => void;
  onSubmit: (rawDraft: string) => void;
  onEdit: () => void;
  onOpenReadingInvite?: () => void;
}) {
  const [draft, setDraft] = useState("");
  const [attachmentsOpen, setAttachmentsOpen] = useState(false);
  const debounceTimer = useRef<number | undefined>(undefined);
  const pendingSave = useRef<{ cid: string; text: string } | null>(null);

  const cancelPendingSave = useCallback(() => {
    if (debounceTimer.current !== undefined) {
      window.clearTimeout(debounceTimer.current);
      debounceTimer.current = undefined;
    }
    pendingSave.current = null;
  }, []);

  const flushPendingSave = useCallback(() => {
    if (debounceTimer.current !== undefined) {
      window.clearTimeout(debounceTimer.current);
      debounceTimer.current = undefined;
    }
    if (pendingSave.current && preserveDraft) {
      saveChatDraft(pendingSave.current.cid, pendingSave.current.text);
    }
    pendingSave.current = null;
  }, [preserveDraft]);

  useEffect(() => {
    if (pendingSave.current && pendingSave.current.cid !== conversationId) {
      flushPendingSave();
    }
    if (draftSeed.conversationId === conversationId) {
      cancelPendingSave();
      setDraft(draftSeed.value);
    }
  }, [conversationId, draftSeed, cancelPendingSave, flushPendingSave]);

  useEffect(() => {
    const handlePageHide = () => flushPendingSave();
    window.addEventListener("pagehide", handlePageHide);
    return () => {
      window.removeEventListener("pagehide", handlePageHide);
      flushPendingSave();
    };
  }, [flushPendingSave]);

  function handleDraftChange(next: string) {
    onEdit();
    setDraft(next);
    if (!preserveDraft) return;
    pendingSave.current = { cid: conversationId, text: next };
    if (debounceTimer.current !== undefined) window.clearTimeout(debounceTimer.current);
    debounceTimer.current = window.setTimeout(() => {
      debounceTimer.current = undefined;
      if (pendingSave.current) {
        saveChatDraft(pendingSave.current.cid, pendingSave.current.text);
        pendingSave.current = null;
      }
    }, 300);
  }

  function handleFormSubmit(event: FormEvent) {
    event.preventDefault();
    if (busy || uploading) return;
    cancelPendingSave();
    onSubmit(draft);
  }

  function handlePaste(event: ClipboardEvent<HTMLTextAreaElement>) {
    if (busy || uploading) return;
    const cd = event.clipboardData;
    if (!cd) return;
    const pastedImages: File[] = [];
    const seen = new Set<string>();
    const pushFile = (raw: File | null) => {
      if (!raw || !raw.type.startsWith("image/")) return;
      const sig = `${raw.name}:${raw.size}:${raw.type}`;
      if (seen.has(sig)) return;
      seen.add(sig);
      if (raw.name && raw.name.trim()) {
        pastedImages.push(raw);
      } else {
        const ext = (raw.type.split("/")[1] || "png").replace(/[^a-z0-9]/gi, "").toLowerCase() || "png";
        pastedImages.push(new File([raw], `pasted-image-${Date.now()}.${ext}`, { type: raw.type }));
      }
    };
    if (cd.items) {
      for (let i = 0; i < cd.items.length; i += 1) {
        const item = cd.items[i];
        if (item.kind === "file" && item.type.startsWith("image/")) {
          pushFile(item.getAsFile());
        }
      }
    }
    if (pastedImages.length === 0 && cd.files) {
      for (let i = 0; i < cd.files.length; i += 1) {
        pushFile(cd.files[i]);
      }
    }
    if (pastedImages.length === 0) return;
    if (!cd.getData("text/plain")) {
      event.preventDefault();
    }
    if (typeof DataTransfer !== "undefined") {
      const dt = new DataTransfer();
      pastedImages.forEach((f) => dt.items.add(f));
      onAddFiles(dt.files);
    } else {
      onAddFiles(pastedImages as unknown as FileList);
    }
  }

  return (
    <form className="daily-composer" hidden={hidden} onSubmit={handleFormSubmit}>
      {quote && quote.conversation_id === conversationId && <div className="message-draft-bar">
        <span>引用{quote.role==="user"?"你":"人格"}　{Array.from(quote.content).slice(0,80).join("") || "［附件］"}</span>
        <button type="button" disabled={busy} onClick={cancelQuote}>取消引用</button>
      </div>}
      {composerAssets.length > 0 && <div className="daily-composer-assets">
        {composerAssets.map((asset) => (
          <div key={asset.localKey} className={`daily-composer-asset ${asset.state}`}>
            {asset.kind === "image" && asset.previewUrl
              ? <img src={asset.previewUrl} alt={asset.filename} />
              : <span className="daily-asset-icon">{asset.kind === "image" ? "🖼" : "📄"}</span>}
            <span className="daily-asset-name" title={asset.filename}>{asset.filename}</span>
            <small>{asset.state === "ready" ? "已就绪"
              : asset.state === "error" ? (asset.errorMessage ?? "上传失败")
              : "待上传"}</small>
            <button
              type="button" className="daily-icon-btn small-icon"
              title="移除附件" aria-label={`移除附件 ${asset.filename}`}
              disabled={busy || uploading}
              onClick={() => onRemoveAsset(asset.localKey)}
            >×</button>
          </div>
        ))}
      </div>}
      <textarea
        value={draft} onChange={(event) => handleDraftChange(event.target.value)}
        onPaste={handlePaste}
        placeholder={composerAssets.length > 0 ? "可补充文字，或直接发送附件…" : "发送消息…"}
        rows={1} maxLength={20000} aria-label="消息内容" onKeyDown={(event) => {
          if (event.nativeEvent.isComposing || event.key !== "Enter" || matchMedia("(pointer: coarse)").matches) return;
          const modified = event.ctrlKey || event.metaKey;
          if ((sendMode === "enter" && !event.shiftKey) || (sendMode === "modified" && modified)) {
            event.preventDefault(); event.currentTarget.form?.requestSubmit();
          }
        }}
      />
      <div className="daily-composer-foot">
        <div className="daily-composer-tools">
          <button type="button" className="chat-icon-button chat-attach-toggle" aria-label="添加附件" aria-expanded={attachmentsOpen} onClick={() => setAttachmentsOpen(!attachmentsOpen)}><ChatIcon name="plus" /></button>
          <button
            type="button" className={`daily-icon-btn chat-attachment-choice ${attachmentsOpen ? "is-open" : ""}`} title="添加图片" aria-label="添加图片"
            disabled={busy || uploading} onClick={() => document.getElementById("daily-image-input")?.click()}
          ><ChatIcon name="image" /></button>
          <button
            type="button" className={`daily-icon-btn chat-attachment-choice ${attachmentsOpen ? "is-open" : ""}`} title="添加文件" aria-label="添加文件"
            disabled={busy || uploading} onClick={() => document.getElementById("daily-file-input")?.click()}
          ><ChatIcon name="file" /></button>
          {onOpenReadingInvite && (
            <button
              type="button" className={`daily-icon-btn chat-attachment-choice ${attachmentsOpen ? "is-open" : ""}`}
              title="发送共读邀请" aria-label="发送共读邀请"
              disabled={busy || uploading}
              onClick={() => { setAttachmentsOpen(false); onOpenReadingInvite(); }}
            >笺</button>
          )}
          <input
            id="daily-image-input" type="file" accept="image/jpeg,image/png,image/gif,image/webp"
            multiple hidden disabled={busy || uploading}
            onChange={(event) => { onAddFiles(event.target.files); event.target.value = ""; }}
          />
          <input
            id="daily-file-input" type="file" multiple hidden disabled={busy || uploading}
            onChange={(event) => { onAddFiles(event.target.files); event.target.value = ""; }}
          />
          <span className="chat-send-hint">{uploading ? "附件上传中…" : sendMode === "enter" ? "Enter 发送 · Shift + Enter 换行" : "Ctrl / ⌘ + Enter 发送"}</span>
        </div>
        {busy ? <button type="button" className="daily-secondary chat-stop-button" onClick={onStop} aria-label="停止" title="停止回复">停止</button> : <button
          className="daily-primary chat-send-button" aria-label="发送" title="发送"
          disabled={busy || uploading || (!draft.trim() && composerAssets.length === 0)}
        >
          <ChatIcon name="send" />
        </button>}
      </div>
    </form>
  );
}
