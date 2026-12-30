import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError } from "../../api/client";
import { getReadingProgress, updateReadingProgress, type ReadingProgress } from "../../api/reading";
import { errorMessage } from "../../format";
import { mergeReadRangesLocal, mergeReadSpansLocal } from "../../reading/anchors";

export interface QueuedProgressUpdate {
  chapterIndex: number;
  paraIndex: number;
  charOffset: number;
  readRanges?: number[][];
  readSpans?: number[][];
  markRead?: boolean;
  forceRevision?: number;
}

export function useProgressQueue({
  spaceId,
  onProgressUpdated,
  onError,
}: {
  spaceId: string;
  onProgressUpdated: (progress: ReadingProgress) => void;
  onError: (msg: string | null) => void;
}) {
  const revisionRef = useRef<number>(0);
  const inFlightRef = useRef<boolean>(false);
  const pendingRef = useRef<QueuedProgressUpdate | null>(null);
  const mountedRef = useRef<boolean>(true);
  const [conflict, setConflict] = useState<{ latest: ReadingProgress | null; local: QueuedProgressUpdate } | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const syncRevision = useCallback((progress: ReadingProgress | null) => {
    revisionRef.current = progress?.revision ?? 0;
  }, []);

  const pump = useCallback(async (keepalive = false) => {
    if (inFlightRef.current) return;
    const item = pendingRef.current;
    if (!item) return;
    pendingRef.current = null;
    inFlightRef.current = true;

    try {
      const expected = item.forceRevision !== undefined ? item.forceRevision : revisionRef.current;
      const res = await updateReadingProgress(
        spaceId,
        {
          chapter_index: item.chapterIndex,
          para_index: item.paraIndex,
          char_offset: item.charOffset,
          read_ranges: item.readRanges && item.readRanges.length > 0 ? item.readRanges : undefined,
          read_spans: item.readSpans && item.readSpans.length > 0 ? item.readSpans : undefined,
          mark_read: Boolean(item.markRead && ((item.readRanges && item.readRanges.length > 0) || (item.readSpans && item.readSpans.length > 0))),
          expected_revision: expected,
        },
        keepalive ? { keepalive: true } : undefined,
      );
      revisionRef.current = res.progress.revision;
      if (mountedRef.current) {
        setConflict(null);
        onProgressUpdated(res.progress);
      }
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        const latestRes = await getReadingProgress(spaceId).catch(() => null);
        const latest = latestRes?.self ?? null;
        if (latest) revisionRef.current = latest.revision;
        if (mountedRef.current) {
          setConflict({ latest, local: item });
        }
      } else if (mountedRef.current) {
        onError(errorMessage(e));
      }
    } finally {
      inFlightRef.current = false;
      if (pendingRef.current) {
        void pump(false);
      }
    }
  }, [spaceId, onProgressUpdated, onError]);

  const enqueue = useCallback((update: QueuedProgressUpdate, opts?: { immediate?: boolean; keepalive?: boolean }) => {
    const prev = pendingRef.current;
    const mergedRanges = mergeReadRangesLocal(prev?.readRanges ?? [], update.readRanges ?? []);
    const mergedSpans = mergeReadSpansLocal(prev?.readSpans ?? [], update.readSpans ?? []);
    pendingRef.current = {
      chapterIndex: update.chapterIndex,
      paraIndex: update.paraIndex,
      charOffset: update.charOffset,
      readRanges: mergedRanges,
      readSpans: mergedSpans,
      markRead: Boolean(prev?.markRead || update.markRead),
      forceRevision: update.forceRevision ?? prev?.forceRevision,
    };
    if (opts?.immediate) {
      void pump(Boolean(opts.keepalive));
    } else if (!inFlightRef.current) {
      void pump(Boolean(opts?.keepalive));
    }
  }, [pump]);

  const flush = useCallback((keepalive = false) => {
    if (pendingRef.current) {
      void pump(keepalive);
    }
  }, [pump]);

  const resolveConflictOverwrite = useCallback(() => {
    if (!conflict) return;
    const local = conflict.local;
    setConflict(null);
    enqueue({ ...local, forceRevision: conflict.latest?.revision ?? revisionRef.current }, { immediate: true });
  }, [conflict, enqueue]);

  const resolveConflictAcceptLatest = useCallback(() => {
    if (!conflict) return;
    const latest = conflict.latest;
    setConflict(null);
    pendingRef.current = null;
    if (latest) {
      revisionRef.current = latest.revision;
      onProgressUpdated(latest);
    }
    return latest;
  }, [conflict, onProgressUpdated]);

  return {
    syncRevision,
    enqueue,
    flush,
    conflict,
    resolveConflictOverwrite,
    resolveConflictAcceptLatest,
  };
}
