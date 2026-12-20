import assert from 'node:assert/strict';
import { test } from 'node:test';
import { build } from 'esbuild';

const compiled = await build({ entryPoints: ['src/ui/chatStreamPublisher.ts'], bundle: true,
  write: false, platform: 'node', format: 'esm', logLevel: 'silent' });
const { createStreamPublisher } = await import('data:text/javascript;base64,' + Buffer.from(compiled.outputFiles[0].contents).toString('base64'));

function fixture(run) {
  const original = globalThis.window;
  const timers = new Map(), updates = [], controller = new AbortController();
  let key = 0;
  globalThis.window = { setTimeout: callback => { timers.set(++key, callback); return key; }, clearTimeout: id => timers.delete(id) };
  const publisher = createStreamPublisher(controller.signal, (state, reconnecting) => updates.push({ state, reconnecting }));
  const tick = () => { for (const callback of [...timers.values()]) callback(); };
  try { run({ publisher, controller, updates, timers, tick }); }
  finally { publisher.dispose(); globalThis.window = original; }
}

test('burst text retains the latest complete text and uses one scheduled paint', () => fixture(({ publisher, updates, timers, tick }) => {
  for (let seq = 1; seq <= 100; seq++) publisher.publish({ seq, text: '字'.repeat(seq) }, false, true);
  assert.equal(updates.length, 0);
  assert.equal(timers.size, 1);
  tick();
  assert.equal(updates.length, 1);
  assert.equal(updates[0].state.text.length, 100);
  assert.equal(updates[0].state.seq, 100);
  assert.equal(timers.size, 0);
}));

for (const state of ['tool_running', 'completed', 'failed', 'interrupted']) {
  test(`${state} publishes immediately and cannot be overwritten by a delayed text paint`, () => fixture(({ publisher, updates, timers, tick }) => {
    publisher.publish({ seq: 1, state: 'generating' }, false, true);
    publisher.publish({ seq: 2, state, text: '完整文字' }, false);
    tick();
    assert.deepEqual(updates, [{ state: { seq: 2, state, text: '完整文字' }, reconnecting: false }]);
    assert.equal(timers.size, 0);
  }));
}

test('reconnect state and snapshot are immediate', () => fixture(({ publisher, updates, tick }) => {
  publisher.publish({ seq: 9 }, false, true);
  publisher.publish({ seq: 9 }, true);
  publisher.publish({ seq: 15 }, false);
  tick();
  assert.deepEqual(updates.map(update => [update.state.seq, update.reconnecting]), [[9, true], [15, false]]);
}));

test('switching or stopping observation cancels all pending paints', () => fixture(({ publisher, controller, updates, timers, tick }) => {
  publisher.publish({ seq: 1 }, false, true);
  controller.abort();
  publisher.publish({ seq: 2 }, false);
  tick();
  assert.equal(timers.size, 0);
  assert.deepEqual(updates, []);
}));
