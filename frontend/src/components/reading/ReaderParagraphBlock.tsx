import type { CSSProperties } from "react";
import type {
  ReadingColorKey,
  ReadingHighlightStyle,
  ReadingParagraph,
} from "../../api/reading";
import type { ReadingBookmark } from "../../api/readingCoread";
import { segmentParagraphSliceWithHighlights, type HighlightSpanInput } from "../../reading/anchors";
import { HIGHLIGHT_COLORS, type ReadingThemeSpec } from "../../reading/themes";
import { ReadingInlineImage } from "./AuthMedia";

export const PREVIEW_HL_ID = "__preview__";

export default function ReaderParagraphBlock({
  para,
  sliceText,
  sliceStartCp,
  isCont,
  isPartnerHere,
  bookmarks,
  renderHighlights,
  themeSpec,
  activeHighlightId,
  flashPara,
  previewStyle,
  previewColor,
  onSetAnchor,
  onOpenHighlight,
}: {
  para: ReadingParagraph;
  sliceText: string;
  sliceStartCp: number;
  isCont: boolean;
  isPartnerHere: boolean;
  bookmarks: ReadingBookmark[];
  renderHighlights: HighlightSpanInput[];
  themeSpec: ReadingThemeSpec;
  activeHighlightId: string | null;
  flashPara: number | null;
  previewStyle: ReadingHighlightStyle;
  previewColor: ReadingColorKey;
  onSetAnchor: (paraIndex: number, offset: number) => void;
  onOpenHighlight: (highlightId: string, paraIndex: number, offset: number) => void;
}) {
  if (para.block_type === "hr") return <hr className="rr-hr" />;
  if (para.block_type === "image" && para.resource_id) {
    return (
      <div data-para-index={para.para_index} data-slice-start-cp={0}>
        <ReadingInlineImage resourceId={para.resource_id} alt={para.image_alt} />
      </div>
    );
  }
  const previewColorSpec = HIGHLIGHT_COLORS[previewColor] ?? HIGHLIGHT_COLORS.brass;
  const segs = segmentParagraphSliceWithHighlights(para.para_index, sliceText, sliceStartCp, renderHighlights);
  const cls = `rr-para is-${para.block_type}${flashPara === para.para_index ? " is-flash" : ""}`;
  return (
    <p
      className={cls}
      data-para-index={para.para_index}
      data-slice-start-cp={sliceStartCp}
      data-slice-text={sliceText}
      data-raw-text={para.text}
      onClick={() => onSetAnchor(para.para_index, sliceStartCp)}
    >
      {isPartnerHere && <span className="rr-partner-marker" aria-label="对方读到这里">他在这里</span>}
      {!isCont && bookmarks.some((b) => b.kind === "wait" && b.status !== "released" && b.para_index === para.para_index) && (
        <span className="rr-partner-marker" style={{ borderStyle: "solid" }} aria-label="等待书签">等我一起读</span>
      )}
      {segs.map((seg, si) => {
        const hasPreview = seg.highlights.some((h) => h.id === PREVIEW_HL_ID);
        const savedHls = seg.highlights.filter((h) => h.id !== PREVIEW_HL_ID);
        if (!hasPreview && savedHls.length === 0) return <span key={si}>{seg.text}</span>;

        const top = savedHls.length > 0 ? savedHls[savedHls.length - 1] : null;
        const styleVars: Record<string, string> = {};
        const classes: string[] = [];
        if (top) {
          const cSpec = HIGHLIGHT_COLORS[top.color_key as ReadingColorKey] ?? HIGHLIGHT_COLORS.brass;
          styleVars["--hl-bg"] = themeSpec.isDark ? cSpec.bgDark : cSpec.bgLight;
          styleVars["--hl-line"] = themeSpec.isDark ? cSpec.lineDark : cSpec.lineLight;
          classes.push("rr-hl", `style-${top.style}`, `author-${top.author_kind}`);
          if (savedHls.length > 1) classes.push("is-overlap");
          if (savedHls.some((h) => h.id === activeHighlightId)) classes.push("is-flash");
        }
        if (hasPreview) {
          styleVars["--preview-bg"] = themeSpec.isDark ? previewColorSpec.bgDark : previewColorSpec.bgLight;
          styleVars["--preview-line"] = themeSpec.isDark ? previewColorSpec.lineDark : previewColorSpec.lineLight;
          classes.push("rr-hl-preview", `preview-style-${previewStyle}`);
        }
        const openSaved = top
          ? () => onOpenHighlight(top.id, para.para_index, seg.startCp)
          : undefined;
        return (
          <span
            key={si}
            role={top ? "button" : undefined}
            tabIndex={top ? 0 : undefined}
            data-preview={hasPreview ? "true" : undefined}
            data-preview-style={hasPreview ? previewStyle : undefined}
            data-preview-color={hasPreview ? previewColor : undefined}
            className={classes.join(" ")}
            style={styleVars as CSSProperties}
            title={top ? `${top.author_kind === "user" ? "我" : "他"} · 点击查看批注` : undefined}
            onClick={openSaved ? (ev) => {
              const ws = window.getSelection();
              if (ws && !ws.isCollapsed) return;
              ev.stopPropagation();
              openSaved();
            } : undefined}
            onKeyDown={openSaved ? (ev) => {
              if (ev.key === "Enter" || ev.key === " ") {
                ev.preventDefault();
                openSaved();
              }
            } : undefined}
          >
            {seg.text}
          </span>
        );
      })}
    </p>
  );
}
