import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  getReadingChapter,
  getReadingPreferences,
  getReadingProgress,
  getReadingToc,
  listReadingFonts,
  listReadingHighlights,
  saveReadingPreferences,
  type ReadingChapterSummary,
  type ReadingColorKey,
  type ReadingCustomFont,
  type ReadingHighlight,
  type ReadingParagraph,
  type ReadingPreferences,
  type ReadingProgress,
  type ReadingSpaceMeta,
} from "../../api/reading";
import { listReadingBookmarks, type ReadingBookmark } from "../../api/readingCoread";
import { errorMessage } from "../../format";
import { codePointLength, computePageBreaks, createScrollTrack, type PageBlock, type ScrollTrackState } from "../../reading/anchors";
import { measureVisibleAnchor } from "./readerDom";
import type { ReaderDrawerKind } from "./ReaderDrawers";
import { useChapterOpenSync } from "./useChapterOpenSync";
import { useProgressQueue } from "./useProgressQueue";
import { useReaderNavigation } from "./useReaderNavigation";

export const DEFAULT_READING_PREFS: ReadingPreferences = {
  book_id: "__default__",
  theme_key: "follow",
  layout_mode: "scroll",
  page_columns: 1,
  font_family: "serif",
  custom_font_id: null,
  custom_font_name: "",
  font_size: 18,
  line_height: 1.85,
  paragraph_spacing: 14,
  page_margin: 24,
  brightness: 1.0,
  user_highlight_color: "brass",
  persona_highlight_color: "sage",
  hide_annotations: false,
  hide_partner_position: false,
};

