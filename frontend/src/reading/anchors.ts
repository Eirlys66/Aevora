/**
 * Train Reading Room pure anchor, Unicode code-point, long-paragraph slicing and pagination helpers.
 */

export interface CanonicalParagraph {
  para_index: number;
  chapter_index: number;
  text: string;
}

export interface HighlightSpanInput {
  id: string;
  author_kind: "user" | "persona";
  style: "highlight" | "underline" | "wavy";
  color_key: string;
  start_para_index: number;
  start_char_offset: number;
  end_para_index: number;
  end_char_offset: number;
}

export interface TextSegment {
  text: string;
  startCp: number;
  endCp: number;
  highlights: HighlightSpanInput[];
}

export interface PageBlock {
  paraIndex: number;
  chapterIndex: number;
  text: string;
  weight: number;
  startCp?: number;
  endCp?: number;
  isContinuation?: boolean;
}

export interface PageSlice {
  pageIndex: number;
  startParaIndex: number;
  startCharOffset: number;
  endParaIndex: number;
  endCharOffset: number;
  blocks: PageBlock[];
}

export function codePointLength(text: string): number {
  let count = 0;
  for (let i = 0; i < text.length; ) {
    const cp = text.codePointAt(i);
    if (cp === undefined) break;
    i += cp > 0xffff ? 2 : 1;
    count += 1;
  }
  return count;
}

export function utf16ToCodePointOffset(text: string, utf16Offset: number): number {
  const clamped = Math.max(0, Math.min(utf16Offset, text.length));
  let cpCount = 0;
  for (let i = 0; i < clamped; ) {
    const cp = text.codePointAt(i);
    if (cp === undefined) break;
    const step = cp > 0xffff ? 2 : 1;
    if (i + step > clamped) break;
    i += step;
    cpCount += 1;
  }
  return cpCount;
}

export function codePointToUtf16Offset(text: string, cpOffset: number): number {
  if (cpOffset <= 0) return 0;
  let i = 0;
  let count = 0;
  while (i < text.length && count < cpOffset) {
    const cp = text.codePointAt(i);
    if (cp === undefined) break;
    i += cp > 0xffff ? 2 : 1;
    count += 1;
  }
  return i;
}

export function sliceByCodePoints(text: string, startCp: number, endCp: number): string {
  const s = codePointToUtf16Offset(text, startCp);
  const e = codePointToUtf16Offset(text, endCp);
  return text.slice(s, e);
}

export function extractCanonicalQuote(
  paragraphs: readonly CanonicalParagraph[],
  startPara: number,
  startCp: number,
  endPara: number,
  endCp: number,
): string {
  const byIdx = new Map(paragraphs.map((p) => [p.para_index, p.text]));
  const first = byIdx.get(startPara) ?? "";
  if (startPara === endPara) {
    return sliceByCodePoints(first, startCp, endCp);
  }
  const parts: string[] = [first.slice(codePointToUtf16Offset(first, startCp))];
  for (let idx = startPara + 1; idx < endPara; idx += 1) {
    parts.push(byIdx.get(idx) ?? "");
  }
  const last = byIdx.get(endPara) ?? "";
  parts.push(last.slice(0, codePointToUtf16Offset(last, endCp)));
  return parts.join("\n");
}

