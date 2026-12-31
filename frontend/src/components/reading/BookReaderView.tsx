import { useEffect, useState, type CSSProperties } from "react";
import { previewReadingPartner, type ReadingPartnerPreview } from "../../api/reading";
import { errorMessage } from "../../format";
import { FONT_FAMILY_OPTIONS, resolveReadingTheme } from "../../reading/themes";
import { useCustomFontFace } from "./AuthMedia";
import BookReaderOverlays from "./BookReaderOverlays";
import BookReaderStage from "./BookReaderStage";
import ReaderDrawers, { type ReaderDrawerKind } from "./ReaderDrawers";
import ReadingMemoryDrawer from "./ReadingMemoryDrawer";
import { useBookReaderSession } from "./useBookReaderSession";
import { useReadingActivityTracker } from "./useReadingActivityTracker";

export default function BookReaderView({
  spaceId,
  bookId,
  appTheme,
  initialPara,
  initialHighlightId,
  initialJournalId,
  initialDrawer,
  onBackToShelf,
  onError,
}: {
  spaceId: string;
  bookId?: string;
  appTheme: "light" | "dark";
  initialPara?: number;
  initialHighlightId?: string;
  initialJournalId?: string;
  initialDrawer?: ReaderDrawerKind;
  onBackToShelf: () => void;
  onError: (msg: string | null) => void;
}) {
  const s = useBookReaderSession({ spaceId, bookId, initialPara, initialHighlightId, initialDrawer, onError });
  const { flushActivity } = useReadingActivityTracker({ spaceId, chapterIndex: s.chapterIndex, enabled: Boolean(s.space && s.chapters.length > 0) });
  const [bookmarkDialogOpen, setBookmarkDialogOpen] = useState(false);
  const [partnerPreview, setPartnerPreview] = useState<ReadingPartnerPreview | null>(null);
  const [unmatchedDismissed, setUnmatchedDismissed] = useState(false);
  const [annotationMode, setAnnotationMode] = useState(false);
  useEffect(() => { setAnnotationMode(false); }, [spaceId]);

  const customFontFamily = useCustomFontFace(s.prefs.custom_font_id);
  const themeSpec = resolveReadingTheme(s.prefs.theme_key, appTheme);
  const fontCss = customFontFamily
    ? `${customFontFamily}, serif`
    : (FONT_FAMILY_OPTIONS.find((f) => f.key === s.prefs.font_family)?.css ?? FONT_FAMILY_OPTIONS[0].css);

  const stageStyle: CSSProperties = {
    ["--lamp-paper" as string]: themeSpec.paper,
    ["--lamp-text" as string]: themeSpec.text,
    ["--lamp-muted" as string]: themeSpec.muted,
    ["--lamp-accent" as string]: themeSpec.accent,
    ["--lamp-rule" as string]: themeSpec.rule,
    ["--lamp-sel-bg" as string]: themeSpec.selectionBg,
    ["--lamp-sel-text" as string]: themeSpec.selectionText,
    ["--lamp-focus" as string]: themeSpec.focusRing,
    ["--lamp-font" as string]: fontCss,
    ["--lamp-size" as string]: `${s.prefs.font_size}px`,
    ["--lamp-lh" as string]: String(s.prefs.line_height),
    ["--lamp-p-gap" as string]: `${s.prefs.paragraph_spacing}px`,
    ["--lamp-margin" as string]: `${s.prefs.page_margin}px`,
    ["--lamp-brightness" as string]: String(s.prefs.brightness),
  };

  return (
    <>
      <header className="rr-topbar">
        <button type="button" className="rr-btn is-icon" onClick={() => { flushActivity(true); s.flushCurrentPosition(true); onBackToShelf(); }} aria-label="返回书架">←</button>
        <div className="rr-topbar-title">
          <h1>{s.space?.title || "正在打开…"}</h1>
          <small>
            {s.chapters[s.chapterIndex]?.title || ""}
            {s.space?.space_kind === "coread" && s.openSyncState === "opened" && " · 打开一章，他就能看到整章"}
            {s.space?.space_kind === "coread" && s.openSyncState === "syncing" && " · 正在同步本章开放状态…"}
            {s.space?.space_kind === "coread" && s.openSyncState === "failed" && (
              <>
                {" · 本章开放未同步 "}
                <button
                  type="button"
                  className="rr-btn"
                  style={{ padding: "0 6px", fontSize: 11, verticalAlign: "baseline" }}
                  title={s.openSyncError || "本章开放状态同步失败"}
                  onClick={() => void s.retryChapterOpen().catch(() => undefined)}
                >
                  重试同步
                </button>
              </>
            )}
          </small>
        </div>
        {s.space?.space_kind === "coread" && !s.prefs.hide_partner_position && (
          <button type="button" className="rr-btn" onClick={() => void previewReadingPartner(spaceId).then(setPartnerPreview).catch((e) => onError(errorMessage(e)))}>跟到他那里</button>
        )}
        <button type="button" className={`rr-btn${s.drawer === "toc" ? " is-active" : ""}`} onClick={() => {
          const next = s.drawer === "toc" ? null : "toc";
          s.setDrawer(next);
          if (next === "toc") void s.loadToc();
        }}>目录</button>
        <button type="button" className={`rr-btn${s.drawer === "search" ? " is-active" : ""}`} onClick={() => s.setDrawer(s.drawer === "search" ? null : "search")}>搜索</button>
        <button type="button" className={`rr-btn${s.drawer === "bookmarks" ? " is-active" : ""}`} onClick={() => s.setDrawer(s.drawer === "bookmarks" ? null : "bookmarks")}>书签</button>
        <button type="button" className="rr-btn" onClick={() => setBookmarkDialogOpen(true)}>夹书签</button>
        <button
          type="button"
          aria-pressed={annotationMode}
          title="批注模式 · 进入连续划线与批注"
          className={`rr-btn rr-pen-btn${annotationMode ? " is-annotating" : ""}`}
          onClick={() => setAnnotationMode((prev) => !prev)}
        >
          <svg className="rr-pen-icon" viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
            <path d="M11.6 2.2a1.6 1.6 0 0 1 2.2 2.2L5.6 12.6l-3.2.8.8-3.2L11.6 2.2Z" />
            <path d="M10.1 3.7l2.2 2.2" />
          </svg>
          <span>划线</span>
        </button>
        <button type="button" className={`rr-btn${s.drawer === "highlights" ? " is-active" : ""}`} onClick={() => {
          const next = s.drawer === "highlights" ? null : "highlights";
          s.setDrawer(next);
          if (next === "highlights") void s.loadHighlights();
        }}>批注</button>
        <button type="button" className={`rr-btn${s.drawer === "memory" ? " is-active" : ""}`} onClick={() => s.setDrawer(s.drawer === "memory" ? null : "memory")}>续读</button>
        <button type="button" className={`rr-btn${s.drawer === "settings" ? " is-active" : ""}`} onClick={() => s.setDrawer(s.drawer === "settings" ? null : "settings")}>Aa</button>
      </header>

      <BookReaderOverlays
        spaceId={spaceId}
        progress={s.progress}
        conflictLatest={s.progressQueue.conflict?.latest ?? null}
        onAcceptLatest={() => {
          const latest = s.progressQueue.resolveConflictAcceptLatest();
          if (latest) void s.loadChapter(latest.chapter_index, latest.para_index, latest.char_offset);
        }}
        onOverwriteConflict={s.progressQueue.resolveConflictOverwrite}
        unmatchedDismissed={unmatchedDismissed}
        onConfirmUnmatched={() => {
          setUnmatchedDismissed(true);
          s.progressQueue.enqueue({ chapterIndex: s.chapterIndex, paraIndex: s.anchorRef.current.paraIndex, charOffset: s.anchorRef.current.charOffset, markRead: false }, { immediate: true });
        }}
        onDismissUnmatched={() => setUnmatchedDismissed(true)}
        bookmarkDialogOpen={bookmarkDialogOpen}
        anchorParaIndex={s.anchorRef.current.paraIndex}
        anchorCharOffset={s.anchorRef.current.charOffset}
        anchorPreview={(s.paraMap.get(s.anchorRef.current.paraIndex)?.text ?? "").slice(s.anchorRef.current.charOffset, s.anchorRef.current.charOffset + 48)}
        onBookmarkCreated={() => { void s.loadBookmarks(); s.setDrawer("bookmarks"); }}
        onCloseBookmarkDialog={() => setBookmarkDialogOpen(false)}
        partnerPreview={partnerPreview}
        onClosePartnerPreview={() => setPartnerPreview(null)}
        onJumpPartner={(p) => { setPartnerPreview(null); void s.loadChapter(p.chapter_index, p.para_index, p.char_offset); }}
        onError={onError}
      />

      <div className="rr-reader-shell">
        <div className="rr-paper-stage" style={stageStyle}>
          <BookReaderStage
            spaceId={spaceId}
            prefs={s.prefs}
            themeSpec={themeSpec}
            loading={s.loading}
            paragraphs={s.paragraphs}
            paraMap={s.paraMap}
            pages={s.pages}
            pageIndex={s.pageIndex}
            chapterHighlights={s.chapterHighlights}
            bookmarks={s.bookmarks}
            partnerProgress={s.partnerProgress}
            activeHighlightId={s.activeHighlightId}
            flashPara={s.flashPara}
            defaultSelColor={s.defaultSelColor}
            annotationMode={annotationMode}
            chapterIndex={s.chapterIndex}
            partnerPrivateNoteCount={s.chapterPrivateNoteCount}
            onExitAnnotationMode={() => setAnnotationMode(false)}
            onRememberColor={(color) => void s.handleChangePrefs({ user_highlight_color: color })}
            scrollRef={s.scrollRef}
            paragraphsRef={s.paragraphsRef}
            onScroll={s.handleScroll}
            onTurnPage={(delta) => void s.handleTurnPage(delta)}
            onSetAnchor={s.setAnchor}
            onOpenHighlight={(hlId, pIdx, off) => {
              s.setAnchor(pIdx, off);
              s.setActiveHighlightId(hlId);
              s.setDrawer("highlights");
            }}
            onHighlightsChanged={s.loadHighlights}
            onError={onError}
          />
          <footer className="rr-reader-footer">
            <button type="button" className="rr-btn" onClick={() => void s.handleTurnPage(-1)}>上一{s.prefs.layout_mode === "paged" ? "页" : "章"}</button>
            <span>
              第 {s.chapterIndex + 1}/{Math.max(1, s.chapters.length)} 章
              {s.prefs.layout_mode === "paged" && s.pages.length > 0 ? ` · 第 ${s.pageIndex + 1}/${s.pages.length} 页` : ""}
              {s.progress ? ` · 已读 ${Math.round(s.progress.progress_ratio * 100)}%` : ""}
            </span>
            <button type="button" className="rr-btn" onClick={() => void s.handleTurnPage(1)}>下一{s.prefs.layout_mode === "paged" ? "页" : "章"}</button>
          </footer>
        </div>

        {s.drawer === "memory" && (
          <ReadingMemoryDrawer
            spaceId={spaceId}
            spaceKind={s.space?.space_kind}
            currentChapter={s.chapterIndex}
            totalChapters={s.chapters.length}
            initialJournalId={initialJournalId}
            onJumpChapter={(ch, para) => void s.loadChapter(ch, para ?? 0, 0)}
            onRereadStarted={() => { void s.loadChapter(0, 0, 0); void s.loadHighlights(); }}
            onClose={s.closeDrawerRestoreAnchor}
            onError={onError}
          />
        )}

        {s.drawer && s.drawer !== "memory" && (
          <ReaderDrawers
            kind={s.drawer}
            spaceId={spaceId}
            chapters={s.chapters}
            currentChapter={s.chapterIndex}
            prefs={s.prefs}
            customFonts={s.customFonts}
            highlights={s.highlights}
            bookmarks={s.bookmarks}
            spaceKind={s.space?.space_kind}
            modeValue={s.space ? { boundary_mode: (s.space.boundary_mode === "independent" ? "independent" : "accompany"), allow_ahead: !!s.space.allow_ahead, free_reading_enabled: !!s.space.free_reading_enabled } : undefined}
            onModeUpdated={(next) => s.setSpace((prev) => prev ? { ...prev, ...next } : prev)}
            ensureChapterOpened={s.ensureChapterOpened}
            activeHighlightId={s.activeHighlightId}
            onBookmarksChanged={() => void s.loadBookmarks()}
            onJumpBookmark={(bm) => { void s.loadChapter(bm.chapter_index, bm.para_index, bm.char_offset); }}
            onSelectChapter={(ch) => {
              void s.loadChapter(ch).then((res) => {
                const p0 = res.paragraphs[0]?.para_index ?? 0;
                s.progressQueue.enqueue({ chapterIndex: ch, paraIndex: p0, charOffset: 0, markRead: false });
              });
            }}
            onJumpHit={(ch, para) => {
              void s.loadChapter(ch, para, 0).then(() => {
                s.progressQueue.enqueue({ chapterIndex: ch, paraIndex: para, charOffset: 0, markRead: false });
              });
            }}
            onJumpHighlight={(h) => {
              s.setActiveHighlightId(h.id);
              void s.loadChapter(h.chapter_index, h.start_para_index, h.start_char_offset);
            }}
            onChangePrefs={(patch) => void s.handleChangePrefs(patch)}
            onFontUploaded={(font) => s.setCustomFonts((prev) => [font, ...prev])}
            onHighlightsChanged={() => void s.loadHighlights()}
            onClose={s.closeDrawerRestoreAnchor}
            onError={onError}
          />
        )}
      </div>
    </>
  );
}
