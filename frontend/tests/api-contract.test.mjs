import assert from 'node:assert/strict';
import { afterEach, beforeEach, test } from 'node:test';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { pathToFileURL, fileURLToPath } from 'node:url';
import { build } from 'esbuild';



// All I/O is synthetic. Run this same suite on the unsplit API before moving it.
const root = mkdtempSync(join(tmpdir(), 'aevora-api-contract-'));
let api;
try {
  const entry = process.env.AEVORA_API_CONTRACT_ENTRY || fileURLToPath(new URL('../src/api.ts', import.meta.url));
  const outfile = join(root, 'api.mjs');
  await build({ entryPoints: [entry], outfile, bundle: true, platform: 'node', format: 'esm', logLevel: 'silent' });
  api = await import(pathToFileURL(outfile).href);
} finally { rmSync(root, { recursive: true, force: true }); }

let calls, storage, originalFetch, originalWindow;
beforeEach(() => {
  calls = []; storage = new Map();
  originalFetch = globalThis.fetch; originalWindow = globalThis.window;
  globalThis.window = { sessionStorage: {
    getItem: key => storage.get(key) ?? null,
    setItem: (key, value) => storage.set(key, value),
    removeItem: key => storage.delete(key),
  } };
  globalThis.fetch = async (url, init) => {
    calls.push({ url, init });
    throw new Error('Unexpected fetch: ' + url);
  };
});
afterEach(() => { globalThis.fetch = originalFetch; globalThis.window = originalWindow; });
function respond(body = {}, status = 200, statusText = '') {
  globalThis.fetch = async (url, init) => {
    calls.push({ url, init });
    return new Response(status === 204 ? null : JSON.stringify(body), { status, statusText });
  };
}
function recorded(method, url, body, signal) {
  assert.equal(calls.length, 1);
  const actual = calls[0];
  assert.equal(actual.url, url);
  assert.equal(actual.init?.method ?? 'GET', method);
  assert.equal(actual.init?.signal, signal);
  const headers = new Headers(actual.init?.headers);
  assert.equal(headers.get('Authorization'), 'Bearer contract-token');
  assert.equal(headers.get('Content-Type'), body === undefined ? null : 'application/json');
  if (body !== undefined) assert.deepEqual(JSON.parse(actual.init.body), body);
  else assert.equal(actual.init?.body, undefined);
}

test('session token is read for each request and removal clears authentication', async () => {
  respond({ token_required: true });
  assert.equal(api.getApiToken(), '');
  api.setApiToken('first'); await api.getAccessStatus();
  api.setApiToken('second'); await api.getAccessStatus();
  api.setApiToken(''); await api.getAccessStatus();
  assert.deepEqual(calls.map(c => new Headers(c.init.headers).get('Authorization')), ['Bearer first', 'Bearer second', null]);
  assert.equal(storage.has('aevora_access_token'), false);
});