export function useBookReaderSession({
  spaceId,
  bookId,
  initialPara,
  initialHighlightId,
  initialDrawer,
  onError,
}: {
  spaceId: string;
  bookId?: string;
  initialPara?: number;
  initialHighlightId?: string;
  initialDrawer?: ReaderDrawerKind;
  onError: (msg: string | null) => void;
}) {
  const [space, setSpace] = useState<ReadingSpaceMeta | null>(null);
  const [chapters, setChapters] = useState<ReadingChapterSummary[]>([]);
  const [chapterIndex, setChapterIndex] = useState(0);
  const [paragraphs, setParagraphs] = useState<ReadingParagraph[]>([]);
  const [highlights, setHighlights] = useState<ReadingHighlight[]>([]);
  const [chapterHighlights, setChapterHighlights] = useState<ReadingHighlight[]>([]);
  const [chapterPrivateNoteCount, setChapterPrivateNoteCount] = useState(0);
  const [bookmarks, setBookmarks] = useState<ReadingBookmark[]>([]);
  const [prefs, setPrefs] = useState<ReadingPreferences>(DEFAULT_READING_PREFS);
  const [customFonts, setCustomFonts] = useState<ReadingCustomFont[]>([]);
  const [progress, setProgress] = useState<ReadingProgress | null>(null);
  const [partnerProgress, setPartnerProgress] = useState<ReadingProgress | null>(null);
  const [drawer, setDrawer] = useState<ReaderDrawerKind>(initialDrawer ?? null);
  const [activeHighlightId, setActiveHighlightId] = useState<string | null>(initialHighlightId ?? null);
  const [flashPara, setFlashPara] = useState<number | null>(initialPara ?? null);
  const [pageIndex, setPageIndex] = useState(0);
  const defaultSelColor: ReadingColorKey = prefs.user_highlight_color;
  const [loading, setLoading] = useState(true);
  const [viewportWidth, setViewportWidth] = useState(() => (typeof window !== "undefined" ? window.innerWidth : 1024));
  const [viewportHeight, setViewportHeight] = useState(() => (typeof window !== "undefined" ? window.innerHeight : 768));
  const [restoreSeq, setRestoreSeq] = useState(0);

  const scrollRef = useRef<HTMLDivElement | null>(null);
  const anchorRef = useRef<{ chapterIndex: number; paraIndex: number; charOffset: number }>({
    chapterIndex: 0, paraIndex: initialPara ?? 0, charOffset: 0,
  });
  const scrollTrackRef = useRef<ScrollTrackState>(
    createScrollTrack({ chapterIndex: 0, paraIndex: initialPara ?? 0, charOffset: 0 }, 0),
  );
  const scrollTimerRef = useRef<number | null>(null);
  const programmaticScrollRef = useRef<boolean>(false);
  const needsRestoreRef = useRef<boolean>(true);
  const hasScrolledRef = useRef<boolean>(false);
  const paragraphsRef = useRef<ReadingParagraph[]>([]);
  paragraphsRef.current = paragraphs;
  const prefsPendingRef = useRef<Partial<ReadingPreferences>>({});
  const prefsInFlightRef = useRef<boolean>(false);
  const prefsEpochRef = useRef<number>(0);
  const prefsTargetBookRef = useRef<string>(bookId || "__default__");
  if (space?.book_id) prefsTargetBookRef.current = space.book_id;
  else if (bookId) prefsTargetBookRef.current = bookId;

  const openSync = useChapterOpenSync(spaceId);
  const progressQueue = useProgressQueue({ spaceId, onProgressUpdated: (p) => setProgress(p), onError });

  useEffect(() => {
    const onResize = () => {
      needsRestoreRef.current = true;
      setViewportWidth(window.innerWidth);
      setViewportHeight(window.innerHeight);
    };
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, []);

  const loadBookmarks = useCallback(async () => {
    try { const res = await listReadingBookmarks(spaceId); setBookmarks(res.bookmarks); } catch { /* ignore */ }
  }, [spaceId]);

  const loadToc = useCallback(async () => {
    try {
      const tocRes = await getReadingToc(spaceId);
      setChapters(tocRes.chapters);
      const cur = tocRes.chapters.find((c) => c.chapter_index === anchorRef.current.chapterIndex);
      if (cur) setChapterPrivateNoteCount(cur.partner_private_note_count ?? 0);
    } catch {
      /* keep existing toc snapshot */
    }
  }, [spaceId]);

  const loadHighlights = useCallback(async () => {
    try {
      const [allRes, chRes] = await Promise.all([listReadingHighlights(spaceId), getReadingChapter(spaceId, chapterIndex)]);
      setHighlights(allRes.highlights);
      setChapterHighlights(chRes.highlights);
      setChapterPrivateNoteCount(chRes.chapter.partner_private_note_count ?? 0);
    } catch (e) {
      onError(errorMessage(e));
    }
  }, [spaceId, chapterIndex, onError]);

  const loadChapter = useCallback(async (chIdx: number, targetPara?: number, targetOffset = 0) => {
    if (scrollTimerRef.current !== null) {
      window.clearTimeout(scrollTimerRef.current);
      scrollTimerRef.current = null;
    }
    const loadSeq = openSync.beginChapterLoad();
    const res = await getReadingChapter(spaceId, chIdx);
    if (!openSync.isLoadCurrent(loadSeq)) return res;
    setSpace(res.space);
    setChapterIndex(chIdx);
    setParagraphs(res.paragraphs);
    setChapterHighlights(res.highlights);
    setChapterPrivateNoteCount(res.chapter.partner_private_note_count ?? 0);
    hasScrolledRef.current = false;
    needsRestoreRef.current = true;
    const pIdx = targetPara !== undefined ? targetPara : (res.paragraphs[0]?.para_index ?? 0);
    anchorRef.current = { chapterIndex: chIdx, paraIndex: pIdx, charOffset: targetOffset };
    scrollTrackRef.current = createScrollTrack({ chapterIndex: chIdx, paraIndex: pIdx, charOffset: targetOffset }, 0);
    setRestoreSeq((s) => s + 1);
    setFlashPara(targetPara !== undefined ? targetPara : null);
    openSync.markChapterLoaded(loadSeq, res.space, chIdx);
    return res;
  }, [spaceId, openSync.beginChapterLoad, openSync.isLoadCurrent, openSync.markChapterLoaded]);

  useEffect(() => {
    let cancelled = false;
    prefsEpochRef.current = 0;
    prefsPendingRef.current = {};
    setLoading(true);
    (async () => {
      try {
        const [tocRes, progRes, hlRes, fontRes] = await Promise.all([
          getReadingToc(spaceId), getReadingProgress(spaceId), listReadingHighlights(spaceId),
          listReadingFonts().catch(() => ({ fonts: [] as ReadingCustomFont[] })),
        ]);
        if (cancelled) return;
        setSpace(tocRes.space); setChapters(tocRes.chapters);
        setProgress(progRes.self); setPartnerProgress(progRes.partner);
        progressQueue.syncRevision(progRes.self);
        setHighlights(hlRes.highlights); setCustomFonts(fontRes.fonts);
        void loadBookmarks();

        const prefRes = await getReadingPreferences(bookId || tocRes.space.book_id);
        if (!cancelled && prefsEpochRef.current === 0) {
          setPrefs(prefRes.preferences);
        }

        let startChapter = progRes.self?.chapter_index ?? 0;
        const startPara = initialPara !== undefined ? initialPara : progRes.self?.para_index;
        const startOffset = initialPara !== undefined ? 0 : (progRes.self?.char_offset ?? 0);
        if (initialPara !== undefined) {
          const found = tocRes.chapters.find((c) => initialPara >= c.paragraph_start && initialPara < c.paragraph_start + c.paragraph_count);
          if (found) startChapter = found.chapter_index;
        } else if (!progRes.self) {
          const firstTextChapter = tocRes.chapters.find((c) => c.char_count > 0);
          if (firstTextChapter) startChapter = firstTextChapter.chapter_index;
        }
        if (startChapter >= tocRes.chapters.length) startChapter = 0;
        await loadChapter(startChapter, startPara, startOffset);
      } catch (e) {
        if (!cancelled) onError(errorMessage(e));
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => { cancelled = true; };
  }, [spaceId, bookId, initialPara, loadChapter, loadBookmarks, onError, progressQueue.syncRevision]);

  const paraMap = useMemo(() => new Map(paragraphs.map((p) => [p.para_index, p])), [paragraphs]);
  const pageCapacity = useMemo(() => {
    const contentW = Math.min(viewportWidth - prefs.page_margin * 2, prefs.page_columns === 2 ? 1060 : 760);
    const colW = prefs.page_columns === 2 && viewportWidth > 780 ? (contentW - 28) / 2 : contentW;
    const charsPerLine = Math.max(10, Math.floor(colW / (prefs.font_size * 1.02)));
    const availH = Math.max(260, viewportHeight - 170);
    const linesPerCol = Math.max(4, Math.floor(availH / (prefs.font_size * prefs.line_height)));
    const cols = prefs.page_columns === 2 && viewportWidth > 780 ? 2 : 1;
    return Math.max(120, charsPerLine * linesPerCol * cols);
  }, [viewportWidth, viewportHeight, prefs.page_margin, prefs.font_size, prefs.line_height, prefs.page_columns]);

  const pages = useMemo(() => {
    const blocks: PageBlock[] = paragraphs.map((p) => ({
      paraIndex: p.para_index, chapterIndex: p.chapter_index, text: p.text,
      weight: Math.max(18, codePointLength(p.text) + (p.block_type === "image" ? 180 : 12)),
    }));
    return computePageBreaks(blocks, pageCapacity);
  }, [paragraphs, pageCapacity]);

  const drainPrefsQueue = useCallback(async () => {
    if (prefsInFlightRef.current) return;
    prefsInFlightRef.current = true;
    try {
      while (Object.keys(prefsPendingRef.current).length > 0) {
        const batch = prefsPendingRef.current;
        prefsPendingRef.current = {};
        const sentEpoch = prefsEpochRef.current;
        const targetBookId = prefsTargetBookRef.current;
        const res = await saveReadingPreferences(targetBookId, batch);
        // 仅在无更新的本地偏好改动时才用服务端回包同步状态，杜绝乱序回包回退用户最后选择。
        if (prefsEpochRef.current === sentEpoch && Object.keys(prefsPendingRef.current).length === 0) {
          setPrefs(res.preferences);
        }
      }
    } catch (e) {
      onError(errorMessage(e));
    } finally {
      prefsInFlightRef.current = false;
      if (Object.keys(prefsPendingRef.current).length > 0) {
        void drainPrefsQueue();
      }
    }
  }, [onError]);

  const handleChangePrefs = useCallback((patch: Partial<ReadingPreferences>) => {
    needsRestoreRef.current = true;
    if (prefs.layout_mode === "scroll" && scrollRef.current) {
      const m = measureVisibleAnchor(scrollRef.current);
      if (m) anchorRef.current = { chapterIndex, paraIndex: m.paraIndex, charOffset: m.charOffset };
    }
    prefsEpochRef.current += 1;
    prefsPendingRef.current = { ...prefsPendingRef.current, ...patch };
    setPrefs((prev) => ({ ...prev, ...patch }));
    void drainPrefsQueue();
  }, [prefs.layout_mode, chapterIndex, drainPrefsQueue]);

  const nav = useReaderNavigation({
    chapterIndex, chapters, pages, pageIndex, setPageIndex, prefs, loading, drawer, viewportHeight, restoreSeq,
    scrollRef, anchorRef, scrollTrackRef, scrollTimerRef, programmaticScrollRef, needsRestoreRef, hasScrolledRef,
    progressQueue, loadChapter,
  });

  const closeDrawerRestoreAnchor = useCallback(() => { needsRestoreRef.current = true; setDrawer(null); }, []);
  const setAnchor = useCallback((pIdx: number, offset: number) => {
    anchorRef.current = { chapterIndex, paraIndex: pIdx, charOffset: offset };
  }, [chapterIndex]);

  return {
    space,
    setSpace,
    openSyncState: openSync.openSyncState,
    openSyncError: openSync.openSyncError,
    ensureChapterOpened: openSync.ensureChapterOpened,
    retryChapterOpen: openSync.retryChapterOpen,
    chapters, chapterIndex, paragraphs, highlights, chapterHighlights, bookmarks,
    prefs, customFonts, setCustomFonts, progress, partnerProgress, drawer, setDrawer,
    activeHighlightId, setActiveHighlightId, flashPara, pageIndex, pages, paraMap,
    defaultSelColor, loading, scrollRef, anchorRef, paragraphsRef, progressQueue,
    loadBookmarks, loadHighlights, loadToc, loadChapter, chapterPrivateNoteCount, handleChangePrefs, closeDrawerRestoreAnchor, setAnchor,
    ...nav,
  };
}
