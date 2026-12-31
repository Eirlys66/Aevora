import { useEffect, useState, type CSSProperties } from "react";
import type { ReadingColorKey, ReadingHighlightStyle } from "../../api/reading";
import { codePointLength } from "../../reading/anchors";
import { HIGHLIGHT_COLORS, type ReadingThemeSpec } from "../../reading/themes";
import ReaderNoteEditor from "./ReaderNoteEditor";
import type { SelectionDraft } from "./useReaderSelection";

const STYLE_OPTIONS: Array<{ key: ReadingHighlightStyle; label: string }> = [
  { key: "highlight", label: "高亮" },
  { key: "underline", label: "下划线" },
  { key: "wavy", label: "波浪线" },
];

const LONG_QUOTE_CP = 60;

export default function ReaderSelectionBar({
  selection,
  themeSpec,
  selStyle,
  onSelectStyle,
  selColor,
  onSelectColor,
  selExcerpt,
  onToggleExcerpt,
  selVisibility,
  onSelectVisibility,
  noteExpanded,
  onToggleNoteExpanded,
  selNote,
  onChangeNote,
  canCrossPage,
  savingSel,
  onStartCrossPage,
  onCancel,
  onSave,
}: {
  selection: SelectionDraft;
  themeSpec: ReadingThemeSpec;
  selStyle: ReadingHighlightStyle;
  onSelectStyle: (style: ReadingHighlightStyle) => void;
  selColor: ReadingColorKey;
  onSelectColor: (color: ReadingColorKey) => void;
  selExcerpt: boolean;
  onToggleExcerpt: (next: boolean) => void;
  selVisibility: "private" | "space";
  onSelectVisibility: (vis: "private" | "space") => void;
  noteExpanded: boolean;
  onToggleNoteExpanded: (next: boolean) => void;
  selNote: string;
  onChangeNote: (val: string) => void;
  canCrossPage: boolean;
  savingSel: boolean;
  onStartCrossPage: () => void;
  onCancel: () => void;
  onSave: () => void;
}) {
  const [expandedQuote, setExpandedQuote] = useState(false);

  useEffect(() => {
    setExpandedQuote(false);
  }, [selection.quoteText]);

  const charCount = codePointLength(selection.quoteText.replace(/\n/g, ""));
  const isLongQuote = charCount > LONG_QUOTE_CP;
  const activeColorSpec = HIGHLIGHT_COLORS[selColor] ?? HIGHLIGHT_COLORS.brass;
  const activeStyleLabel = STYLE_OPTIONS.find((o) => o.key === selStyle)?.label ?? "高亮";
  const sampleVars: CSSProperties = {
    ["--sample-bg" as string]: themeSpec.isDark ? activeColorSpec.bgDark : activeColorSpec.bgLight,
    ["--sample-line" as string]: themeSpec.isDark ? activeColorSpec.lineDark : activeColorSpec.lineLight,
  };
  const hasDraftNote = Boolean(selNote.trim());

  return (
    <div
      className={`rr-selection-bar${noteExpanded ? " is-expanded" : " is-compact"}`}
      role="dialog"
      aria-label={noteExpanded ? "写批注" : "划线工具栏"}
    >
      <div className="rr-selection-meta">
        <span className="rr-selection-count">已选 {charCount} 字</span>
        <span className="rr-selection-pen">{activeStyleLabel} · {activeColorSpec.label}</span>
      </div>

      <div className="rr-quote-wrap">
        <blockquote className={`rr-quote rr-sel-quote${(isLongQuote || !noteExpanded) && !expandedQuote ? " is-clamped" : ""}`}>
          {selection.quoteText}
        </blockquote>
        {(isLongQuote || (!noteExpanded && charCount > 24)) && (
          <button
            type="button"
            className="rr-link-btn rr-quote-toggle"
            aria-expanded={expandedQuote}
            onClick={() => setExpandedQuote((prev) => !prev)}
          >
            {expandedQuote ? "收起" : "查看全文"}
          </button>
        )}
      </div>

      <div className="rr-row rr-style-row" role="group" aria-label="线型选择">
        {STYLE_OPTIONS.map((opt) => {
          const active = selStyle === opt.key;
          return (
            <button
              key={opt.key}
              type="button"
              disabled={savingSel}
              aria-pressed={active}
              className={`rr-btn rr-style-btn${active ? " is-active" : ""}`}
              style={sampleVars}
              onClick={() => onSelectStyle(opt.key)}
            >
              <span className={`rr-style-sample is-${opt.key}`} aria-hidden="true">文</span>
              <span>{opt.label}</span>
              {active && <span className="rr-style-check" aria-hidden="true">✓</span>}
            </button>
          );
        })}
      </div>

      <div className="rr-row rr-color-row" role="group" aria-label="颜色选择">
        {(Object.keys(HIGHLIGHT_COLORS) as ReadingColorKey[]).map((ck) => {
          const spec = HIGHLIGHT_COLORS[ck];
          const active = selColor === ck;
          const bg = themeSpec.isDark ? spec.lineDark : spec.lineLight;
          return (
            <button
              key={ck}
              type="button"
              disabled={savingSel}
              aria-label={`颜色 ${spec.label}`}
              aria-pressed={active}
              title={spec.label}
              className={`rr-color-dot${active ? " is-active" : ""}${themeSpec.isDark ? " is-on-dark" : ""}`}
              style={{ background: bg }}
              onClick={() => onSelectColor(ck)}
            >
              {active && <span className="rr-dot-check" aria-hidden="true">✓</span>}
            </button>
          );
        })}
      </div>

      {noteExpanded ? (
        <ReaderNoteEditor
          selNote={selNote}
          onChangeNote={onChangeNote}
          selVisibility={selVisibility}
          onSelectVisibility={onSelectVisibility}
          selExcerpt={selExcerpt}
          onToggleExcerpt={onToggleExcerpt}
          canCrossPage={canCrossPage}
          savingSel={savingSel}
          onCollapse={() => onToggleNoteExpanded(false)}
          onStartCrossPage={onStartCrossPage}
          onCancel={onCancel}
          onSave={onSave}
        />
      ) : (
        <>
          <div className="rr-row rr-sel-opts-row">
            <div className="rr-vis-group" role="group" aria-label="可见范围">
              <button
                type="button"
                disabled={savingSel}
                aria-pressed={selVisibility === "space"}
                className={`rr-vis-pill${selVisibility === "space" ? " is-active" : ""}`}
                onClick={() => onSelectVisibility("space")}
              >
                共读可见
              </button>
              <button
                type="button"
                disabled={savingSel}
                aria-pressed={selVisibility === "private"}
                className={`rr-vis-pill${selVisibility === "private" ? " is-active" : ""}`}
                onClick={() => onSelectVisibility("private")}
              >
                仅自己可见
              </button>
            </div>
            <label className="rr-row rr-sel-excerpt-label" style={{ fontSize: 12 }}>
              <input type="checkbox" disabled={savingSel} checked={selExcerpt} onChange={(e) => onToggleExcerpt(e.target.checked)} />
              摘抄
            </label>
          </div>
          {hasDraftNote && (
            <div className="rr-draft-hint" role="status">
              <span className="rr-draft-hint-badge">
                含批注草稿 · {selVisibility === "private" ? "仅自己可见" : "共读可见"}
              </span>
              <span className="rr-draft-hint-text">{selNote.trim()}</span>
            </div>
          )}
          <div className="rr-actions rr-compact-actions">
            <div className="rr-actions">
              <button type="button" className="rr-btn" disabled={savingSel} onClick={() => onToggleNoteExpanded(true)}>
                {hasDraftNote ? "继续写批注" : "写批注"}
              </button>
              {canCrossPage && (
                <button type="button" className="rr-btn rr-btn-subtle" disabled={savingSel} onClick={onStartCrossPage}>跨页续选</button>
              )}
            </div>
            <div className="rr-actions">
              <button type="button" className="rr-btn" disabled={savingSel} onClick={onCancel}>取消</button>
              <button type="button" className="rr-btn is-primary" disabled={savingSel} onClick={onSave}>
                {savingSel ? "保存中…" : (hasDraftNote ? "保存批注" : "保存划线")}
              </button>
            </div>
          </div>
        </>
      )}
    </div>
  );
}
