import { useCallback, useEffect, useRef } from "react";
import { recordReadingActivity } from "../../api/readingMemorial";

const FLUSH_INTERVAL_MS = 30_000;

/**
 * 统计前台真实可见阅读时长：
 * - 仅在 document.visibilityState === "visible" 时累计；
 * - 切后台、切换章节、离开阅读器或页面隐藏时上报；
 * - 瞬时网络错误静默吞掉，绝不阻塞正常阅读。
 */
export function useReadingActivityTracker({
  spaceId,
  chapterIndex,
  enabled,
}: {
  spaceId: string;
  chapterIndex: number;
  enabled: boolean;
}) {
  const visibleSinceRef = useRef<number | null>(null);
  const accumMsRef = useRef(0);
  const chapterRef = useRef(chapterIndex);
  const spaceIdRef = useRef(spaceId);
  const enabledRef = useRef(enabled);

  spaceIdRef.current = spaceId;
  enabledRef.current = enabled;

  const pauseTimer = useCallback(() => {
    if (visibleSinceRef.current !== null) {
      accumMsRef.current += Math.max(0, Date.now() - visibleSinceRef.current);
      visibleSinceRef.current = null;
    }
  }, []);

  const startTimerIfVisible = useCallback(() => {
    if (enabledRef.current && document.visibilityState === "visible" && visibleSinceRef.current === null) {
      visibleSinceRef.current = Date.now();
    }
  }, []);

  const flushActivity = useCallback((keepalive = true, targetChapter?: number) => {
    pauseTimer();
    const wholeSec = Math.floor(accumMsRef.current / 1000);
    if (wholeSec >= 1 && spaceIdRef.current && enabledRef.current) {
      accumMsRef.current -= wholeSec * 1000;
      void recordReadingActivity(
        spaceIdRef.current,
        {
          engagement_kind: "deep_read",
          active_seconds: wholeSec,
          chapter_index: targetChapter ?? chapterRef.current,
        },
        { keepalive },
      ).catch(() => undefined);
    }
    startTimerIfVisible();
  }, [pauseTimer, startTimerIfVisible]);

  useEffect(() => {
    if (chapterRef.current !== chapterIndex) {
      flushActivity(true, chapterRef.current);
      chapterRef.current = chapterIndex;
    }
  }, [chapterIndex, flushActivity]);

  useEffect(() => {
    if (!enabled) {
      pauseTimer();
      return;
    }
    startTimerIfVisible();
    const onVisibility = () => {
      if (document.visibilityState === "hidden") {
        flushActivity(true);
      } else {
        startTimerIfVisible();
      }
    };
    const onPageHide = () => flushActivity(true);
    const timer = window.setInterval(() => {
      if (document.visibilityState === "visible") flushActivity(false);
    }, FLUSH_INTERVAL_MS);
    document.addEventListener("visibilitychange", onVisibility);
    window.addEventListener("pagehide", onPageHide);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisibility);
      window.removeEventListener("pagehide", onPageHide);
      flushActivity(true);
    };
  }, [enabled, spaceId, flushActivity, pauseTimer, startTimerIfVisible]);

  return { flushActivity };
}
