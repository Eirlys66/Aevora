import { useMemo, type CSSProperties, type RefObject } from "react";
import type {
  ReadingColorKey,
  ReadingHighlight,
  ReadingParagraph,
  ReadingPreferences,
  ReadingProgress,
} from "../../api/reading";
import type { ReadingBookmark } from "../../api/readingCoread";
import { segmentParagraphSliceWithHighlights, type PageSlice } from "../../reading/anchors";
import { HIGHLIGHT_COLORS, type ReadingThemeSpec } from "../../reading/themes";
import { ReadingInlineImage } from "./AuthMedia";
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
  scrollRef: RefObject<HTMLDivElement>;
  paragraphsRef: RefObject<ReadingParagraph[]>;
  onScroll: () => void;
  onTurnPage: (delta: number) => void;
  onSetAnchor: (paraIndex: number, offset: number) => void;
  onOpenHighlight: (highlightId: string, paraIndex: number, offset: number) => void;
  onHighlightsChanged: () => Promise<void>;
  onError: (msg: string | null) => void;
}) {
  const sel = useReaderSelection({
    spaceId, defaultSelColor, paragraphs, paragraphsRef, onTurnPage, onHighlightsChanged, onError,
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

  return (
    <>
      {sel.pendingRangeStart && (
        <div className="rr-banner" role="status">
          <span>已固定跨页划线起点：「{sel.pendingRangeStart.preview}…」请在当前页选中终点文字</span>
          <button type="button" className="rr-btn" onClick={() => sel.setPendingRangeStart(null)}>取消续选</button>
        </div>
      )}

        {prefs.layout_mode === "paged" && (
          <>
            <button type="button" className="rr-tap-zone is-left" aria-label="上一页" onClick={() => onTurnPage(-1)} />
            <button type="button" className="rr-tap-zone is-right" aria-label="下一页" onClick={() => onTurnPage(1)} />
          </>
        )}
        <div className="rr-paper-scroll" ref={scrollRef} onScroll={onScroll} onMouseUp={sel.captureSelection} onTouchEnd={() => setTimeout(sel.captureSelection, 80)}>
          {loading ? (
            <div className="rr-paper-content"><p style={{ color: "var(--lamp-muted)" }}>正在铺开纸页…</p></div>
          ) : (
            <article className={`rr-paper-content${prefs.layout_mode === "paged" ? " is-paged" : ""}${prefs.layout_mode === "paged" && prefs.page_columns === 2 ? " is-two-col" : ""}`}>
              {renderBlocks.map(({ key, para: p, sliceText, sliceStartCp, isCont }) => {
                const isPartnerHere = !prefs.hide_partner_position && !isCont && partnerProgress?.para_index === p.para_index;
                if (p.block_type === "hr") return <hr key={key} className="rr-hr" />;
                if (p.block_type === "image" && p.resource_id) {
                  return <div key={key} data-para-index={p.para_index} data-slice-start-cp={0}><ReadingInlineImage resourceId={p.resource_id} alt={p.image_alt} /></div>;
                }
                const segs = segmentParagraphSliceWithHighlights(p.para_index, sliceText, sliceStartCp, activeHighlights);
                const cls = `rr-para is-${p.block_type}${flashPara === p.para_index ? " is-flash" : ""}`;
                return (
                  <p key={key} className={cls} data-para-index={p.para_index} data-slice-start-cp={sliceStartCp} data-slice-text={sliceText} data-raw-text={p.text} onClick={() => onSetAnchor(p.para_index, sliceStartCp)}>
                    {isPartnerHere && <span className="rr-partner-marker" aria-label="对方读到这里">他在这里</span>}
                    {!isCont && bookmarks.some((b) => b.kind === "wait" && b.status !== "released" && b.para_index === p.para_index) && (
                      <span className="rr-partner-marker" style={{ borderStyle: "solid" }} aria-label="等待书签">等我一起读</span>
                    )}
                    {segs.map((seg, si) => {
                      if (seg.highlights.length === 0) return <span key={si}>{seg.text}</span>;
                      const top = seg.highlights[seg.highlights.length - 1];
                      const colorSpec = HIGHLIGHT_COLORS[top.color_key as ReadingColorKey] ?? HIGHLIGHT_COLORS.brass;
                      const styleVars: CSSProperties = {
                        ["--hl-bg" as string]: themeSpec.isDark ? colorSpec.bgDark : colorSpec.bgLight,
                        ["--hl-line" as string]: themeSpec.isDark ? colorSpec.lineDark : colorSpec.lineLight,
                      };
                      const isFlash = seg.highlights.some((h) => h.id === activeHighlightId);
                      return (
                        <span
                          key={si}
                          role="button"
                          tabIndex={0}
                          className={`rr-hl style-${top.style} author-${top.author_kind}${seg.highlights.length > 1 ? " is-overlap" : ""}${isFlash ? " is-flash" : ""}`}
                          style={styleVars}
                          title={`${top.author_kind === "user" ? "我" : "他"} · 点击查看批注`}
                          onClick={(ev) => { ev.stopPropagation(); onOpenHighlight(top.id, p.para_index, seg.startCp); }}
                          onKeyDown={(ev) => {
                            if (ev.key === "Enter" || ev.key === " ") {
                              ev.preventDefault();
                              onOpenHighlight(top.id, p.para_index, seg.startCp);
                            }
                          }}
                        >
                          {seg.text}
                        </span>
                      );
                    })}
                  </p>
                );
              })}
            </article>
          )}
        </div>

      {sel.selection && (
        <div className="rr-selection-bar" role="dialog" aria-label="添加划线与摘抄">
          <blockquote className="rr-quote" style={{ maxHeight: 72, overflowY: "auto" }}>{sel.selection.quoteText}</blockquote>
          <div className="rr-row">
            <button type="button" className={`rr-btn${sel.selStyle === "highlight" ? " is-active" : ""}`} onClick={() => sel.setSelStyle("highlight")}>划线</button>
            <button type="button" className={`rr-btn${sel.selStyle === "wavy" ? " is-active" : ""}`} onClick={() => sel.setSelStyle("wavy")}>波浪线</button>
            <button type="button" className={`rr-btn${sel.selStyle === "underline" ? " is-active" : ""}`} onClick={() => sel.setSelStyle("underline")}>下划线</button>
            <label className="rr-row" style={{ fontSize: 12 }}>
              <input type="checkbox" checked={sel.selExcerpt} onChange={(e) => sel.setSelExcerpt(e.target.checked)} />摘抄
            </label>
            <select className="rr-select" value={sel.selVisibility} onChange={(e) => sel.setSelVisibility(e.target.value as "private" | "space")}>
              <option value="space">共读可见</option>
              <option value="private">私密草稿</option>
            </select>
          </div>
          <div className="rr-row">
            {(Object.keys(HIGHLIGHT_COLORS) as ReadingColorKey[]).map((ck) => (
              <button key={ck} type="button" aria-label={`颜色 ${HIGHLIGHT_COLORS[ck].label}`} className={`rr-color-dot${sel.selColor === ck ? " is-active" : ""}`} style={{ background: HIGHLIGHT_COLORS[ck].lineLight }} onClick={() => sel.setSelColor(ck)} />
            ))}
          </div>
          <textarea className="rr-textarea" style={{ minHeight: 54 }} value={sel.selNote} onChange={(e) => sel.setSelNote(e.target.value)} placeholder="写下此刻的想法（可选，不会触发模型调用）…" />
          <div className="rr-actions" style={{ justifyContent: "space-between" }}>
            <button type="button" className="rr-btn" onClick={sel.startCrossPageSelection}>跨页续选</button>
            <div className="rr-actions">
              <button type="button" className="rr-btn" onClick={() => sel.setSelection(null)}>取消</button>
              <button type="button" className="rr-btn is-primary" disabled={sel.savingSel} onClick={() => void sel.saveSelectionHighlight()}>{sel.savingSel ? "保存中…" : "保存"}</button>
            </div>
          </div>
        </div>
      )}
    </>
  );
}
