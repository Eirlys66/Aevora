import { codePointToUtf16Offset, utf16ToCodePointOffset } from "../../reading/anchors";

export interface MeasuredAnchor {
  paraIndex: number;
  charOffset: number;
  visibleEndParaIndex: number;
}

/**
 * Find the text node & UTF-16 offset corresponding to a paragraph-relative code-point offset.
 */
function findTextPoint(container: HTMLElement, targetCp: number): { node: Text; offset: number } | null {
  const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT);
  let remaining = Math.max(0, targetCp);
  let last: Text | null = null;
  let current = walker.nextNode();
  while (current) {
    const txt = current as Text;
    // Skip partner marker text pills inside the paragraph
    const parentEl = txt.parentElement;
    if (parentEl && parentEl.closest(".rr-partner-marker")) {
      current = walker.nextNode();
      continue;
    }
    const content = txt.textContent ?? "";
    const lenCp = utf16ToCodePointOffset(content, content.length);
    if (remaining <= lenCp) {
      return { node: txt, offset: codePointToUtf16Offset(content, remaining) };
    }
    remaining -= lenCp;
    last = txt;
    current = walker.nextNode();
  }
  if (last) return { node: last, offset: (last.textContent ?? "").length };
  return null;
}

/**
 * Measure the exact canonical (paraIndex, charOffset) right at the top reading line of scrollEl,
 * plus the last paragraph currently visible inside the viewport.
 */
export function measureVisibleAnchor(scrollEl: HTMLElement): MeasuredAnchor | null {
  const paras = Array.from(scrollEl.querySelectorAll<HTMLElement>("[data-para-index]"));
  if (paras.length === 0) return null;

  const box = scrollEl.getBoundingClientRect();
  const topLine = box.top + 18;
  const bottomLine = box.bottom - 18;

  let topPara: HTMLElement = paras[0];
  let visibleEndPara = Number(paras[0].dataset.paraIndex);

  for (const el of paras) {
    const r = el.getBoundingClientRect();
    if (r.bottom >= topLine) {
      topPara = el;
      break;
    }
  }
  for (const el of paras) {
    const r = el.getBoundingClientRect();
    if (r.top <= bottomLine && r.bottom >= topLine) {
      const idx = Number(el.dataset.paraIndex);
      if (idx > visibleEndPara) visibleEndPara = idx;
    }
  }

  const paraIndex = Number(topPara.dataset.paraIndex);
  const sliceStart = Number(topPara.dataset.sliceStartCp ?? "0");
  const sliceText = topPara.dataset.sliceText ?? topPara.dataset.rawText ?? topPara.textContent ?? "";
  const totalCp = utf16ToCodePointOffset(sliceText, sliceText.length);
  const rect = topPara.getBoundingClientRect();

  // Paragraph starts below or right at the top reading line -> offset 0
  if (rect.top >= topLine - 6 || totalCp === 0) {
    return { paraIndex, charOffset: sliceStart, visibleEndParaIndex: Math.max(paraIndex, visibleEndPara) };
  }

  // Binary search the first character whose vertical position crosses topLine
  let lo = 0;
  let hi = totalCp;
  while (lo < hi) {
    const mid = Math.floor((lo + hi) / 2);
    const pt = findTextPoint(topPara, mid);
    if (!pt) break;
    const range = document.createRange();
    try {
      range.setStart(pt.node, pt.offset);
      const endOff = Math.min((pt.node.textContent ?? "").length, pt.offset + 1);
      range.setEnd(pt.node, endOff);
      const cr = range.getBoundingClientRect();
      if (cr.bottom >= topLine) {
        hi = mid;
      } else {
        lo = mid + 1;
      }
    } catch {
      break;
    }
  }

  return {
    paraIndex,
    charOffset: sliceStart + lo,
    visibleEndParaIndex: Math.max(paraIndex, visibleEndPara),
  };
}

/**
 * Scroll scrollEl so the exact canonical (paraIndex, charOffset) sits comfortably near the top reading line.
 */
export function restoreExactAnchor(scrollEl: HTMLElement, paraIndex: number, charOffset: number): boolean {
  const candidates = Array.from(scrollEl.querySelectorAll<HTMLElement>(`[data-para-index="${paraIndex}"]`));
  if (candidates.length === 0) return false;

  let targetEl = candidates[0];
  for (const el of candidates) {
    const s = Number(el.dataset.sliceStartCp ?? "0");
    const txt = el.dataset.sliceText ?? el.dataset.rawText ?? "";
    const e = s + utf16ToCodePointOffset(txt, txt.length);
    if (charOffset >= s && charOffset <= e) {
      targetEl = el;
      break;
    }
  }

  const sliceStart = Number(targetEl.dataset.sliceStartCp ?? "0");
  const localCp = Math.max(0, charOffset - sliceStart);
  const box = scrollEl.getBoundingClientRect();

  if (localCp > 0) {
    const pt = findTextPoint(targetEl, localCp);
    if (pt) {
      const range = document.createRange();
      try {
        range.setStart(pt.node, pt.offset);
        range.setEnd(pt.node, Math.min((pt.node.textContent ?? "").length, pt.offset + 1));
        const cr = range.getBoundingClientRect();
        if (cr.height > 0 || cr.top !== 0) {
          scrollEl.scrollTop += cr.top - box.top - 16;
          return true;
        }
      } catch {
        /* fallback to element top */
      }
    }
  }
  const elRect = targetEl.getBoundingClientRect();
  scrollEl.scrollTop += elRect.top - box.top - 16;
  return true;
}

/** Compute canonical code-point offset inside a full or sliced paragraph element. */
export function getCodePointOffsetWithinPara(paraEl: HTMLElement, targetNode: Node, targetOffset: number): number {
  const sliceStart = Number(paraEl.dataset.sliceStartCp ?? "0");
  const sliceText = paraEl.dataset.sliceText ?? paraEl.dataset.rawText ?? paraEl.textContent ?? "";
  const range = document.createRange();
  range.selectNodeContents(paraEl);
  try {
    range.setEnd(targetNode, targetOffset);
  } catch {
    return sliceStart;
  }
  // Subtract partner-marker pill text length if present
  const marker = paraEl.querySelector(".rr-partner-marker");
  let rawPrefixLen = range.toString().length;
  if (marker && range.intersectsNode(marker)) {
    const markerLen = (marker.textContent ?? "").length;
    rawPrefixLen = Math.max(0, rawPrefixLen - markerLen);
  }
  const clamped = Math.min(rawPrefixLen, sliceText.length);
  return sliceStart + utf16ToCodePointOffset(sliceText, clamped);
}
