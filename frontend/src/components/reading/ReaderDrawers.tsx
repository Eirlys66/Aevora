import { useState } from "react";
import {
  searchReadingSpace,
  type ReadingChapterSummary,
  type ReadingCustomFont,
  type ReadingHighlight,
  type ReadingPreferences,
  type ReadingSearchHit,
} from "../../api/reading";
import { deleteReadingBookmark, releaseReadingBookmark, type ReadingBookmark } from "../../api/readingCoread";
import { errorMessage } from "../../format";
import ReaderHighlightsDrawer from "./ReaderHighlightsDrawer";
import ReaderSettingsDrawer from "./ReaderSettingsDrawer";
import { type ReadingModeValue } from "./ReadingModeSettings";

export type ReaderDrawerKind = "toc" | "search" | "settings" | "highlights" | "bookmarks" | "memory" | null;

export default function ReaderDrawers({
  kind,
  spaceId,
  chapters,
  currentChapter,
  prefs,
  customFonts,
  highlights,
  bookmarks,
  spaceKind,
  modeValue,
  onModeUpdated,
  ensureChapterOpened,
  activeHighlightId,
  onBookmarksChanged,
  onJumpBookmark,
  onSelectChapter,
  onJumpHit,
  onJumpHighlight,
  onChangePrefs,
  onFontUploaded,
  onHighlightsChanged,
  onClose,
  onError,
}: {
  kind: Exclude<ReaderDrawerKind, null | "memory">;
  spaceId: string;
  chapters: ReadingChapterSummary[];
  currentChapter: number;
  prefs: ReadingPreferences;
  customFonts: ReadingCustomFont[];
  highlights: ReadingHighlight[];
  bookmarks: ReadingBookmark[];
  spaceKind?: string;
  modeValue?: ReadingModeValue;
  onModeUpdated?: (next: ReadingModeValue) => void;
  ensureChapterOpened?: () => Promise<void>;
  activeHighlightId: string | null;
  onBookmarksChanged: () => void;
  onJumpBookmark: (bm: ReadingBookmark) => void;
  onSelectChapter: (chapterIndex: number) => void;
  onJumpHit: (chapterIndex: number, paraIndex: number) => void;
  onJumpHighlight: (h: ReadingHighlight) => void;
  onChangePrefs: (patch: Partial<ReadingPreferences>) => void;
  onFontUploaded: (font: ReadingCustomFont) => void;
  onHighlightsChanged: () => void;
  onClose: () => void;
  onError: (msg: string | null) => void;
}) {
  const [searchQ, setSearchQ] = useState("");
  const [hits, setHits] = useState<ReadingSearchHit[]>([]);
  const [searching, setSearching] = useState(false);

  const titles: Record<Exclude<ReaderDrawerKind, null | "memory">, string> = {
    toc: "目录",
    search: "全文搜索",
    settings: "Aa · 排版与读书灯",
    highlights: `划线与讨论 (${highlights.length})`,
    bookmarks: `共同书签 (${bookmarks.length})`,
  };

  async function doSearch() {
    if (!searchQ.trim()) return;
    setSearching(true);
    try {
      const res = await searchReadingSpace(spaceId, searchQ.trim());
      setHits(res.results);
    } catch (e) {
      onError(errorMessage(e));
    } finally {
      setSearching(false);
    }
  }

  return (
    <aside className="rr-side-panel" role="dialog" aria-label={titles[kind]}>
      <header className="rr-side-head">
        <h3>{titles[kind]}</h3>
        <button type="button" className="rr-btn is-icon" onClick={onClose} aria-label="收起侧栏">×</button>
      </header>
      <div className="rr-side-body">
        {kind === "toc" && chapters.map((ch) => {
          const disc = ch.discussion_count ?? 0;
          const priv = ch.partner_private_note_count ?? 0;
          return (
            <button
              key={ch.chapter_index}
              type="button"
              className={`rr-list-item${ch.chapter_index === currentChapter ? " is-active" : ""}`}
              onClick={() => onSelectChapter(ch.chapter_index)}
            >
              <strong>{ch.title}</strong>
              <span className="rr-toc-meta-row">
                <span className="rr-muted">{ch.paragraph_count} 段 · {ch.char_count} 字</span>
                {(disc > 0 || priv > 0) && (
                  <span className="rr-toc-badges">
                    {disc > 0 && <span className="rr-toc-badge">讨论 {disc}</span>}
                    {priv > 0 && <span className="rr-toc-badge is-private" aria-label={`${priv} 条私人批注`}><span aria-hidden="true">🔒</span> {priv}</span>}
                  </span>
                )}
              </span>
            </button>
          );
        })}

        {kind === "search" && (
          <>
            <div className="rr-row">
              <input
                className="rr-input"
                style={{ flex: 1 }}
                value={searchQ}
                onChange={(e) => setSearchQ(e.target.value)}
                onKeyDown={(e) => { if (e.key === "Enter") void doSearch(); }}
                placeholder="输入关键词…"
              />
              <button type="button" className="rr-btn is-primary" disabled={searching} onClick={() => void doSearch()}>查找</button>
            </div>
            <p className="rr-muted" style={{ margin: 0 }}>点击结果仅跳转浏览，不会把跳过的章节标成已读。</p>
            {hits.map((hit, idx) => (
              <button key={`${hit.para_index}-${idx}`} type="button" className="rr-list-item" onClick={() => onJumpHit(hit.chapter_index, hit.para_index)}>
                <span className="rr-muted">{hit.chapter_title}</span>
                <span style={{ fontSize: 13 }}>{hit.snippet}</span>
              </button>
            ))}
            {!searching && searchQ.trim() && hits.length === 0 && <p className="rr-muted">未找到匹配内容。</p>}
          </>
        )}

        {kind === "settings" && (
          <ReaderSettingsDrawer
            spaceId={spaceId}
            spaceKind={spaceKind}
            modeValue={modeValue}
            onModeUpdated={onModeUpdated}
            prefs={prefs}
            customFonts={customFonts}
            onChangePrefs={onChangePrefs}
            onFontUploaded={onFontUploaded}
            onError={onError}
          />
        )}

        {kind === "highlights" && (
          <ReaderHighlightsDrawer
            highlights={highlights}
            activeHighlightId={activeHighlightId}
            ensureChapterOpened={ensureChapterOpened}
            onJumpHighlight={onJumpHighlight}
            onHighlightsChanged={onHighlightsChanged}
            onError={onError}
          />
        )}

        {kind === "bookmarks" && (
          <>
            {bookmarks.length === 0 && <p className="rr-muted">还没有夹入书签。点击顶栏「夹书签」可在当前位置留下「等我一起读」或留言。</p>}
            {bookmarks.map((bm) => (
              <div key={bm.id} className="rr-list-item">
                <div className="rr-meta-row">
                  <span className={`rr-badge${bm.kind === "wait" && bm.status !== "released" ? " is-brass" : ""}`}>
                    {bm.kind === "wait" ? "等待书签" : "留言书签"}
                  </span>
                  <span className="rr-badge">
                    {bm.status === "released" ? "已解除" : bm.status === "partner_arrived" ? "他已到达" : bm.status === "both_arrived" ? "双方到齐" : "等待中"}
                  </span>
                  <span>第 {bm.chapter_index + 1} 章</span>
                </div>
                {bm.quote_preview && <blockquote className="rr-quote">{bm.quote_preview}</blockquote>}
                {bm.message && <p style={{ margin: 0, fontSize: 13 }}>{bm.message}</p>}
                <div className="rr-actions">
                  <button type="button" className="rr-btn" onClick={() => onJumpBookmark(bm)}>跳到此处</button>
                  {bm.kind === "wait" && bm.status !== "released" && (
                    <button type="button" className="rr-btn is-primary" onClick={() => void releaseReadingBookmark(bm.id).then(onBookmarksChanged).catch((e) => onError(errorMessage(e)))}>确认继续（解除）</button>
                  )}
                  <button type="button" className="rr-btn is-danger" onClick={() => void deleteReadingBookmark(bm.id).then(onBookmarksChanged).catch((e) => onError(errorMessage(e)))}>移除</button>
                </div>
              </div>
            ))}
          </>
        )}
      </div>
    </aside>
  );
}
