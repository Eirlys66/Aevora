import { useCallback, useEffect, type Dispatch, type MutableRefObject, type RefObject, type SetStateAction } from "react";
import {
  type getReadingChapter,
  type ReadingChapterSummary,
  type ReadingPreferences,
} from "../../api/reading";
import {
  anchorToPageIndex,
  createScrollTrack,
  finalizeScrollTrack,
  stepScrollTrack,
  type PageSlice,
  type ScrollTrackState,
} from "../../reading/anchors";
import { measureVisibleAnchor, restoreExactAnchor } from "./readerDom";
import type { useProgressQueue } from "./useProgressQueue";

export function useReaderNavigation({
  chapterIndex,
  chapters,
  pages,
  pageIndex,
  setPageIndex,
  prefs,
  loading,
  drawer,
  viewportHeight,
  restoreSeq,
  scrollRef,
  anchorRef,
  scrollTrackRef,
  scrollTimerRef,
  programmaticScrollRef,
  needsRestoreRef,
  hasScrolledRef,
  progressQueue,
  loadChapter,
}: {
  chapterIndex: number;
  chapters: ReadingChapterSummary[];
  pages: PageSlice[];
  pageIndex: number;
  setPageIndex: Dispatch<SetStateAction<number>>;
  prefs: ReadingPreferences;
  loading: boolean;
  drawer: string | null;
  viewportHeight: number;
  restoreSeq: number;
  scrollRef: RefObject<HTMLDivElement>;
  anchorRef: MutableRefObject<{ chapterIndex: number; paraIndex: number; charOffset: number }>;
  scrollTrackRef: MutableRefObject<ScrollTrackState>;
  scrollTimerRef: MutableRefObject<number | null>;
  programmaticScrollRef: MutableRefObject<boolean>;
  needsRestoreRef: MutableRefObject<boolean>;
  hasScrolledRef: MutableRefObject<boolean>;
  progressQueue: ReturnType<typeof useProgressQueue>;
  loadChapter: (chIdx: number, targetPara?: number, targetOffset?: number) => ReturnType<typeof getReadingChapter>;
}) {
  useEffect(() => {
    if (loading || pages.length === 0) return;
    if (prefs.layout_mode === "paged") {
      setPageIndex(anchorToPageIndex(pages, anchorRef.current.paraIndex, anchorRef.current.charOffset));
      return;
    }
    if (scrollRef.current && needsRestoreRef.current) {
      programmaticScrollRef.current = true;
      restoreExactAnchor(scrollRef.current, anchorRef.current.paraIndex, anchorRef.current.charOffset);
      needsRestoreRef.current = false;
      requestAnimationFrame(() => {
        setTimeout(() => {
          if (scrollRef.current) {
            const cur = measureVisibleAnchor(scrollRef.current);
            const curAnchor = cur
              ? { chapterIndex, paraIndex: cur.paraIndex, charOffset: cur.charOffset }
              : { ...anchorRef.current };
            anchorRef.current = curAnchor;
            scrollTrackRef.current = createScrollTrack(curAnchor, scrollRef.current.scrollTop);
          }
          programmaticScrollRef.current = false;
        }, 120);
      });
    }
  }, [loading, pages, chapterIndex, restoreSeq, prefs.layout_mode, prefs.font_size, prefs.line_height, prefs.paragraph_spacing, prefs.page_columns, drawer, setPageIndex, scrollRef, anchorRef, scrollTrackRef, programmaticScrollRef, needsRestoreRef]);

  const flushCurrentPosition = useCallback((keepalive = false) => {
    if (scrollTimerRef.current !== null) {
      window.clearTimeout(scrollTimerRef.current);
      scrollTimerRef.current = null;
    }
    if (prefs.layout_mode === "scroll" && scrollRef.current && hasScrolledRef.current) {
      const m = measureVisibleAnchor(scrollRef.current);
      if (m) {
        anchorRef.current = { chapterIndex, paraIndex: m.paraIndex, charOffset: m.charOffset };
        progressQueue.enqueue(
          { chapterIndex, paraIndex: m.paraIndex, charOffset: m.charOffset, markRead: false },
          { immediate: true, keepalive },
        );
        return;
      }
    }
    progressQueue.flush(keepalive);
  }, [prefs.layout_mode, chapterIndex, progressQueue, scrollTimerRef, scrollRef, hasScrolledRef, anchorRef]);

  useEffect(() => {
    const onVisibility = () => {
      if (document.visibilityState === "hidden") flushCurrentPosition(true);
    };
    const onPageHide = () => flushCurrentPosition(true);
    document.addEventListener("visibilitychange", onVisibility);
    window.addEventListener("pagehide", onPageHide);
    return () => {
      document.removeEventListener("visibilitychange", onVisibility);
      window.removeEventListener("pagehide", onPageHide);
    };
  }, [flushCurrentPosition]);

  // 队列对象随渲染更新，普通重渲染不能取消尚未落库的滚动位置。
  useEffect(() => () => {
    if (scrollTimerRef.current !== null) window.clearTimeout(scrollTimerRef.current);
    scrollTimerRef.current = null;
  }, [scrollTimerRef, chapterIndex, prefs.layout_mode]);

  const handleScroll = useCallback(() => {
    if (programmaticScrollRef.current || !scrollRef.current || loading) return;
    const el = scrollRef.current;
    hasScrolledRef.current = true;
    const curTop = el.scrollTop;
    const vh = el.clientHeight || viewportHeight;
    scrollTrackRef.current = stepScrollTrack(scrollTrackRef.current, curTop, vh);
    const m = measureVisibleAnchor(el);
    if (m) anchorRef.current = { chapterIndex, paraIndex: m.paraIndex, charOffset: m.charOffset };
    if (scrollTimerRef.current !== null) window.clearTimeout(scrollTimerRef.current);
    scrollTimerRef.current = window.setTimeout(() => {
      scrollTimerRef.current = null;
      const container = scrollRef.current;
      const settled = container ? measureVisibleAnchor(container) : m;
      if (!settled) return;
      const settledAnchor = { chapterIndex, paraIndex: settled.paraIndex, charOffset: settled.charOffset };
      anchorRef.current = settledAnchor;
      const settledTop = container ? container.scrollTop : curTop;
      const settledVh = container ? (container.clientHeight || viewportHeight) : vh;
      const { nextTrack, readSpans } = finalizeScrollTrack(scrollTrackRef.current, settledAnchor, settledTop, settledVh);
      scrollTrackRef.current = nextTrack;
      // R2-01: only emit incremental continuous forward scroll spans; never backfill from chapter start!
      progressQueue.enqueue({
        chapterIndex,
        paraIndex: settledAnchor.paraIndex,
        charOffset: settledAnchor.charOffset,
        readSpans: readSpans.length > 0 ? readSpans : undefined,
        markRead: readSpans.length > 0,
      });
    }, 450);
  }, [chapterIndex, loading, viewportHeight, progressQueue, programmaticScrollRef, scrollRef, hasScrolledRef, scrollTrackRef, anchorRef, scrollTimerRef]);

  const handleTurnPage = useCallback(async (delta: number) => {
    if (prefs.layout_mode === "paged" && pages.length > 0) {
      const leaving = pages[pageIndex];
      const nextPage = pageIndex + delta;
      if (nextPage >= 0 && nextPage < pages.length) {
        const pg = pages[nextPage];
        anchorRef.current = { chapterIndex, paraIndex: pg.startParaIndex, charOffset: pg.startCharOffset };
        setPageIndex(nextPage);
        progressQueue.enqueue({
          chapterIndex,
          paraIndex: pg.startParaIndex,
          charOffset: pg.startCharOffset,
          readSpans: delta > 0 && leaving ? [[leaving.startParaIndex, leaving.startCharOffset, leaving.endParaIndex, leaving.endCharOffset]] : undefined,
          markRead: delta > 0 && Boolean(leaving),
        });
        return;
      }
    }
    const nextCh = chapterIndex + delta;
    if (nextCh >= 0 && nextCh < chapters.length) {
      const leaving = prefs.layout_mode === "paged" ? pages[pageIndex] : null;
      const loaded = await loadChapter(nextCh);
      const firstPara = loaded.paragraphs[0]?.para_index ?? 0;
      progressQueue.enqueue({
        chapterIndex: nextCh,
        paraIndex: firstPara,
        charOffset: 0,
        readSpans: delta > 0 && leaving ? [[leaving.startParaIndex, leaving.startCharOffset, leaving.endParaIndex, leaving.endCharOffset]] : undefined,
        markRead: delta > 0 && Boolean(leaving),
      });
    }
  }, [prefs.layout_mode, pages, pageIndex, chapterIndex, chapters.length, loadChapter, progressQueue, anchorRef, setPageIndex]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.target instanceof HTMLInputElement || e.target instanceof HTMLTextAreaElement || e.target instanceof HTMLSelectElement) return;
      if (e.key === "ArrowRight") void handleTurnPage(1);
      else if (e.key === "ArrowLeft") void handleTurnPage(-1);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [handleTurnPage]);

  return { flushCurrentPosition, handleScroll, handleTurnPage };
}