/** Split one full paragraph or a sliced fragment into styled segments covering overlapping/cross-page highlights. */
export function segmentParagraphSliceWithHighlights(
  paraIndex: number,
  sliceText: string,
  sliceStartCp: number,
  highlights: readonly HighlightSpanInput[],
): TextSegment[] {
  const sliceLenCp = codePointLength(sliceText);
  if (sliceLenCp === 0) return [];
  const sliceEndCp = sliceStartCp + sliceLenCp;

  const relevant: Array<{ h: HighlightSpanInput; s: number; e: number }> = [];
  for (const h of highlights) {
    if (paraIndex < h.start_para_index || paraIndex > h.end_para_index) continue;
    const rawS = paraIndex === h.start_para_index ? h.start_char_offset : 0;
    const rawE = paraIndex === h.end_para_index ? h.end_char_offset : Number.MAX_SAFE_INTEGER;
    const s = Math.max(sliceStartCp, rawS);
    const e = Math.min(sliceEndCp, rawE);
    if (e > s) relevant.push({ h, s: s - sliceStartCp, e: e - sliceStartCp });
  }
  if (relevant.length === 0) {
    return [{ text: sliceText, startCp: sliceStartCp, endCp: sliceEndCp, highlights: [] }];
  }

  const cutSet = new Set<number>([0, sliceLenCp]);
  for (const item of relevant) {
    cutSet.add(item.s);
    cutSet.add(item.e);
  }
  const cuts = Array.from(cutSet).sort((a, b) => a - b);

  const segments: TextSegment[] = [];
  for (let i = 0; i < cuts.length - 1; i += 1) {
    const ls = cuts[i];
    const le = cuts[i + 1];
    if (le <= ls) continue;
    const matched = relevant.filter((item) => item.s <= ls && item.e >= le).map((item) => item.h);
    segments.push({
      text: sliceByCodePoints(sliceText, ls, le),
      startCp: sliceStartCp + ls,
      endCp: sliceStartCp + le,
      highlights: matched,
    });
  }
  return segments;
}

export function segmentParagraphWithHighlights(
  paraIndex: number,
  text: string,
  highlights: readonly HighlightSpanInput[],
): TextSegment[] {
  return segmentParagraphSliceWithHighlights(paraIndex, text, 0, highlights);
}

const SOFT_BREAK_CHARS = new Set(["。", "！", "？", "；", "，", "、", ".", "!", "?", ";", ",", " ", "\t"]);

function splitLongBlock(block: PageBlock, maxChunkCp: number): PageBlock[] {
  const totalCp = codePointLength(block.text);
  if (totalCp <= maxChunkCp || block.weight <= maxChunkCp) {
    return [{ ...block, startCp: block.startCp ?? 0, endCp: block.endCp ?? totalCp, isContinuation: false }];
  }
  const parts: PageBlock[] = [];
  const baseStart = block.startCp ?? 0;
  let pos = 0;
  while (pos < totalCp) {
    const remaining = totalCp - pos;
    if (remaining <= maxChunkCp) {
      const piece = sliceByCodePoints(block.text, pos, totalCp);
      parts.push({
        paraIndex: block.paraIndex,
        chapterIndex: block.chapterIndex,
        text: piece,
        weight: Math.max(12, codePointLength(piece) + 8),
        startCp: baseStart + pos,
        endCp: baseStart + totalCp,
        isContinuation: pos > 0,
      });
      break;
    }
    let cut = pos + maxChunkCp;
    const minSearch = pos + Math.max(20, Math.floor(maxChunkCp * 0.65));
    for (let i = cut; i >= minSearch; i -= 1) {
      const ch = sliceByCodePoints(block.text, i - 1, i);
      if (SOFT_BREAK_CHARS.has(ch)) {
        cut = i;
        break;
      }
    }
    const piece = sliceByCodePoints(block.text, pos, cut);
    parts.push({
      paraIndex: block.paraIndex,
      chapterIndex: block.chapterIndex,
      text: piece,
      weight: Math.max(12, codePointLength(piece) + 8),
      startCp: baseStart + pos,
      endCp: baseStart + cut,
      isContinuation: pos > 0,
    });
    pos = cut;
  }
  return parts;
}

