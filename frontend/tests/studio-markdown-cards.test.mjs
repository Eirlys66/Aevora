import assert from 'node:assert/strict';
import { test } from 'node:test';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { build } from 'esbuild';

const source = fileURLToPath(new URL('../src/', import.meta.url));
const temporary = mkdtempSync(join(source, '../.tmp-md-cards-'));
let mod;
try {
  const outfile = join(temporary, 'bundle.mjs');
  await build({
    stdin: {
      contents: `
        import React from "react";
        import { renderToStaticMarkup } from "react-dom/server";
        import MarkdownMessage from "./components/MarkdownMessage";
        import { fetchStudioShareCardShared, invalidateStudioShareCard } from "./components/StudioShareCard";
        export { React, renderToStaticMarkup, MarkdownMessage, fetchStudioShareCardShared, invalidateStudioShareCard };
      `,
      resolveDir: source,
      loader: 'tsx',
    },
    outfile,
    bundle: true,
    packages: 'external',
    platform: 'node',
    format: 'esm',
    loader: { '.css': 'empty' },
    logLevel: 'silent',
  });
  mod = await import(pathToFileURL(outfile).href);
} finally {
  rmSync(temporary, { recursive: true, force: true });
}

test('P2-03: fenced code, inline code, and links NEVER render StudioShareCard; prose multi-cards DO', () => {
  const md = [
    '下面是示例语法：',
    '',
    '```markdown',
    '[[studio-card:creation_fenced1]]',
    '```',
    '',
    '行内代码 `[[studio-card:creation_inline1]]` 与链接 [看这里 [[studio-card:creation_link1]]](https://example.com) 应保持原样。',
    '',
    '正文里的真实卡片：[[studio-card:creation_real1]] 以及 [[studio-card:creation_real2]]。',
  ].join('\n');

  const html = mod.renderToStaticMarkup(mod.React.createElement(mod.MarkdownMessage, { content: md, streaming: false }));

  // Fenced code, inline code, and link text must remain literal
  assert.equal(html.includes('[[studio-card:creation_fenced1]]'), true, 'fenced code literal lost');
  assert.equal(html.includes('[[studio-card:creation_inline1]]'), true, 'inline code literal lost');
  assert.equal(html.includes('[[studio-card:creation_link1]]'), true, 'link text literal lost');

  // Prose tokens must be replaced by 2 StudioShareCard placeholders (NOT literal tokens)
  assert.equal(html.includes('[[studio-card:creation_real1]]'), false, 'real card 1 was not rendered');
  assert.equal(html.includes('[[studio-card:creation_real2]]'), false, 'real card 2 was not rendered');
  const cardMatches = html.match(/studio-share-card/g) || [];
  assert.equal(cardMatches.length, 2, `expected 2 rendered cards, got ${cardMatches.length}`);

  // While streaming, cards must NOT render prematurely
  const streamingHtml = mod.renderToStaticMarkup(
    mod.React.createElement(mod.MarkdownMessage, { content: '正文 [[studio-card:creation_real1]]', streaming: true }),
  );
  assert.equal(streamingHtml.includes('studio-share-card'), false);
});

test('P2-04: StudioShareCard deduplicates concurrent fetches and revalidates after invalidation', async () => {
  let fetchCount = 0;
  let available = true;
  const origWindow = globalThis.window;
  const origFetch = globalThis.fetch;
  globalThis.window = {
    sessionStorage: { getItem: () => 'tok', setItem: () => {}, removeItem: () => {} },
  };
  globalThis.fetch = async () => {
    fetchCount += 1;
    return new Response(
      JSON.stringify({
        id: 'creation_shared_1',
        available,
        title: available ? '星图 v1' : undefined,
        reason: available ? undefined : '已撤下',
      }),
      { status: 200, headers: { 'Content-Type': 'application/json' } },
    );
  };

  try {
    const [a, b, c] = await Promise.all([
      mod.fetchStudioShareCardShared('creation_shared_1', { force: true }),
      mod.fetchStudioShareCardShared('creation_shared_1'),
      mod.fetchStudioShareCardShared('creation_shared_1'),
    ]);
    assert.equal(fetchCount, 1, 'concurrent requests for same creation must deduplicate');
    assert.equal(a.available, true);
    assert.equal(b.title, '星图 v1');
    assert.equal(c.title, '星图 v1');

    // After unpublish + invalidation, next fetch gets fresh unavailable status
    available = false;
    mod.invalidateStudioShareCard('creation_shared_1');
    const after = await mod.fetchStudioShareCardShared('creation_shared_1');
    assert.equal(fetchCount, 2);
    assert.equal(after.available, false);
    assert.equal(after.reason, '已撤下');
  } finally {
    globalThis.window = origWindow;
    globalThis.fetch = origFetch;
  }
});

