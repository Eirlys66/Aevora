import assert from 'node:assert/strict';
import { test } from 'node:test';
import { mkdtempSync, readdirSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { build } from 'esbuild';
import ts from 'typescript';

const source = fileURLToPath(new URL('../src/', import.meta.url));
const entry = join(source, 'api.ts'), directory = join(source, 'api');
const temporary = mkdtempSync(join(tmpdir(), 'aevora-api-modules-'));
let api, client, streaming;
try {
  const outfile = join(temporary, 'owners.mjs');
  await build({ stdin: {
    contents: 'import * as api from "./api"; import * as client from "./api/client"; import * as streaming from "./dailyStreaming"; export { api, client, streaming };',
    resolveDir: source, loader: 'ts',
  }, outfile, bundle: true, platform: 'node', format: 'esm', logLevel: 'silent' });
  ({ api, client, streaming } = await import(pathToFileURL(outfile).href));
} finally { rmSync(temporary, { recursive: true, force: true }); }

function parse(file) { return ts.createSourceFile(file, readFileSync(file, 'utf8'), ts.ScriptTarget.Latest, true); }

test('public entry only re-exports owners and keeps one identity for each error class', () => {
  assert(parse(entry).statements.every(ts.isExportDeclaration));
  for (const name of ['ApiError', 'DistillationRequired', 'getApiToken', 'setApiToken', 'newIdempotencyKey']) {
    assert.equal(api[name], client[name], name);
  }
  for (const name of ['request', 'throwApiError', 'BASE', 'TOKEN_KEY']) assert.equal(name in api, false, name);
});

test('owner modules never import the public entry and have no dependency cycles', () => {
  const files = readdirSync(directory).filter(name => name.endsWith('.ts')).map(name => join(directory, name));
  const graph = new Map();
  for (const file of files) {
    const dependencies = [];
    for (const node of parse(file).statements) {
      if (!ts.isImportDeclaration(node) && !ts.isExportDeclaration(node)) continue;
      if (!node.moduleSpecifier || !ts.isStringLiteral(node.moduleSpecifier)) continue;
      const specifier = node.moduleSpecifier.text;
      if (!specifier.startsWith('.')) continue;
      const target = resolve(dirname(file), specifier) + '.ts';
      assert.notEqual(target, entry, file + ' imports public entry');
      if (files.includes(target)) dependencies.push(target);
    }
    graph.set(file, dependencies);
  }
  const visited = new Set();
  function visit(file, active) {
    assert(!active.has(file), 'circular dependency: ' + [...active, file].join(' -> '));
    if (visited.has(file)) return;
    for (const dependency of graph.get(file)) visit(dependency, new Set([...active, file]));
    visited.add(file);
  }
  for (const file of files) visit(file, new Set());
});

test('shared request preserves caller headers, signal and body while reading the latest token', async t => {
  const previousWindow = globalThis.window, previousFetch = globalThis.fetch;
  t.after(() => { globalThis.window = previousWindow; globalThis.fetch = previousFetch; });
  const storage = new Map();
  globalThis.window = { sessionStorage: { getItem: key => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, value), removeItem: key => storage.delete(key) } };
  const requests = []; globalThis.fetch = async (url, init) => { requests.push({ url, init }); return new Response('{}'); };
  const controller = new AbortController();
  const headers = new Headers({ 'Content-Type': 'application/custom', 'X-Trace': 'kept', Authorization: 'caller' });
  api.setApiToken('new-token');
  await client.request('/contract', { method: 'PUT', headers, body: 'unchanged body', signal: controller.signal });
  assert.equal(requests[0].url, '/api/contract');
  assert.equal(requests[0].init.body, 'unchanged body'); assert.equal(requests[0].init.method, 'PUT');
  assert.equal(requests[0].init.signal, controller.signal);
  assert.equal(requests[0].init.headers.get('Content-Type'), 'application/custom');
  assert.equal(requests[0].init.headers.get('X-Trace'), 'kept');
  assert.equal(requests[0].init.headers.get('Authorization'), 'Bearer new-token');
  assert.equal(headers.get('Authorization'), 'caller', 'caller headers must not be mutated');
  api.setApiToken(''); await client.request('/contract', { headers });
  assert.equal(requests[1].init.headers.get('Authorization'), 'caller');
});

test('stream orchestration throws instances of the public error classes', () => {
  assert.throws(() => streaming.throwIfFailed({ state: 'failed', error: { code: 'distillation_required', message: '整理', detail: { pending: 4 } } }),
    e => e instanceof api.DistillationRequired && e instanceof client.DistillationRequired && e.detail.pending === 4);
  assert.throws(() => streaming.throwIfFailed({ state: 'failed', error: { code: 'provider_failed', message: 'failed', detail: {} } }),
    e => e instanceof api.ApiError && e instanceof client.ApiError && e.code === 'provider_failed');
});
