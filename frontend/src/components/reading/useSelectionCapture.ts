import { useCallback, useEffect, useRef, type RefObject } from "react";
import type { ReadingParagraph } from "../../api/reading";
import { extractCanonicalQuote } from "../../reading/anchors";
import { getCodePointOffsetWithinPara } from "./readerDom";
import { findParaElement } from "./readerSelectionHelpers";

export interface CapturedRange {
  startParaIndex: number;
  startCharOffset: number;
  endParaIndex: number;
  endCharOffset: number;
  quoteText: string;
}

export interface PendingRangeStart {
  paraIndex: number;
  charOffset: number;
  preview: string;
}

export function useSelectionCapture({
  paragraphs,
  paragraphsRef,
  scrollRef,
  pendingStartRef,
  selectionRef,
  disabledRef,
  onCaptured,
  onConsumePending,
}: {
  paragraphs: ReadingParagraph[];
  paragraphsRef: RefObject<ReadingParagraph[]>;
  scrollRef: RefObject<HTMLDivElement>;
  pendingStartRef: RefObject<PendingRangeStart | null>;
  selectionRef: RefObject<CapturedRange | null>;
  disabledRef: RefObject<boolean>;
  onCaptured: (next: CapturedRange, consumedPending: boolean) => void;
  onConsumePending: () => void;
}) {
  const isPointerDownRef = useRef(false);

  const captureSelection = useCallback((consumePending = false) => {
    if (disabledRef.current) return;
    const sel = window.getSelection();
    if (!sel || sel.isCollapsed || sel.rangeCount === 0) return;
    const range = sel.getRangeAt(0);
    const container = scrollRef.current;
    if (container && (!container.contains(range.startContainer) || !container.contains(range.endContainer))) return;
    const startEl = findParaElement(range.startContainer);
    const endEl = findParaElement(range.endContainer);
    if (!startEl || !endEl) return;

    const pending = pendingStartRef.current;
    if (pending && !consumePending) return;
    const consumedPending = Boolean(pending && consumePending);
    let sp = Number(startEl.dataset.paraIndex);
    let ep = Number(endEl.dataset.paraIndex);
    let so = getCodePointOffsetWithinPara(startEl, range.startContainer, range.startOffset);
    let eo = getCodePointOffsetWithinPara(endEl, range.endContainer, range.endOffset);
    if (consumedPending && pending) {
      sp = pending.paraIndex;
      so = pending.charOffset;
      onConsumePending();
    }
    if (sp > ep || (sp === ep && so > eo)) {
      [sp, ep] = [ep, sp];
      [so, eo] = [eo, so];
    }
    if (sp === ep && so === eo) return;
    const quote = extractCanonicalQuote(paragraphsRef.current ?? paragraphs, sp, so, ep, eo);
    if (!quote.trim()) return;

    const prev = selectionRef.current;
    if (
      prev
      && prev.startParaIndex === sp
      && prev.startCharOffset === so
      && prev.endParaIndex === ep
      && prev.endCharOffset === eo
    ) {
      return;
    }
    onCaptured(
      { startParaIndex: sp, startCharOffset: so, endParaIndex: ep, endCharOffset: eo, quoteText: quote },
      consumedPending,
    );
  }, [disabledRef, onCaptured, onConsumePending, paragraphs, paragraphsRef, pendingStartRef, scrollRef, selectionRef]);

  const finishPointerSelection = useCallback(() => {
    isPointerDownRef.current = false;
    captureSelection(true);
  }, [captureSelection]);

  useEffect(() => {
    let selTimer: number | null = null;
    let touchTimer: number | null = null;
    const onPressStart = () => {
      isPointerDownRef.current = true;
      if (selTimer !== null) { window.clearTimeout(selTimer); selTimer = null; }
      if (touchTimer !== null) { window.clearTimeout(touchTimer); touchTimer = null; }
    };
    const onMouseUpWindow = () => {
      if (!isPointerDownRef.current) return;
      isPointerDownRef.current = false;
      captureSelection(true);
    };
    const onTouchEndWindow = () => {
      if (!isPointerDownRef.current) return;
      isPointerDownRef.current = false;
      if (touchTimer !== null) window.clearTimeout(touchTimer);
      touchTimer = window.setTimeout(() => {
        touchTimer = null;
        if (!isPointerDownRef.current) captureSelection(true);
      }, 80);
    };
    const onBlur = () => { isPointerDownRef.current = false; };
    const onSelectionChange = () => {
      if (isPointerDownRef.current) return;
      if (selTimer !== null) window.clearTimeout(selTimer);
      selTimer = window.setTimeout(() => {
        selTimer = null;
        if (!isPointerDownRef.current) captureSelection(false);
      }, 180);
    };
    document.addEventListener("mousedown", onPressStart);
    document.addEventListener("touchstart", onPressStart, { passive: true });
    window.addEventListener("mouseup", onMouseUpWindow);
    window.addEventListener("touchend", onTouchEndWindow, { passive: true });
    window.addEventListener("touchcancel", onBlur);
    window.addEventListener("blur", onBlur);
    document.addEventListener("selectionchange", onSelectionChange);
    return () => {
      if (selTimer !== null) window.clearTimeout(selTimer);
      if (touchTimer !== null) window.clearTimeout(touchTimer);
      document.removeEventListener("mousedown", onPressStart);
      document.removeEventListener("touchstart", onPressStart);
      window.removeEventListener("mouseup", onMouseUpWindow);
      window.removeEventListener("touchend", onTouchEndWindow);
      window.removeEventListener("touchcancel", onBlur);
      window.removeEventListener("blur", onBlur);
      document.removeEventListener("selectionchange", onSelectionChange);
    };
  }, [captureSelection]);

  return { captureSelection, finishPointerSelection };
}
