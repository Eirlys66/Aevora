import assert from 'node:assert/strict';
import { test } from 'node:test';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { build } from 'esbuild';

const entry = fileURLToPath(new URL('../src/reading/anchors.ts', import.meta.url));
const temporary = mkdtempSync(join(tmpdir(), 'aevora-reading-anchors-'));
let anchors;
try {
  const outfile = join(temporary, 'anchors.mjs');
  await build({ entryPoints: [entry], outfile, bundle: true, platform: 'node', format: 'esm', logLevel: 'silent' });
  anchors = await import(pathToFileURL(outfile).href);
} finally {
  rmSync(temporary, { recursive: true, force: true });
}

test('code-point conversion matches Python len() for Chinese, emoji and combining marks', () => {
  const text = '列车🚂e\u0301停靠在暮色里';
  assert.equal(anchors.codePointLength(text), 11);
  assert.equal(anchors.utf16ToCodePointOffset(text, text.indexOf('e')), 3);
  assert.equal(anchors.codePointToUtf16Offset(text, 3), text.indexOf('e'));
  assert.equal(anchors.sliceByCodePoints(text, 2, 5), '🚂e\u0301');
});

test('cross-paragraph quote extraction and overlapping highlights segmentation', () => {
  const paras = [
    { para_index: 0, chapter_index: 0, text: '窗外🚂灯光流动。' },
    { para_index: 1, chapter_index: 0, text: '他是不是还在等她？' },
  ];
  const quote = anchors.extractCanonicalQuote(paras, 0, 2, 1, 5);
  assert.equal(quote, '🚂灯光流动。\n他是不是还');

  const segs = anchors.segmentParagraphWithHighlights(1, paras[1].text, [
    { id: 'h1', author_kind: 'user', style: 'highlight', color_key: 'brass', start_para_index: 1, start_char_offset: 0, end_para_index: 1, end_char_offset: 6 },
    { id: 'h2', author_kind: 'persona', style: 'wavy', color_key: 'sage', start_para_index: 1, start_char_offset: 3, end_para_index: 1, end_char_offset: 9 },
  ]);
  assert.equal(segs.length, 3);
  assert.deepEqual(segs[0].highlights.map((h) => h.id), ['h1']);
  assert.deepEqual(segs[1].highlights.map((h) => h.id), ['h1', 'h2']);
  assert.deepEqual(segs[2].highlights.map((h) => h.id), ['h2']);
  assert.equal(segs.map((s) => s.text).join(''), paras[1].text);
});

test('pagination reflow preserves canonical anchor across font resize and columns', () => {
  const blocks = Array.from({ length: 12 }, (_, i) => ({
    paraIndex: i,
    chapterIndex: Math.floor(i / 4),
    text: `第${i}段：夜色沿着车窗慢慢退去，灯火在纸面上落成细线。`,
    weight: 60,
  }));
  const smallPages = anchors.computePageBreaks(blocks, 240);
  const largeFontPages = anchors.computePageBreaks(blocks, 120);
  const targetPara = 7;
  const pSmall = anchors.anchorToPageIndex(smallPages, targetPara);
  const pLarge = anchors.anchorToPageIndex(largeFontPages, targetPara);
  assert.ok(smallPages[pSmall].startParaIndex <= targetPara && targetPara <= smallPages[pSmall].endParaIndex);
  assert.ok(largeFontPages[pLarge].startParaIndex <= targetPara && targetPara <= largeFontPages[pLarge].endParaIndex);
  assert.ok(pLarge > pSmall);
});


test('oversized paragraph splits across pages safely and preserves slice highlight & charOffset mapping', () => {
  const unit = '窗外的列车🚂缓缓驶过暮色，e\u0301 带着旧纸与松针的味道。';
  const longText = unit.repeat(18);
  const blocks = [{ paraIndex: 0, chapterIndex: 0, text: longText, weight: anchors.codePointLength(longText) + 12 }];
  const pages = anchors.computePageBreaks(blocks, 160);
  assert.ok(pages.length >= 3, `expected >= 3 pages, got ${pages.length}`);
  assert.equal(pages.flatMap((p) => p.blocks.map((b) => b.text)).join(''), longText);

  // Target offset deep in the middle lands on a later page, not page 0
  const midCp = Math.floor(anchors.codePointLength(longText) * 0.6);
  const midPageIdx = anchors.anchorToPageIndex(pages, 0, midCp);
  assert.ok(midPageIdx > 0, `expected midPageIdx > 0, got ${midPageIdx}`);

  // Highlight spanning from slice 0 into slice 1 renders on both slices
  const firstSliceEnd = pages[0].blocks[0].endCp;
  const hl = [{
    id: 'hl-cross',
    author_kind: 'user',
    style: 'wavy',
    color_key: 'brass',
    start_para_index: 0,
    start_char_offset: Math.max(0, firstSliceEnd - 6),
    end_para_index: 0,
    end_char_offset: firstSliceEnd + 8,
  }];
  const segsP0 = anchors.segmentParagraphSliceWithHighlights(0, pages[0].blocks[0].text, 0, hl);
  const segsP1 = anchors.segmentParagraphSliceWithHighlights(0, pages[1].blocks[0].text, pages[1].blocks[0].startCp, hl);
  assert.ok(segsP0.some((s) => s.highlights.length === 1));
  assert.ok(segsP1.some((s) => s.highlights.length === 1));

  // Local read-range merging keeps gaps untouched
  assert.deepEqual(anchors.mergeReadRangesLocal([[0, 2]], [[5, 6], [2, 3]]), [[0, 3], [5, 6]]);
});

