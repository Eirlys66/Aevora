import { useCallback, useEffect, useRef, useState } from "react";
import { openReadingChapter, type ReadingSpaceMeta } from "../../api/reading";
import { errorMessage } from "../../format";

export type ChapterOpenSyncState = "idle" | "syncing" | "opened" | "failed";

interface OpenTarget {
  seq: number;
  spaceId: string;
  spaceKind: ReadingSpaceMeta["space_kind"];
  chapterIndex: number;
  versionId: string | null;
  roundNumber: number;
}

function targetKey(t: OpenTarget): string {
  return `${t.spaceId}:${t.versionId ?? ""}:${t.roundNumber}:${t.chapterIndex}`;
}

export function useChapterOpenSync(spaceId: string) {
  const [openSyncState, setOpenSyncState] = useState<ChapterOpenSyncState>("idle");
  const [openSyncError, setOpenSyncError] = useState<string | null>(null);
  const mountedRef = useRef(true);
  const loadSeqRef = useRef(0);
  const targetRef = useRef<OpenTarget | null>(null);
  const inFlightRef = useRef<Promise<void> | null>(null);
  const openedKeysRef = useRef<Set<string>>(new Set());

  useEffect(() => {
    mountedRef.current = true;
    openedKeysRef.current.clear();
    targetRef.current = null;
    inFlightRef.current = null;
    setOpenSyncState("idle");
    setOpenSyncError(null);
    return () => {
      mountedRef.current = false;
      loadSeqRef.current += 1;
      targetRef.current = null;
      inFlightRef.current = null;
    };
  }, [spaceId]);

  const beginChapterLoad = useCallback(() => {
    loadSeqRef.current += 1;
    targetRef.current = null;
    inFlightRef.current = null;
    if (mountedRef.current) {
      setOpenSyncState("idle");
      setOpenSyncError(null);
    }
    return loadSeqRef.current;
  }, []);

  const isLoadCurrent = useCallback((seq: number) => mountedRef.current && loadSeqRef.current === seq, []);

  const runOpen = useCallback((target: OpenTarget): Promise<void> => {
    const key = targetKey(target);
    if (target.spaceKind !== "coread" || openedKeysRef.current.has(key)) {
      if (mountedRef.current && loadSeqRef.current === target.seq) {
        setOpenSyncState(target.spaceKind === "coread" ? "opened" : "idle");
        setOpenSyncError(null);
      }
      return Promise.resolve();
    }
    if (mountedRef.current && loadSeqRef.current === target.seq) {
      setOpenSyncState("syncing");
      setOpenSyncError(null);
    }
    const p = openReadingChapter(target.spaceId, target.chapterIndex, {
      version_id: target.versionId,
      round_number: target.roundNumber,
    })
      .then(() => {
        openedKeysRef.current.add(key);
        if (mountedRef.current && loadSeqRef.current === target.seq) {
          setOpenSyncState("opened");
          setOpenSyncError(null);
        }
      })
      .catch((e) => {
        const msg = errorMessage(e);
        if (mountedRef.current && loadSeqRef.current === target.seq) {
          setOpenSyncState("failed");
          setOpenSyncError(msg);
        }
        throw new Error(msg || "章节开放状态同步失败");
      })
      .finally(() => {
        if (inFlightRef.current === p) inFlightRef.current = null;
      });
    inFlightRef.current = p;
    return p;
  }, []);

  const markChapterLoaded = useCallback((seq: number, meta: ReadingSpaceMeta, chIdx: number) => {
    if (!mountedRef.current || loadSeqRef.current !== seq) return;
    const target: OpenTarget = {
      seq,
      spaceId,
      spaceKind: meta.space_kind,
      chapterIndex: chIdx,
      versionId: meta.version?.id ?? null,
      roundNumber: meta.current_round,
    };
    targetRef.current = target;
    if (meta.space_kind !== "coread") {
      setOpenSyncState("idle");
      setOpenSyncError(null);
      return;
    }
    // 正文正常阅读不受阻；失败只更新轻量状态供重试与共读操作前再次同步。
    void runOpen(target).catch(() => undefined);
  }, [spaceId, runOpen]);

  const retryChapterOpen = useCallback(async () => {
    const target = targetRef.current;
    if (!target || target.spaceKind !== "coread") return;
    if (inFlightRef.current) return inFlightRef.current;
    await runOpen(target);
  }, [runOpen]);

  const ensureChapterOpened = useCallback(async () => {
    const target = targetRef.current;
    if (!target || target.spaceKind !== "coread") return;
    if (openedKeysRef.current.has(targetKey(target))) return;
    if (inFlightRef.current) return inFlightRef.current;
    await runOpen(target);
  }, [runOpen]);

  return {
    openSyncState,
    openSyncError,
    beginChapterLoad,
    isLoadCurrent,
    markChapterLoaded,
    retryChapterOpen,
    ensureChapterOpened,
  };
}
