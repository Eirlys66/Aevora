import assert from 'node:assert/strict';
import { test } from 'node:test';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { build } from 'esbuild';

const source = fileURLToPath(new URL('../src/', import.meta.url));
const temporary = mkdtempSync(join(tmpdir(), 'aevora-studio-api-'));
let studio;
try {
  const outfile = join(temporary, 'studio.mjs');
  await build({
    entryPoints: [join(source, 'api/studio.ts')],
    outfile,
    bundle: true,
    platform: 'node',
    format: 'esm',
    logLevel: 'silent',
  });
  studio = await import(pathToFileURL(outfile).href);
} finally {
  rmSync(temporary, { recursive: true, force: true });
}

test('P0-02: every studio API endpoint uses single /api/studio/ prefix with expected method and body', async () => {
  const calls = [];
  const origWindow = globalThis.window;
  const origFetch = globalThis.fetch;
  globalThis.window = {
    sessionStorage: { getItem: () => 'test-token', setItem: () => {}, removeItem: () => {} },
  };
  globalThis.fetch = async (url, init = {}) => {
    calls.push({
      url: String(url),
      method: String(init.method || 'GET').toUpperCase(),
      body: init.body ? JSON.parse(String(init.body)) : undefined,
    });
    return new Response(JSON.stringify({ ok: true }), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });
  };

  try {
    await studio.listStudioCreations('p_1');
    await studio.getStudioCreation('c_1');
    await studio.listStudioFiles('c_1');
    await studio.readStudioFile('c_1', 'src/app.js');
    await studio.previewStudioCreation('c_1', 'v_1');
    await studio.setStudioVisibility('c_1', 'unpublish', { reason: '紧急撤下' });
    await studio.listStudioGallery({ persona_id: 'p_1', kind: 'app', sort: 'recent' });
    await studio.issueGalleryViewTicket('c_1');
    await studio.issueVersionViewTicket('c_1', 'v_1');
    await studio.readStudioCodexChat('c_1', '关键词');
    await studio.interruptStudioCodex('c_1');
    await studio.getStudioShareCard('c_1');
  } finally {
    globalThis.window = origWindow;
    globalThis.fetch = origFetch;
  }

  assert.equal(calls.length, 12);
  for (const c of calls) {
    assert.equal(c.url.startsWith('/api/studio/'), true, `expected /api/studio/, got ${c.url}`);
    assert.equal(c.url.includes('/api/api/'), false, `double /api prefix detected: ${c.url}`);
  }

  assert.deepEqual(calls[0], { url: '/api/studio/creations?persona_id=p_1', method: 'GET', body: undefined });
  assert.deepEqual(calls[1], { url: '/api/studio/creations/c_1', method: 'GET', body: undefined });
  assert.deepEqual(calls[2], { url: '/api/studio/creations/c_1/files', method: 'GET', body: undefined });
  assert.deepEqual(calls[3], { url: '/api/studio/creations/c_1/file?path=src%2Fapp.js', method: 'GET', body: undefined });
  assert.deepEqual(calls[4], { url: '/api/studio/creations/c_1/preview', method: 'POST', body: { version_id: 'v_1' } });
  assert.deepEqual(calls[5], {
    url: '/api/studio/creations/c_1/visibility',
    method: 'POST',
    body: { action: 'unpublish', reason: '紧急撤下', actor: 'owner' },
  });
  assert.deepEqual(calls[6], {
    url: '/api/studio/gallery?persona_id=p_1&kind=app&sort=recent',
    method: 'GET',
    body: undefined,
  });
  assert.deepEqual(calls[7], { url: '/api/studio/gallery/c_1/view-ticket', method: 'POST', body: undefined });
  assert.deepEqual(calls[8], { url: '/api/studio/creations/c_1/versions/v_1/view-ticket', method: 'POST', body: undefined });
  assert.deepEqual(calls[9], {
    url: '/api/studio/creations/c_1/codex/chat?q=%E5%85%B3%E9%94%AE%E8%AF%8D',
    method: 'GET',
    body: undefined,
  });
  assert.deepEqual(calls[10], { url: '/api/studio/creations/c_1/codex/interrupt', method: 'POST', body: { actor: 'owner' } });
  assert.deepEqual(calls[11], { url: '/api/studio/cards/c_1', method: 'GET', body: undefined });
});