const requestCases = [
  ['create named conversation', 'createDailyConversation', ['p/', { title: '自定义名称', mode: 'manual' }], 'POST', '/api/daily/conversations', { persona_id: 'p/', title: '自定义名称', distill_mode: 'manual', distill_idle_minutes: null, distill_idle_min_messages: null }],
  ['rename conversation', 'renameDailyConversation', ['c/', '新名称'], 'PATCH', '/api/daily/conversations/c%2F/title', { title: '新名称' }],
  ['conversation deletion preview', 'getConversationDeletionImpact', ['c/'], 'GET', '/api/daily/conversations/c%2F/deletion-impact'],
  ['archive conversation binds preflight', 'archiveDailyConversation', ['c/', 'checked-digest'], 'DELETE', '/api/daily/conversations/c%2F', { plan_digest: 'checked-digest' }],
  ['workspace project creation', 'createProject', ['项目', 'goal'], 'POST', '/api/projects', { name: '项目', goal: 'goal' }],
  ['workspace Codex idempotency', 'codexSend', ['任务 /', 'hello', 'same-key'], 'POST', '/api/workspace/codex/tasks/%E4%BB%BB%E5%8A%A1%20%2F/turns', { content: 'hello', idempotency_key: 'same-key' }],
  ['workspace steering identity', 'codexSteer', ['task/', 'run/', 'steer', 'key'], 'POST', '/api/workspace/codex/tasks/task%2F/turns/run%2F/steer', { content: 'steer', idempotency_key: 'key' }],
  ['workspace reasoning model binding', 'codexSelectEffort', ['model', 'high'], 'PUT', '/api/workspace/codex/reasoning-effort', { model: 'model', effort: 'high' }],
  ['workspace history cursor', 'codexHistory', ['task/', 'run /'], 'GET', '/api/workspace/codex/tasks/task%2F?before=run+%2F'],
  ['daily send identity and assets', 'sendDailyTurn', ['conversation/', 'hello', 'key', true, ['asset']], 'POST', '/api/daily/conversations/conversation%2F/turns', { content: 'hello', idempotency_key: 'key', skip_distillation_check: true, asset_ids: ['asset'] }],
  ['daily send defaults', 'sendDailyTurn', ['c', 'hello', 'key'], 'POST', '/api/daily/conversations/c/turns', { content: 'hello', idempotency_key: 'key', skip_distillation_check: false, asset_ids: [] }],
  ['daily stream start identity', 'startDailyTurn', ['c', 'hello', 'key'], 'POST', '/api/daily/conversations/c/turns/start', { content: 'hello', idempotency_key: 'key', skip_distillation_check: false, asset_ids: [] }],
  ['daily stream lookup identity', 'lookupDailyTurn', ['c/', 'key /?'], 'GET', '/api/daily/conversations/c%2F/turns/lookup?idempotency_key=key%20%2F%3F'],
  ['worldbook optimistic concurrency', 'deleteWorldbookBlock', ['p/', 'block/', 7], 'DELETE', '/api/daily/personas/p%2F/worldbook-blocks/block%2F?expected_revision=7'],
  ['worldbook core update', 'updateDailyPersonaCore', ['p/', { label: 'name', expected_revision: 4 }], 'PATCH', '/api/daily/personas/p%2F/core', { label: 'name', expected_revision: 4 }],
  ['memory edit concurrency', 'reviseAtomicMemory', ['p/', 'atom/', { content: 'edit', expected_revision_id: 'old', expected_sha256: 'digest' }], 'POST', '/api/daily/personas/p%2F/memory-center/atomic/atom%2F/revisions', { content: 'edit', expected_revision_id: 'old', expected_sha256: 'digest' }],
  ['memory prompt request identity', 'saveMemoryPrompt', ['key/', { body: 'edit', expected_revision: 'old', request_id: 'same-key' }], 'PUT', '/api/daily/memory-prompts/key%2F', { body: 'edit', expected_revision: 'old', request_id: 'same-key' }],
  ['model settings', 'saveModelProfile', ['role/', { provider: 'openai_compatible', base_url: 'https://provider.invalid', model: 'synthetic', api_key: '' }], 'PUT', '/api/daily/model-profiles/role%2F', { provider: 'openai_compatible', base_url: 'https://provider.invalid', model: 'synthetic', api_key: '' }],
  ['private letter opening stays explicit', 'openPrivateLetter', ['p/', 'letter/'], 'POST', '/api/daily/personas/p%2F/private-letters/letter%2F/open'],
];
for (const [name, fn, args, method, url, body] of requestCases) {
  test(name, async () => { api.setApiToken('contract-token'); respond(); await api[fn](...args); recorded(method, url, body); });
}

test('JSON requests preserve AbortSignal and abort rejection identity', async () => {
  const controller = new AbortController(); api.setApiToken('contract-token'); respond({ options: ['default'] });
  await api.getReasoningOptions('model /', 'provider', controller.signal);
  recorded('GET', '/api/daily/model-reasoning-options?model=model+%2F&provider=provider', undefined, controller.signal);
  const error = new DOMException('synthetic abort', 'AbortError');
  globalThis.fetch = async (_url, init) => { assert.equal(init.signal, controller.signal); throw error; };
  await assert.rejects(api.getReasoningOptions('m', 'p', controller.signal), e => e === error);
});

test('204, empty success bodies and malformed JSON keep their distinct behavior', async () => {
  respond({}, 204); assert.equal(await api.deleteWorldbookBlock('p', 'b', 1), undefined);
  globalThis.fetch = async () => new Response(''); assert.deepEqual(await api.getAccessStatus(), {});
  globalThis.fetch = async () => new Response('invalid'); await assert.rejects(api.getAccessStatus(), SyntaxError);
  globalThis.fetch = async () => new Response('invalid', { status: 500 }); await assert.rejects(api.getAccessStatus(), e => e instanceof api.ApiError && e.status === 500);
});