/** Deterministic block-based pagination that safely splits oversized paragraphs across pages. */
export function computePageBreaks(
  blocks: readonly PageBlock[],
  pageCapacity: number,
): PageSlice[] {
  const capacity = Math.max(120, Math.floor(pageCapacity));
  if (blocks.length === 0) return [];
  const maxChunkCp = Math.max(80, Math.floor(capacity * 0.9));
  const normalized: PageBlock[] = [];
  for (const b of blocks) {
    normalized.push(...splitLongBlock(b, maxChunkCp));
  }

  const pages: PageSlice[] = [];
  let current: PageBlock[] = [];
  let used = 0;

  const flush = () => {
    if (current.length === 0) return;
    const first = current[0];
    const last = current[current.length - 1];
    pages.push({
      pageIndex: pages.length,
      startParaIndex: first.paraIndex,
      startCharOffset: first.startCp ?? 0,
      endParaIndex: last.paraIndex,
      endCharOffset: last.endCp ?? codePointLength(last.text),
      blocks: current,
    });
    current = [];
    used = 0;
  };

  for (const block of normalized) {
    const w = Math.max(1, block.weight);
    if (current.length > 0 && used + w > capacity) {
      flush();
    }
    current.push(block);
    used += w;
  }
  flush();
  return pages;
}

/** Map a canonical (paraIndex, charOffset) anchor to its exact slice page after reflow/font resize. */
export function anchorToPageIndex(pages: readonly PageSlice[], paraIndex: number, charOffset = 0): number {
  if (pages.length === 0) return 0;
  for (const page of pages) {
    const inParaSpan = paraIndex >= page.startParaIndex && paraIndex <= page.endParaIndex;
    if (!inParaSpan) continue;
    const afterStart = paraIndex > page.startParaIndex || charOffset >= page.startCharOffset;
    const beforeEnd = paraIndex < page.endParaIndex || charOffset <= page.endCharOffset;
    if (afterStart && beforeEnd) return page.pageIndex;
  }
  for (const page of pages) {
    if (paraIndex >= page.startParaIndex && paraIndex <= page.endParaIndex) return page.pageIndex;
  }
  if (paraIndex < pages[0].startParaIndex) return 0;
  return pages[pages.length - 1].pageIndex;
}

export function pageIndexToAnchor(
  pages: readonly PageSlice[],
  pageIndex: number,
): { paraIndex: number; charOffset: number } | null {
  if (pages.length === 0) return null;
  const clamped = Math.max(0, Math.min(pageIndex, pages.length - 1));
  const p = pages[clamped];
  return { paraIndex: p.startParaIndex, charOffset: p.startCharOffset };
}

/** Merge discrete closed [startPara, endPara] read intervals without filling unread gaps. */
export function mergeReadRangesLocal(existing: readonly number[][], extra: readonly number[][]): number[][] {
  const cleaned: number[][] = [];
  for (const pair of [...existing, ...extra]) {
    if (Array.isArray(pair) && pair.length === 2) {
      const s = Math.floor(pair[0]);
      const e = Math.floor(pair[1]);
      if (s >= 0 && e >= s) cleaned.push([s, e]);
    }
  }
  if (cleaned.length === 0) return [];
  cleaned.sort((a, b) => (a[0] - b[0]) || (a[1] - b[1]));
  const out: number[][] = [[cleaned[0][0], cleaned[0][1]]];
  for (let i = 1; i < cleaned.length; i += 1) {
    const last = out[out.length - 1];
    const [s, e] = cleaned[i];
    if (s <= last[1] + 1) {
      if (e > last[1]) last[1] = e;
    } else {
      out.push([s, e]);
    }
  }
  return out;
}


/** Merge discrete char-level read spans [startPara, startCp, endPara, endCp] without filling unread gaps. */
export function mergeReadSpansLocal(existing: readonly number[][], extra: readonly number[][]): number[][] {
  const cleaned: number[][] = [];
  for (const s of [...existing, ...extra]) {
    if (Array.isArray(s) && s.length === 4) {
      const [sp, so, ep, eo] = s.map((v) => Math.floor(v));
      if (sp >= 0 && so >= 0 && ep >= 0 && eo >= 0 && (ep > sp || (ep === sp && eo > so))) {
        cleaned.push([sp, so, ep, eo]);
      }
    }
  }
  if (cleaned.length === 0) return [];
  cleaned.sort((a, b) => (a[0] - b[0]) || (a[1] - b[1]) || (a[2] - b[2]) || (a[3] - b[3]));
  const out: number[][] = [[...cleaned[0]]];
  for (let i = 1; i < cleaned.length; i += 1) {
    const last = out[out.length - 1];
    const [sp, so, ep, eo] = cleaned[i];
    const touches = sp < last[2] || (sp === last[2] && so <= last[3]);
    if (touches) {
      if (ep > last[2] || (ep === last[2] && eo > last[3])) {
        last[2] = ep;
        last[3] = eo;
      }
    } else {
      out.push([sp, so, ep, eo]);
    }
  }
  return out;
}

