import test from 'node:test';
import assert from 'node:assert/strict';
import esbuild from 'esbuild';
import { pathToFileURL } from 'node:url';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

// Transpile streamingMarkdownBlocks.ts once into a temp .mjs file for node:test
const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'aevora-smd-'));
const outFile = path.join(tmpDir, 'streamingMarkdownBlocks.mjs');
esbuild.buildSync({
  entryPoints: ['src/ui/streamingMarkdownBlocks.ts'],
  outfile: outFile,
  format: 'esm',
  bundle: false,
});
const { splitStreamingMarkdown } = await import(pathToFileURL(outFile).href);

test('short text (<1024 chars) stays single block without fallback', () => {
  const s = '# Title\n\nParagraph 1\n\nParagraph 2\n';
  const r = splitStreamingMarkdown(s);
  assert.equal(r.fallback, false);
  assert.deepEqual(r.blocks, [s]);
});

test('long rich markdown splits at safe top-level boundaries and preserves exact concatenation', () => {
  let doc = '';
  for (let i = 1; i <= 10; i++) {
    doc += `### Section ${i}\n\n| A | B |\n| --- | --- |\n| ${i} | v |\n\n\`\`\`ts\nconst x = ${i};\n\n// blank line inside fence\nreturn x;\n\`\`\`\n\n`;
  }
  const r = splitStreamingMarkdown(doc);
  assert.equal(r.fallback, false);
  assert.ok(r.blocks.length >= 20, `expected >=20 blocks, got ${r.blocks.length}`);
  assert.equal(r.blocks.join(''), doc, 'exact concatenation must match original');
  // Blank line inside fenced code block must NEVER split the fence
  for (const b of r.blocks) {
    const fences = (b.match(/^```/gm) || []).length;
    assert.ok(fences === 0 || fences === 2, `block must not contain unclosed fence: ${b.slice(0, 60)}`);
  }
});

test('unclosed fence at tail stays intact even with internal blank lines', () => {
  const prefix = 'A'.repeat(1100) + '\n\n';
  const tail = '```python\ndef foo():\n\n    return 1\n\n# still open';
  const doc = prefix + tail;
  const r = splitStreamingMarkdown(doc);
  assert.equal(r.fallback, false);
  assert.equal(r.blocks.length, 2);
  assert.equal(r.blocks[0], prefix);
  assert.equal(r.blocks[1], tail);
});

test('tilde fences (~~~) with internal blank lines are not split', () => {
  const prefix = 'P'.repeat(1100) + '\n\n';
  const fenced = '~~~\nline1\n\nline2\n~~~\n\nAfter';
  const doc = prefix + fenced;
  const r = splitStreamingMarkdown(doc);
  assert.equal(r.fallback, false);
  assert.equal(r.blocks.length, 3);
  assert.equal(r.blocks[1], '~~~\nline1\n\nline2\n~~~\n\n');
  assert.equal(r.blocks[2], 'After');
});

test('loose and nested lists are NOT split across blank lines', () => {
  const prefix = 'Intro '.repeat(220) + '\n\n';
  const list = '1. First item\n\n   Nested continuation\n\n2. Second item\n\n   - sub A\n\n   - sub B\n\n3. Third item\n\nClosing paragraph';
  const doc = prefix + list;
  const r = splitStreamingMarkdown(doc);
  assert.equal(r.fallback, false);
  assert.equal(r.blocks.length, 3);
  assert.ok(r.blocks[1].includes('1. First item') && r.blocks[1].includes('3. Third item'));
  assert.equal(r.blocks[2], 'Closing paragraph');
});

test('blockquotes separated by blank lines stay together when continued with >', () => {
  const prefix = 'Intro '.repeat(220) + '\n\n';
  const bq = '> Quote line 1\n\n> Quote line 2\n\nNormal paragraph';
  const doc = prefix + bq;
  const r = splitStreamingMarkdown(doc);
  assert.equal(r.fallback, false);
  assert.equal(r.blocks.length, 3);
  assert.ok(r.blocks[1].includes('> Quote line 1') && r.blocks[1].includes('> Quote line 2'));
  assert.equal(r.blocks[2], 'Normal paragraph');
});

test('reference link definitions trigger full-document fallback', () => {
  const doc = 'See [example][ex].\n\n' + 'Body '.repeat(250) + '\n\n[ex]: https://example.com\n';
  const r = splitStreamingMarkdown(doc);
  assert.equal(r.fallback, true);
  assert.deepEqual(r.blocks, [doc]);
});

test('GFM footnotes trigger full-document fallback', () => {
  const doc = 'Text with note[^1].\n\n' + 'Body '.repeat(250) + '\n\n[^1]: Footnote body.\n';
  const r = splitStreamingMarkdown(doc);
  assert.equal(r.fallback, true);
  assert.deepEqual(r.blocks, [doc]);
});

test('incremental prefix stability: appending to tail keeps prior blocks byte-identical', () => {
  let base = '';
  for (let i = 1; i <= 5; i++) {
    base += `Paragraph ${i}: ` + 'x'.repeat(220) + '\n\n';
  }
  const r1 = splitStreamingMarkdown(base + 'Tail start');
  const r2 = splitStreamingMarkdown(base + 'Tail start and more words');
  assert.equal(r1.blocks.length, r2.blocks.length);
  for (let i = 0; i < r1.blocks.length - 1; i++) {
    assert.equal(r1.blocks[i], r2.blocks[i], `stable block ${i} must remain identical`);
  }
});
test("multi-line HTML comments and type-1 HTML blocks trigger full-document fallback", () => {
  const pad = "这是一段足够长的正文内容，用来超过切分阈值。".repeat(60);
  const commentDoc = `${pad}\n\n<!--\n第一行注释\n\n第二行注释不应在流式阶段露出来\n-->\n\n结尾段落。`;
  const res1 = splitStreamingMarkdown(commentDoc);
  assert.equal(res1.fallback, true);
  assert.deepEqual(res1.blocks, [commentDoc]);

  const preDoc = `${pad}\n\n<pre>\nline 1\n\nline 2\n</pre>\n\n结尾。`;
  const res2 = splitStreamingMarkdown(preDoc);
  assert.equal(res2.fallback, true);
  assert.deepEqual(res2.blocks, [preDoc]);
});

test("HTML comments inside fenced code blocks do NOT trigger fallback", () => {
  const pad = "普通段落内容用于凑足长度，确保进入块切分逻辑。".repeat(60);
  const doc = `${pad}\n\n~~~html\n<!-- fenced comment -->\n\n<div>inside fence</div>\n~~~\n\n收尾段落。`;
  const res = splitStreamingMarkdown(doc);
  assert.equal(res.fallback, false);
  assert.ok(res.blocks.length >= 2);
  assert.equal(res.blocks.join(""), doc);
});