const errorEntrypoints = [
  ['workspace JSON', () => api.createProject('项目', 'goal')],
  ['daily JSON', () => api.sendDailyTurn('c', 'message', 'key')],
  ['daily upload', () => api.uploadDailyAsset('c', 'p', 'image', new File(['bytes'], 'image.png'))],
  ['workspace SSE', () => api.streamTaskEvents('task', 0, new AbortController().signal, () => {})],
  ['daily SSE', () => api.streamDailyTurn({ conversation_id: 'c', turn_id: 't', attempt_id: 'a', seq: 0 }, new AbortController().signal, () => {}, () => {})],
];
for (const [name, run] of errorEntrypoints) {
  test(name + ' uses the same public error constructors', async () => {
    respond({ error: { code: 'distillation_required', message: '整理', detail: { pending: 4 } } }, 409);
    await assert.rejects(run(), e => e instanceof api.DistillationRequired && e.message === '整理' && e.detail.pending === 4);
    respond({ error: { code: 'forbidden', message: 'denied', detail: { scope: 'owner' } } }, 403);
    await assert.rejects(run(), e => e instanceof api.ApiError && e.status === 403 && e.code === 'forbidden'
      && e.message === 'denied' && e.detail.scope === 'owner');
  });
}

test('missing error fields retain default classification', async () => {
  respond({}, 503, 'Unavailable');
  await assert.rejects(api.getAccessStatus(), e => e instanceof api.ApiError && e.status === 503 && e.code === 'http_error' && e.message === 'Unavailable');
});

test('daily uploads authenticate multipart without forcing Content-Type', async () => {
  api.setApiToken('upload-token'); respond({ asset: { id: 'asset' } });
  const file = new File(['synthetic bytes'], '名字.txt', { type: 'text/plain' });
  const result = await api.uploadDailyAsset('c/', 'p/', 'file', file);
  const { url, init } = calls[0]; const headers = new Headers(init.headers);
  assert.equal(init.method, 'POST'); assert.equal(headers.get('Authorization'), 'Bearer upload-token'); assert.equal(headers.has('Content-Type'), false);
  assert(init.body instanceof FormData); assert.equal(await init.body.get('file').text(), 'synthetic bytes'); assert.equal(init.body.get('file').name, '名字.txt');
  assert.equal(url, '/api/daily/conversations/c%2F/assets');
  assert.equal(init.body.get('persona_id'), 'p/'); assert.equal(init.body.get('kind'), 'file'); assert.equal(result.id, 'asset');
});

function streamed(chunks) {
  let index = 0; const state = { cancelled: 0, released: 0 };
  globalThis.fetch = async (url, init) => {
    calls.push({ url, init });
    return { ok: true, body: { getReader: () => ({
      read: async () => index < chunks.length ? { value: chunks[index++], done: false } : { value: undefined, done: true },
      cancel: async () => { state.cancelled++; }, releaseLock: () => { state.released++; },
    }) } };
  };
  return state;
}
const bytes = text => new TextEncoder().encode(text);
function byteChunks(text) { const all = bytes(text); return Array.from(all, byte => new Uint8Array([byte])); }
const turn = { conversation_id: 'c/', turn_id: 't/', attempt_id: 'a/', seq: 4 };

test('daily SSE preserves authentication, cursor, multiline data and split UTF-8/CRLF', async () => {
  api.setApiToken('contract-token'); const controller = new AbortController(), events = [], snapshots = [];
  const lifecycle = streamed(byteChunks(': ping\r\nevent: snapshot\r\ndata: {"text":\r\ndata: "中文"}\r\n\r\nevent: update\r\ndata: {"seq":5}\r\n\r\ndata: {"ignored":true}'));
  await api.streamDailyTurn(turn, controller.signal, e => events.push(e), s => snapshots.push(s));
  assert.deepEqual(snapshots, [{ text: '中文' }]); assert.deepEqual(events, [{ seq: 5 }]);
  recorded('GET', '/api/daily/conversations/c%2F/turns/t%2F/stream?attempt_id=a%2F&after=4', undefined, controller.signal);
  assert.equal(new Headers(calls[0].init.headers).get('Accept'), 'text/event-stream');
  assert.deepEqual(lifecycle, { cancelled: 1, released: 1 });
});

