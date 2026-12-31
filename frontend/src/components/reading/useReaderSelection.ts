import { useCallback, useEffect, useRef, useState, type RefObject } from "react";
import { newIdempotencyKey } from "../../api/client";
import {
  createReadingHighlight,
  type ReadingColorKey,
  type ReadingHighlightStyle,
  type ReadingParagraph,
} from "../../api/reading";
import { errorMessage } from "../../format";
import {
  buildSaveFeedbackMessage,
  loadLastPenStyle,
  saveLastPenStyle,
} from "./readerSelectionHelpers";
import { useSaveFeedbackToast } from "./useSaveFeedbackToast";
import { useSelectionCapture, type CapturedRange, type PendingRangeStart } from "./useSelectionCapture";

export type SelectionDraft = CapturedRange;

export function useReaderSelection({
  spaceId,
  chapterIndex,
  pageIndex,
  canCrossPage,
  defaultSelColor,
  paragraphs,
  paragraphsRef,
  scrollRef,
  onTurnPage,
  onRememberColor,
  onHighlightsChanged,
  onError,
}: {
  spaceId: string;
  chapterIndex: number;
  pageIndex: number;
  canCrossPage: boolean;
  defaultSelColor: ReadingColorKey;
  paragraphs: ReadingParagraph[];
  paragraphsRef: RefObject<ReadingParagraph[]>;
  scrollRef: RefObject<HTMLDivElement>;
  onTurnPage: (delta: number) => void;
  onRememberColor?: (color: ReadingColorKey) => void;
  onHighlightsChanged: () => Promise<void>;
  onError: (msg: string | null) => void;
}) {
  const [selection, setSelection] = useState<SelectionDraft | null>(null);
  const [pendingRangeStart, setPendingRangeStart] = useState<PendingRangeStart | null>(null);
  const [selStyle, setSelStyle] = useState<ReadingHighlightStyle>(() => loadLastPenStyle());
  const [selColor, setSelColor] = useState<ReadingColorKey>(defaultSelColor);
  const [selVisibility, setSelVisibility] = useState<"private" | "space">("space");
  const [selExcerpt, setSelExcerpt] = useState(false);
  const [noteExpanded, setNoteExpanded] = useState(false);
  const [selNote, setSelNote] = useState("");
  const [savingSel, setSavingSel] = useState(false);

  const { saveFeedback, undoing, showToast, dismissSaveFeedback, undoLastHighlight } =
    useSaveFeedbackToast({ onHighlightsChanged, onError });

  const pendingStartRef = useRef<PendingRangeStart | null>(pendingRangeStart);
  pendingStartRef.current = pendingRangeStart;
  const selectionRef = useRef<SelectionDraft | null>(selection);
  selectionRef.current = selection;
  const savingSelRef = useRef(false);
  const pendingSubmitRef = useRef<{ signature: string; key: string } | null>(null);
  const prevChapterRef = useRef(`${spaceId}:${chapterIndex}`);
  const prevPageRef = useRef(pageIndex);

  useEffect(() => {
    setSelColor(defaultSelColor);
  }, [defaultSelColor]);

  const resetDraft = useCallback(() => {
    pendingSubmitRef.current = null;
    setSelection(null);
    setSelNote("");
    setSelExcerpt(false);
    setNoteExpanded(false);
  }, []);

  useEffect(() => {
    const key = `${spaceId}:${chapterIndex}`;
    if (prevChapterRef.current !== key) {
      prevChapterRef.current = key;
      resetDraft();
      setPendingRangeStart(null);
    }
  }, [spaceId, chapterIndex, resetDraft]);

  useEffect(() => {
    if (prevPageRef.current !== pageIndex) {
      prevPageRef.current = pageIndex;
      if (selectionRef.current !== null && !savingSelRef.current) {
        resetDraft();
      }
    }
  }, [pageIndex, resetDraft]);

  const handleCaptured = useCallback((next: CapturedRange, consumedPending: boolean) => {
    if (selectionRef.current === null && !consumedPending) {
      pendingSubmitRef.current = null;
      setSelNote("");
      setSelExcerpt(false);
      setNoteExpanded(false);
    }
    setSelection(next);
  }, []);

  const handleConsumePending = useCallback(() => {
    setPendingRangeStart(null);
  }, []);

  const { captureSelection, finishPointerSelection } = useSelectionCapture({
    paragraphs,
    paragraphsRef,
    scrollRef,
    pendingStartRef,
    selectionRef,
    disabledRef: savingSelRef,
    onCaptured: handleCaptured,
    onConsumePending: handleConsumePending,
  });

  const cancelSelection = useCallback(() => {
    if (savingSelRef.current) return;
    resetDraft();
    window.getSelection()?.removeAllRanges();
  }, [resetDraft]);

  const cancelCrossPageSelection = useCallback(() => {
    if (savingSelRef.current) return;
    setPendingRangeStart(null);
    resetDraft();
    window.getSelection()?.removeAllRanges();
  }, [resetDraft]);

  async function saveSelectionHighlight() {
    if (!selection || savingSelRef.current) return;
    const payload = {
      style: selStyle,
      color_key: selColor,
      is_excerpt: selExcerpt,
      visibility: selVisibility,
      start_para_index: selection.startParaIndex,
      start_char_offset: selection.startCharOffset,
      end_para_index: selection.endParaIndex,
      end_char_offset: selection.endCharOffset,
      note_text: selNote.trim(),
    };
    const signature = JSON.stringify({ spaceId, ...payload });
    const idempotencyKey =
      pendingSubmitRef.current?.signature === signature
        ? pendingSubmitRef.current.key
        : newIdempotencyKey();
    pendingSubmitRef.current = { signature, key: idempotencyKey };

    savingSelRef.current = true;
    setSavingSel(true);
    const hasNote = Boolean(payload.note_text);
    const savedExcerpt = payload.is_excerpt;
    try {
      const res = await createReadingHighlight(spaceId, {
        ...payload,
        note_text: selNote,
        idempotency_key: idempotencyKey,
      });
      saveLastPenStyle(payload.style);
      if (onRememberColor && payload.color_key !== defaultSelColor) onRememberColor(payload.color_key);
      // Keep the editor visible while the refresh still blocks new selections.
      await onHighlightsChanged();
      resetDraft();
      window.getSelection()?.removeAllRanges();
      showToast({
        message: buildSaveFeedbackMessage(hasNote, savedExcerpt),
        undoHighlightId: res.highlight?.id || null,
      }, 6000);
    } catch (e) {
      onError(errorMessage(e));
    } finally {
      savingSelRef.current = false;
      setSavingSel(false);
    }
  }

  function startCrossPageSelection() {
    if (!selection || !canCrossPage || savingSelRef.current) return;
    setPendingRangeStart({
      paraIndex: selection.startParaIndex,
      charOffset: selection.startCharOffset,
      preview: selection.quoteText.slice(0, 28),
    });
    setSelection(null);
    window.getSelection()?.removeAllRanges();
    onTurnPage(1);
  }

  return {
    selection, setSelection, pendingRangeStart, setPendingRangeStart,
    selStyle, setSelStyle, selColor, setSelColor, selVisibility, setSelVisibility,
    selExcerpt, setSelExcerpt, noteExpanded, setNoteExpanded, selNote, setSelNote,
    savingSel, saveFeedback, dismissSaveFeedback,
    undoing, undoLastHighlight,
    captureSelection, finishPointerSelection, cancelSelection, cancelCrossPageSelection,
    saveSelectionHighlight, startCrossPageSelection,
  };
}