test('scroll track records only continuous forward reading spans and never backfills after jump/drag', () => {
  // After search-jump to para 20 at scrollTop 2000, small continuous forward scroll records only [20,0,21,12]
  let track = anchors.createScrollTrack({ chapterIndex: 0, paraIndex: 20, charOffset: 0 }, 2000);
  track = anchors.stepScrollTrack(track, 2120, 720);
  track = anchors.stepScrollTrack(track, 2240, 720);
  const res1 = anchors.finalizeScrollTrack(track, { chapterIndex: 0, paraIndex: 21, charOffset: 12 }, 2240, 720);
  assert.deepEqual(res1.readSpans, [[20, 0, 21, 12]]);

  // Large scrollbar drag (single step > 1.25 * viewportHeight) emits zero read spans
  let dragTrack = anchors.createScrollTrack({ chapterIndex: 0, paraIndex: 5, charOffset: 0 }, 300);
  dragTrack = anchors.stepScrollTrack(dragTrack, 1900, 720);
  const res2 = anchors.finalizeScrollTrack(dragTrack, { chapterIndex: 0, paraIndex: 18, charOffset: 0 }, 1900, 720);
  assert.deepEqual(res2.readSpans, []);

  // Backward scroll emits zero read spans
  let backTrack = anchors.createScrollTrack({ chapterIndex: 0, paraIndex: 10, charOffset: 0 }, 1000);
  backTrack = anchors.stepScrollTrack(backTrack, 820, 720);
  const res3 = anchors.finalizeScrollTrack(backTrack, { chapterIndex: 0, paraIndex: 8, charOffset: 0 }, 820, 720);
  assert.deepEqual(res3.readSpans, []);

  // Even small forward steps after a jump are rejected in the same gesture
  let mixedTrack = anchors.createScrollTrack({ chapterIndex: 0, paraIndex: 2, charOffset: 0 }, 100);
  mixedTrack = anchors.stepScrollTrack(mixedTrack, 1600, 720);
  mixedTrack = anchors.stepScrollTrack(mixedTrack, 1680, 720);
  const res4 = anchors.finalizeScrollTrack(mixedTrack, { chapterIndex: 0, paraIndex: 16, charOffset: 20 }, 1680, 720);
  assert.deepEqual(res4.readSpans, []);
});


test('synthetic preview highlight overlay preserves text, offsets and saved highlights', () => {
  const text = '窗外🚂列车缓缓驶过灯火通明的站台。';
  const saved = [{
    id: 'hl-saved-1',
    author_kind: 'persona',
    style: 'underline',
    color_key: 'sage',
    start_para_index: 2,
    start_char_offset: 0,
    end_para_index: 2,
    end_char_offset: 6,
  }];
  const preview = {
    id: '__preview__',
    author_kind: 'user',
    style: 'wavy',
    color_key: 'clay',
    start_para_index: 2,
    start_char_offset: 3,
    end_para_index: 2,
    end_char_offset: 11,
  };
  const segs = anchors.segmentParagraphSliceWithHighlights(2, text, 0, [...saved, preview]);
  assert.equal(segs.map((s) => s.text).join(''), text);
  assert.equal(segs[0].startCp, 0);
  assert.equal(segs[segs.length - 1].endCp, anchors.codePointLength(text));
  // Overlap slice [3, 6) keeps BOTH saved and preview highlight references intact
  const overlap = segs.find((s) => s.startCp === 3 && s.endCp === 6);
  assert.ok(overlap);
  assert.deepEqual(overlap.highlights.map((h) => h.id).sort(), ['__preview__', 'hl-saved-1']);
  // Saved-only slice [0, 3) untouched
  const savedOnly = segs.find((s) => s.startCp === 0 && s.endCp === 3);
  assert.deepEqual(savedOnly.highlights.map((h) => h.id), ['hl-saved-1']);
  // Preview-only slice [6, 11) cleanly marked
  const previewOnly = segs.find((s) => s.startCp === 6 && s.endCp === 11);
  assert.deepEqual(previewOnly.highlights.map((h) => h.id), ['__preview__']);
});