test('workspace SSE preserves cursor, split IDs and its existing reader cleanup', async () => {
  api.setApiToken('contract-token'); const controller = new AbortController(), seq = [];
  const lifecycle = streamed(byteChunks('id: 12\ndata: {}\n\nid: 0\n\nid: invalid\n\nid: 13\n\nid: 14'));
  await api.streamTaskEvents('task /', 7, controller.signal, id => seq.push(id));
  assert.deepEqual(seq, [12, 13]); recorded('GET', '/api/events/stream?task_id=task%20%2F&after=7', undefined, controller.signal);
  assert.deepEqual(lifecycle, { cancelled: 0, released: 1 });
});

test('daily SSE malformed data and invalid UTF-8 fail and release the reader', async () => {
  for (const [chunks, ErrorType] of [[byteChunks('data: invalid\n\n'), SyntaxError], [[new Uint8Array([255])], TypeError]]) {
    const lifecycle = streamed(chunks);
    await assert.rejects(api.streamDailyTurn(turn, new AbortController().signal, () => {}, () => {}), ErrorType);
    assert.deepEqual(lifecycle, { cancelled: 1, released: 1 });
  }
});

test('missing stream bodies preserve the different daily/workspace contracts', async () => {
  globalThis.fetch = async () => ({ ok: true, body: null });
  await assert.rejects(api.streamDailyTurn(turn, new AbortController().signal, () => {}, () => {}), /浏览器未提供流式响应/);
  assert.equal(await api.streamTaskEvents('task', 0, new AbortController().signal, () => {}), undefined);
});

test('idempotency key generation retains UUID, insecure-context and legacy fallbacks', () => {
  const original = Object.getOwnPropertyDescriptor(globalThis, 'crypto');
  try {
    Object.defineProperty(globalThis, 'crypto', { configurable: true, value: { randomUUID: () => 'native-key' } });
    assert.equal(api.newIdempotencyKey(), 'native-key');
    Object.defineProperty(globalThis, 'crypto', { configurable: true, value: { getRandomValues: array => array.fill(0) } });
    assert.equal(api.newIdempotencyKey(), '00000000-0000-4000-8000-000000000000');
    Object.defineProperty(globalThis, 'crypto', { configurable: true, value: undefined });
    assert.match(api.newIdempotencyKey(), /^turn-[a-z0-9]+-[a-z0-9]+$/);
  } finally { if (original) Object.defineProperty(globalThis, 'crypto', original); else delete globalThis.crypto; }
});

test('tool package settings preserve persona scope and explicit refresh', async () => {
  api.setApiToken('contract-token'); respond();
  const input = { enabled: true, fixed_injection: false, allowed_tools: ['tool'] };
  await api.updateDailyToolPackage('p/', 'package/', input);
  recorded('PUT', '/api/daily/personas/p%2F/tool-packages/package%2F', input);
  calls.length = 0; await api.refreshDailyToolPackage('package/');
  recorded('POST', '/api/daily/tool-packages/package%2F/refresh');
});

test('subscription login sends browser origin without inventing an account', async () => {
  api.setApiToken('contract-token'); window.location = { origin: 'https://ui.invalid' }; respond();
  await api.startChatGPTLogin();
  recorded('POST', '/api/daily/chatgpt/login', { origin: 'https://ui.invalid' });
});

test('download helpers keep authenticated blob retrieval, filenames and URL lifetime', async t => {
  api.setApiToken('contract-token');
  const originalDocument = globalThis.document, originalTimeout = globalThis.setTimeout;
  const originalCreate = URL.createObjectURL, originalRevoke = URL.revokeObjectURL;
  const anchors = [], revoked = [], timers = [], blobs = [];
  t.after(() => { globalThis.document = originalDocument; globalThis.setTimeout = originalTimeout; URL.createObjectURL = originalCreate; URL.revokeObjectURL = originalRevoke; });
  globalThis.document = { createElement: tag => { assert.equal(tag, 'a'); const anchor = { click() { anchors.push({ href: this.href, download: this.download }); } }; return anchor; } };
  globalThis.setTimeout = (callback, delay) => { timers.push({ callback, delay }); return 0; };
  URL.createObjectURL = blob => { assert(blob instanceof Blob); blobs.push(blob); return 'blob:synthetic'; };
  URL.revokeObjectURL = url => revoked.push(url);
  respond({ synthetic: 'bytes' });
  assert.equal(await api.fetchDailyAssetUrl('p/', 'asset/'), 'blob:synthetic');
  recorded('GET', '/api/daily/assets/asset%2F/thumbnail?persona_id=p%2F');
  calls.length = 0; await api.downloadDailyAsset('p/', 'asset/', '图片.png');
  recorded('GET', '/api/daily/assets/asset%2F/content?persona_id=p%2F');
  assert.deepEqual(anchors[0], { href: 'blob:synthetic', download: '图片.png' });
  assert.deepEqual(revoked, ['blob:synthetic']);
  calls.length = 0; await api.downloadChatGPTConnector(); recorded('GET', '/api/daily/chatgpt/connector');
  calls.length = 0; await api.downloadChatGPTLogin('login/'); recorded('GET', '/api/daily/chatgpt/login/login%2F/windows');
  assert.deepEqual(anchors.slice(1).map(a => a.download), ['aevora-chatgpt-connector.zip', 'Aevora-ChatGPT-Login.exe']);
  assert.deepEqual(timers.map(timer => timer.delay), [1000, 60000]);
  assert.equal(blobs.length, 4); timers.forEach(timer => timer.callback()); assert.equal(revoked.length, 3);
});

