import type { ReadingPartnerPreview, ReadingProgress } from "../../api/reading";
import BookmarkDialog from "./BookmarkDialog";

export default function BookReaderOverlays({
  spaceId,
  progress,
  conflictLatest,
  onAcceptLatest,
  onOverwriteConflict,
  unmatchedDismissed,
  onConfirmUnmatched,
  onDismissUnmatched,
  bookmarkDialogOpen,
  anchorParaIndex,
  anchorCharOffset,
  anchorPreview,
  onBookmarkCreated,
  onCloseBookmarkDialog,
  partnerPreview,
  onClosePartnerPreview,
  onJumpPartner,
  onError,
}: {
  spaceId: string;
  progress: ReadingProgress | null;
  conflictLatest: ReadingProgress | null;
  onAcceptLatest: () => void;
  onOverwriteConflict: () => void;
  unmatchedDismissed: boolean;
  onConfirmUnmatched: () => void;
  onDismissUnmatched: () => void;
  bookmarkDialogOpen: boolean;
  anchorParaIndex: number;
  anchorCharOffset: number;
  anchorPreview: string;
  onBookmarkCreated: () => void;
  onCloseBookmarkDialog: () => void;
  partnerPreview: ReadingPartnerPreview | null;
  onClosePartnerPreview: () => void;
  onJumpPartner: (p: ReadingProgress) => void;
  onError: (msg: string | null) => void;
}) {
  return (
    <>
      {conflictLatest && (
        <div className="rr-banner" role="alert">
          <span>其他设备已更新阅读位置（第 {(conflictLatest.chapter_index ?? 0) + 1} 章），请选择保留哪一边：</span>
          <div className="rr-row">
            <button type="button" className="rr-btn is-primary" onClick={onAcceptLatest}>同步到最新</button>
            <button type="button" className="rr-btn" onClick={onOverwriteConflict}>保留当前位置</button>
          </div>
        </div>
      )}

      {progress?.anchor_status === "unmatched" && !unmatchedDismissed && (
        <div className="rr-banner" role="status">
          <span>书籍版本已重新分章，旧进度「{progress.quote_preview.slice(0, 20)}…」未能自动精确定位。</span>
          <div className="rr-row">
            <button type="button" className="rr-btn is-primary" onClick={onConfirmUnmatched}>确认此处为当前位置</button>
            <button type="button" className="rr-btn" onClick={onDismissUnmatched}>暂不处理</button>
          </div>
        </div>
      )}

      {bookmarkDialogOpen && (
        <BookmarkDialog
          spaceId={spaceId}
          paraIndex={anchorParaIndex}
          charOffset={anchorCharOffset}
          preview={anchorPreview}
          onCreated={onBookmarkCreated}
          onClose={onCloseBookmarkDialog}
          onError={onError}
        />
      )}

      {partnerPreview && (
        <div className="rr-modal-scrim" onMouseDown={(e) => { if (e.target === e.currentTarget) onClosePartnerPreview(); }}>
          <section className="rr-modal" role="dialog" aria-modal="true" aria-label="对方阅读位置预览">
            <header className="rr-modal-head"><h2>他的阅读位置</h2><button type="button" className="rr-btn is-icon" onClick={onClosePartnerPreview}>×</button></header>
            {partnerPreview.available && partnerPreview.partner ? (
              <>
                <p className="rr-muted">位于 {partnerPreview.chapter_title || `第 ${partnerPreview.partner.chapter_index + 1} 章`}</p>
                <blockquote className="rr-quote">{partnerPreview.snippet}</blockquote>
                <div className="rr-actions" style={{ justifyContent: "flex-end" }}>
                  <button type="button" className="rr-btn" onClick={onClosePartnerPreview}>留在原地</button>
                  <button type="button" className="rr-btn is-primary" onClick={() => onJumpPartner(partnerPreview.partner!)}>跳到此处浏览</button>
                </div>
              </>
            ) : (
              <p className="rr-muted">对方还没有开始翻阅这一本。</p>
            )}
          </section>
        </div>
      )}
    </>
  );
}
