import { useCallback, useEffect, useState, type RefObject } from "react";
import {
  createReadingHighlight,
  type ReadingColorKey,
  type ReadingHighlightStyle,
  type ReadingParagraph,
} from "../../api/reading";
import { errorMessage } from "../../format";
import { extractCanonicalQuote } from "../../reading/anchors";
import { getCodePointOffsetWithinPara } from "./readerDom";

export interface SelectionDraft {
  startParaIndex: number;
  startCharOffset: number;
  endParaIndex: number;
  endCharOffset: number;
  quoteText: string;
}

function findParaElement(node: Node | null): HTMLElement | null {
  let cur: Node | null = node;
  while (cur) {
    if (cur instanceof HTMLElement && cur.dataset.paraIndex !== undefined) return cur;
    cur = cur.parentNode;
  }
  return null;
}

export function useReaderSelection({
  spaceId,
  defaultSelColor,
  paragraphs,
  paragraphsRef,
  onTurnPage,
  onHighlightsChanged,
  onError,
}: {
  spaceId: string;
  defaultSelColor: ReadingColorKey;
  paragraphs: ReadingParagraph[];
  paragraphsRef: RefObject<ReadingParagraph[]>;
  onTurnPage: (delta: number) => void;
  onHighlightsChanged: () => Promise<void>;
  onError: (msg: string | null) => void;
}) {
  const [selection, setSelection] = useState<SelectionDraft | null>(null);
  const [pendingRangeStart, setPendingRangeStart] = useState<{ paraIndex: number; charOffset: number; preview: string } | null>(null);
  const [selStyle, setSelStyle] = useState<ReadingHighlightStyle>("highlight");
  const [selColor, setSelColor] = useState<ReadingColorKey>(defaultSelColor);
  const [selVisibility, setSelVisibility] = useState<"private" | "space">("space");
  const [selExcerpt, setSelExcerpt] = useState(true);
  const [selNote, setSelNote] = useState("");
  const [savingSel, setSavingSel] = useState(false);

  useEffect(() => { setSelColor(defaultSelColor); }, [defaultSelColor]);

  const captureSelection = useCallback(() => {
    const sel = window.getSelection();
    if (!sel || sel.isCollapsed || sel.rangeCount === 0) return;
    const range = sel.getRangeAt(0);
    const startEl = findParaElement(range.startContainer);
    const endEl = findParaElement(range.endContainer);
    if (!startEl || !endEl) return;
    let sp = Number(startEl.dataset.paraIndex);
    let ep = Number(endEl.dataset.paraIndex);
    let so = getCodePointOffsetWithinPara(startEl, range.startContainer, range.startOffset);
    let eo = getCodePointOffsetWithinPara(endEl, range.endContainer, range.endOffset);
    if (pendingRangeStart) {
      sp = pendingRangeStart.paraIndex;
      so = pendingRangeStart.charOffset;
      setPendingRangeStart(null);
    }
    if (sp > ep || (sp === ep && so > eo)) {
      [sp, ep] = [ep, sp];
      [so, eo] = [eo, so];
    }
    if (sp === ep && so === eo) return;
    const quote = extractCanonicalQuote(paragraphsRef.current ?? paragraphs, sp, so, ep, eo);
    if (!quote.trim()) return;
    setSelection({ startParaIndex: sp, startCharOffset: so, endParaIndex: ep, endCharOffset: eo, quoteText: quote });
    setSelNote("");
  }, [pendingRangeStart, paragraphsRef, paragraphs]);

  async function saveSelectionHighlight() {
    if (!selection) return;
    setSavingSel(true);
    try {
      await createReadingHighlight(spaceId, {
        style: selStyle,
        color_key: selColor,
        is_excerpt: selExcerpt,
        visibility: selVisibility,
        start_para_index: selection.startParaIndex,
        start_char_offset: selection.startCharOffset,
        end_para_index: selection.endParaIndex,
        end_char_offset: selection.endCharOffset,
        note_text: selNote,
      });
      setSelection(null);
      window.getSelection()?.removeAllRanges();
      await onHighlightsChanged();
    } catch (e) {
      onError(errorMessage(e));
    } finally {
      setSavingSel(false);
    }
  }

  function startCrossPageSelection() {
    if (!selection) return;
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
    selExcerpt, setSelExcerpt, selNote, setSelNote, savingSel,
    captureSelection, saveSelectionHighlight, startCrossPageSelection,
  };
}