test('stream callback failures retain rejection identity and release readers', async () => {
  const error = new Error('synthetic callback');
  let lifecycle = streamed(byteChunks('data: {}\n\n'));
  await assert.rejects(api.streamDailyTurn(turn, new AbortController().signal, () => { throw error; }, () => {}), e => e === error);
  assert.deepEqual(lifecycle, { cancelled: 1, released: 1 });
  lifecycle = streamed(byteChunks('id: 1\n\n'));
  await assert.rejects(api.streamTaskEvents('task', 0, new AbortController().signal, () => { throw error; }), e => e === error);
  assert.deepEqual(lifecycle, { cancelled: 0, released: 1 });
});

for (const kind of ['daily', 'workspace']) {
  test(kind + ' mid-stream abort keeps its error identity and releases the reader', async () => {
    const error = new DOMException('synthetic read abort', 'AbortError');
    const lifecycle = { cancelled: 0, released: 0 };
    const controller = new AbortController();
    globalThis.fetch = async (_url, init) => {
      assert.equal(init.signal, controller.signal);
      return { ok: true, body: { getReader: () => ({
        read: async () => { controller.abort(); throw error; },
        cancel: async () => { lifecycle.cancelled++; },
        releaseLock: () => { lifecycle.released++; },
      }) } };
    };
    const result = kind === 'daily'
      ? api.streamDailyTurn(turn, controller.signal, () => {}, () => {})
      : api.streamTaskEvents('task', 0, controller.signal, () => {});
    await assert.rejects(result, e => e === error);
    assert.deepEqual(lifecycle, { cancelled: kind === 'daily' ? 1 : 0, released: 1 });
  });
}

for (const body of ['<html>secret gateway body</html>', 'secret plain text', '', '{broken']) {
  test(`non-JSON error keeps HTTP status: ${body.slice(0, 10)}`, async () => {
    globalThis.fetch = async () => new Response(body, {status: 502, statusText: 'Bad Gateway'});
    await assert.rejects(api.getAccessStatus(), error => error instanceof api.ApiError && error.status === 502 && error.message === 'Bad Gateway');
  });
}
test('FastAPI validation exposes field and reason without echoed input', async () => {
  respond({detail: [{loc: ['body','count'], msg: 'Input should be greater than 0', type: 'greater_than', input: 'secret-input', ctx: {value: 'secret-context'}}]}, 422, 'Unprocessable Entity');
  await assert.rejects(api.getAccessStatus(), error => {
    assert(error instanceof api.ApiError); assert.equal(error.status, 422);
    assert.match(error.message, /body.count.*greater than 0/);
    assert(!JSON.stringify(error).includes('secret')); return true;
  });
});


test('daily history page scopes and encodes its cursor without changing the legacy endpoint', async () => {
  api.setApiToken('contract-token');
  const page = {messages: [{id: '旧消息'}], has_older: true, has_newer: false};
  respond(page);
  assert.deepEqual(await api.listDailyMessagePage('c/a', {around: 'm/旧'}), page);
  recorded('GET', '/api/daily/conversations/c%2Fa/messages?paged=true&limit=60&around=m%2F%E6%97%A7');
});

test('background activity settings send only the requested switch patch', async () => {
  api.setApiToken('contract-token');
  respond({ cognition_review_enabled: false, nightly_consolidation_enabled: true });
  await api.getBackgroundActivitySettings();
  recorded('GET', '/api/daily/background/settings');
  calls.length = 0;
  const patch = { cognition_review_enabled: true };
  await api.updateBackgroundActivitySettings(patch);
  recorded('PUT', '/api/daily/background/settings', patch);
});
