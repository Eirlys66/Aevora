import { useMemo, type RefObject } from "react";
import type {
  ReadingColorKey,
  ReadingHighlight,
  ReadingParagraph,
  ReadingPreferences,
  ReadingProgress,
} from "../../api/reading";
import type { ReadingBookmark } from "../../api/readingCoread";
import type { HighlightSpanInput, PageSlice } from "../../reading/anchors";
import type { ReadingThemeSpec } from "../../reading/themes";
import ReaderParagraphBlock, { PREVIEW_HL_ID } from "./ReaderParagraphBlock";
import ReaderSelectionBar from "./ReaderSelectionBar";
import { useReaderSelection } from "./useReaderSelection";

export default function BookReaderStage({
  spaceId,
  prefs,
  themeSpec,
  loading,
  paragraphs,
  paraMap,
  pages,
  pageIndex,
  chapterHighlights,
  bookmarks,
  partnerProgress,
  activeHighlightId,
  flashPara,
  defaultSelColor,
  annotationMode = false,
  chapterIndex = 0,
  partnerPrivateNoteCount = 0,
  onExitAnnotationMode,
  onRememberColor,
  scrollRef,
  paragraphsRef,
  onScroll,
  onTurnPage,
  onSetAnchor,
  onOpenHighlight,
  onHighlightsChanged,
  onError,
}: {
  spaceId: string;
  prefs: ReadingPreferences;
  themeSpec: ReadingThemeSpec;
  loading: boolean;
  paragraphs: ReadingParagraph[];
  paraMap: Map<number, ReadingParagraph>;
  pages: PageSlice[];
  pageIndex: number;
  chapterHighlights: ReadingHighlight[];
  bookmarks: ReadingBookmark[];
  partnerProgress: ReadingProgress | null;
  activeHighlightId: string | null;
  flashPara: number | null;
  defaultSelColor: ReadingColorKey;
  annotationMode?: boolean;
  chapterIndex?: number;
  partnerPrivateNoteCount?: number;
  onExitAnnotationMode?: () => void;
  onRememberColor?: (color: ReadingColorKey) => void;
  scrollRef: RefObject<HTMLDivElement>;
  paragraphsRef: RefObject<ReadingParagraph[]>;
  onScroll: () => void;
  onTurnPage: (delta: number) => void;
  onSetAnchor: (paraIndex: number, offset: number) => void;
  onOpenHighlight: (highlightId: string, paraIndex: number, offset: number) => void;
  onHighlightsChanged: () => Promise<void>;
  onError: (msg: string | null) => void;
}) {
  const canCrossPage = prefs.layout_mode === "paged" && pageIndex < pages.length - 1;
  const sel = useReaderSelection({
    spaceId, chapterIndex, pageIndex, canCrossPage, defaultSelColor, paragraphs, paragraphsRef, scrollRef, onTurnPage, onRememberColor, onHighlightsChanged, onError,
  });

  const renderBlocks = useMemo(() => {
    if (prefs.layout_mode === "paged" && pages[pageIndex]) {
      return pages[pageIndex].blocks.map((b, bi) => {
        const para = paraMap.get(b.paraIndex);
        if (!para) return null;
        return { key: `${para.id}-${b.startCp ?? 0}-${bi}`, para, sliceText: b.text, sliceStartCp: b.startCp ?? 0, isCont: Boolean(b.isContinuation) };
      }).filter((it): it is NonNullable<typeof it> => it !== null);
    }
    return paragraphs.map((para) => ({ key: para.id, para, sliceText: para.text, sliceStartCp: 0, isCont: false }));
  }, [prefs.layout_mode, pages, pageIndex, paragraphs, paraMap]);

  const activeHighlights = prefs.hide_annotations ? [] : chapterHighlights;
  const previewSpan = useMemo<HighlightSpanInput | null>(() => {
    if (!sel.selection) return null;
    return {
      id: PREVIEW_HL_ID,
      author_kind: "user",
      style: sel.selStyle,
      color_key: sel.selColor,
      start_para_index: sel.selection.startParaIndex,
      start_char_offset: sel.selection.startCharOffset,
      end_para_index: sel.selection.endParaIndex,
      end_char_offset: sel.selection.endCharOffset,
    };
  }, [sel.selection, sel.selStyle, sel.selColor]);

  const renderHighlights = useMemo(
    () => (previewSpan ? [...activeHighlights, previewSpan] : activeHighlights),
    [activeHighlights, previewSpan],
  );

  const showTapZones = prefs.layout_mode === "paged" && !annotationMode && !sel.selection;

  return (
    <>
      {annotationMode && (
        <div className="rr-annotate-banner" role="status">
          <span className="rr-annotate-banner-text">
            <svg className="rr-pen-icon" viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
              <path d="M11.6 2.2a1.6 1.6 0 0 1 2.2 2.2L5.6 12.6l-3.2.8.8-3.2L11.6 2.2Z" />
              <path d="M10.1 3.7l2.2 2.2" />
            </svg>
            批注模式 · 长按或拖动选择正文
          </span>
          <button type="button" className="rr-btn rr-annotate-done" onClick={onExitAnnotationMode}>完成</button>
        </div>
      )}

      {sel.pendingRangeStart && (
        <div className="rr-banner" role="status">
          <span>已固定跨页划线起点：「{sel.pendingRangeStart.preview}…」请在本页选中终点文字完成跨页划线（已写批注会保留）</span>
          <button type="button" className="rr-btn" onClick={sel.cancelCrossPageSelection}>取消续选</button>
        </div>
      )}

      {showTapZones && (
        <>
          <button type="button" className="rr-tap-zone is-left" aria-label="上一页" onClick={() => onTurnPage(-1)} />
          <button type="button" className="rr-tap-zone is-right" aria-label="下一页" onClick={() => onTurnPage(1)} />
        </>
      )}

      <div
        className={`rr-paper-scroll${annotationMode ? " is-annotating" : ""}`}
        ref={scrollRef}
        onScroll={onScroll}
        onMouseUp={sel.finishPointerSelection}
        onTouchEnd={() => setTimeout(sel.finishPointerSelection, 80)}
      >
        {loading ? (
          <div className="rr-paper-content"><p style={{ color: "var(--lamp-muted)" }}>正在铺开纸页…</p></div>
        ) : (
          <article className={`rr-paper-content${prefs.layout_mode === "paged" ? " is-paged" : ""}${prefs.layout_mode === "paged" && prefs.page_columns === 2 ? " is-two-col" : ""}`}>
            {renderBlocks.map(({ key, para, sliceText, sliceStartCp, isCont }) => (
              <ReaderParagraphBlock
                key={key}
                para={para}
                sliceText={sliceText}
                sliceStartCp={sliceStartCp}
                isCont={isCont}
                isPartnerHere={!prefs.hide_partner_position && !isCont && partnerProgress?.para_index === para.para_index}
                bookmarks={bookmarks}
                renderHighlights={renderHighlights}
                themeSpec={themeSpec}
                activeHighlightId={activeHighlightId}
                flashPara={flashPara}
                previewStyle={sel.selStyle}
                previewColor={sel.selColor}
                onSetAnchor={onSetAnchor}
                onOpenHighlight={onOpenHighlight}
              />
            ))}
            {partnerPrivateNoteCount > 0 && (prefs.layout_mode !== "paged" || pageIndex >= Math.max(0, pages.length - 1)) && (
              <p className="rr-chapter-private-hint" data-testid="chapter-private-note-hint">
                <span aria-hidden="true">🔒</span> 他在这一章留下了 {partnerPrivateNoteCount} 条私人批注。
              </p>
            )}
          </article>
        )}
      </div>

      {sel.selection && (
        <ReaderSelectionBar
          selection={sel.selection}
          themeSpec={themeSpec}
          selStyle={sel.selStyle}
          onSelectStyle={sel.setSelStyle}
          selColor={sel.selColor}
          onSelectColor={sel.setSelColor}
          selExcerpt={sel.selExcerpt}
          onToggleExcerpt={sel.setSelExcerpt}
          selVisibility={sel.selVisibility}
          onSelectVisibility={sel.setSelVisibility}
          noteExpanded={sel.noteExpanded}
          onToggleNoteExpanded={sel.setNoteExpanded}
          selNote={sel.selNote}
          onChangeNote={sel.setSelNote}
          canCrossPage={canCrossPage}
          savingSel={sel.savingSel}
          onStartCrossPage={sel.startCrossPageSelection}
          onCancel={sel.cancelSelection}
          onSave={() => void sel.saveSelectionHighlight()}
        />
      )}

      {sel.saveFeedback && !sel.selection && (
        <div className="rr-save-toast" role="status" aria-live="polite">
          <span>{sel.saveFeedback.message}</span>
          {sel.saveFeedback.undoHighlightId && (
            <button
              type="button"
              className="rr-toast-undo"
              disabled={sel.undoing}
              onClick={() => void sel.undoLastHighlight()}
            >
              {sel.undoing ? "撤销中…" : "撤销"}
            </button>
          )}
          <button
            type="button"
            className="rr-toast-close"
            aria-label="关闭提示"
            onClick={sel.dismissSaveFeedback}
          >
            ×
          </button>
        </div>
      )}
    </>
  );
}