export interface ScrollAnchorPoint {
  chapterIndex: number;
  paraIndex: number;
  charOffset: number;
}

export interface ScrollTrackState {
  anchor: ScrollAnchorPoint;
  scrollTop: number;
  lastEventScrollTop: number;
  gestureOrigin: ScrollAnchorPoint | null;
  sawJump: boolean;
}

export function createScrollTrack(anchor: ScrollAnchorPoint, scrollTop: number): ScrollTrackState {
  const safeTop = Math.max(0, Number.isFinite(scrollTop) ? scrollTop : 0);
  const point: ScrollAnchorPoint = {
    chapterIndex: Math.max(0, Math.floor(anchor.chapterIndex)),
    paraIndex: Math.max(0, Math.floor(anchor.paraIndex)),
    charOffset: Math.max(0, Math.floor(anchor.charOffset)),
  };
  return {
    anchor: point,
    scrollTop: safeTop,
    lastEventScrollTop: safeTop,
    gestureOrigin: null,
    sawJump: false,
  };
}

export function stepScrollTrack(
  prev: ScrollTrackState,
  nextScrollTop: number,
  viewportHeight: number,
): ScrollTrackState {
  const safeTop = Math.max(0, Number.isFinite(nextScrollTop) ? nextScrollTop : 0);
  const vh = Math.max(240, Number.isFinite(viewportHeight) ? viewportHeight : 768);
  const stepDelta = safeTop - prev.lastEventScrollTop;
  const maxStepPx = Math.max(Math.round(vh * 1.25), 480);
  if (stepDelta < -2 || stepDelta > maxStepPx) {
    return {
      ...prev,
      lastEventScrollTop: safeTop,
      gestureOrigin: null,
      sawJump: true,
    };
  }
  if (stepDelta > 0 && !prev.sawJump) {
    return {
      ...prev,
      lastEventScrollTop: safeTop,
      gestureOrigin: prev.gestureOrigin ?? prev.anchor,
    };
  }
  return {
    ...prev,
    lastEventScrollTop: safeTop,
  };
}

export function finalizeScrollTrack(
  track: ScrollTrackState,
  settledAnchor: ScrollAnchorPoint,
  settledScrollTop: number,
  viewportHeight: number,
): { nextTrack: ScrollTrackState; readSpans: number[][] } {
  const safeTop = Math.max(0, Number.isFinite(settledScrollTop) ? settledScrollTop : 0);
  const vh = Math.max(240, Number.isFinite(viewportHeight) ? viewportHeight : 768);
  const totalDelta = safeTop - track.scrollTop;
  const maxGesturePx = Math.max(Math.round(vh * 3.0), 2400);
  const origin = track.gestureOrigin;
  const forward =
    origin !== null &&
    origin.chapterIndex === settledAnchor.chapterIndex &&
    (settledAnchor.paraIndex > origin.paraIndex ||
      (settledAnchor.paraIndex === origin.paraIndex && settledAnchor.charOffset > origin.charOffset));

  const readSpans =
    !track.sawJump && origin !== null && forward && totalDelta > 0 && totalDelta <= maxGesturePx
      ? [[origin.paraIndex, origin.charOffset, settledAnchor.paraIndex, settledAnchor.charOffset]]
      : [];

  return {
    nextTrack: createScrollTrack(settledAnchor, safeTop),
    readSpans,
  };
}
