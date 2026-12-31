import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError } from "../../api/client";
import { deleteReadingHighlight } from "../../api/reading";
import { errorMessage } from "../../format";
import type { SaveFeedbackState } from "./readerSelectionHelpers";

export function useSaveFeedbackToast({
  onHighlightsChanged,
  onError,
}: {
  onHighlightsChanged: () => Promise<void>;
  onError: (msg: string | null) => void;
}) {
  const [saveFeedback, setSaveFeedback] = useState<SaveFeedbackState | null>(null);
  const [undoing, setUndoing] = useState(false);
  const toastTimerRef = useRef<number | null>(null);

  const showToast = useCallback((next: SaveFeedbackState | null, ttlMs = 6000) => {
    if (toastTimerRef.current !== null) {
      window.clearTimeout(toastTimerRef.current);
      toastTimerRef.current = null;
    }
    setSaveFeedback(next);
    if (next && ttlMs > 0) {
      toastTimerRef.current = window.setTimeout(() => {
        toastTimerRef.current = null;
        setSaveFeedback(null);
      }, ttlMs);
    }
  }, []);

  useEffect(() => () => {
    if (toastTimerRef.current !== null) window.clearTimeout(toastTimerRef.current);
  }, []);

  const dismissSaveFeedback = useCallback(() => {
    showToast(null, 0);
  }, [showToast]);

  const undoLastHighlight = useCallback(async () => {
    const id = saveFeedback?.undoHighlightId;
    if (!id) return;
    setUndoing(true);
    try {
      await deleteReadingHighlight(id, { ifNoReplies: true });
      await onHighlightsChanged();
      showToast({ message: "已撤销刚才的划线", undoHighlightId: null }, 2500);
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        showToast({ message: e.message || "该划线已有讨论，未执行撤销", undoHighlightId: null }, 3500);
        return;
      }
      onError(errorMessage(e));
    } finally {
      setUndoing(false);
    }
  }, [saveFeedback, onHighlightsChanged, onError, showToast]);

  return { saveFeedback, undoing, showToast, dismissSaveFeedback, undoLastHighlight };
}
