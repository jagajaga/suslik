// SPDX-License-Identifier: AGPL-3.0-only

// A chat with no messages may still hold unsent work: a draft here, or one only a device has. The gateway can't see
// every device, so connecting and timers don't delete a chat just because it has no messages.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { openDb, Store } from '../src/db.js';
import { Bridge } from '../src/bridge.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw } from './fake-openclaw.js';

const settle = async () => { for (let i = 0; i < 20; i++) await new Promise((r) => setTimeout(r, 0)); };
const LONG_AGO = 1000;

function setup () {
  const store = new Store(openDb(':memory:'));
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config: loadConfig({ SUSLIK_PACE_MS: '0' }) });
  const deleted = [];
  const emit = bridge.emit.bind(bridge);
  bridge.emit = (name, ...args) => { if (name === 'chat.deleted') deleted.push(args[0]); return emit(name, ...args); };
  const chat = (n) => store.createChat({ sessionKey: `agent:main:dashboard:empty-${n}`, origin: 'app', at: LONG_AGO });
  return { store, oc, bridge, deleted, chat };
}

test('connecting keeps old empty chats: with a draft here, and with nothing here (a device may hold one)', async () => {
  const { store, oc, bridge, deleted, chat } = setup();
  const withDraft = chat(1);
  const without = chat(2);
  bridge.draftStore.put(withDraft, { text: 'not sent yet' }, { at: Date.now() });
  for (let i = 0; i < 2; i++) { // the first connection, then a repeated ready event
    oc.connect();
    await settle();
  }
  for (const c of [withDraft, without]) {
    assert.equal(store.chatById(c.id)?.deleted, 0, `chat ${c.id} is kept`);
    assert.equal(store.chatById(c.id).synced, 1, `startup got as far as syncing chat ${c.id}`);
  }
  assert.equal(bridge.draftStore.get(store.chatById(withDraft.id)).text, 'not sent yet');
  assert.deepEqual(deleted, []);
  assert.ok(!oc.calls.some((c) => ['sessions.delete', 'sessions.patch'].includes(c.method)));
});

test('the user can still delete an empty chat', async () => {
  const { store, oc, bridge, deleted, chat } = setup();
  const c = chat(1);
  oc.connect();
  await settle();
  await bridge.deleteChat(c.id, c.user_id);
  assert.notEqual(store.chatById(c.id)?.deleted, 0);
  assert.ok(deleted.some((e) => e.chatId === c.id));
});

test('main.js: one-line timers do not directly call a bridge method containing this.deleteChat()', () => {
  const main = fs.readFileSync(new URL('../src/main.js', import.meta.url), 'utf8');
  const timers = main.split('\n').filter((l) => /\bset(Interval|Timeout)\s*\(/.test(l));
  assert.ok(timers.length > 0, 'the timers were found');
  for (const l of timers) for (const [, method] of l.matchAll(/\bbridge\.(\w+)\s*\(/g)) {
    const body = typeof Bridge.prototype[method] === 'function' ? String(Bridge.prototype[method]) : '';
    assert.ok(body, `bridge.${method} exists`);
    assert.ok(!/\bthis\.deleteChat\s*\(/.test(body), `a timer calls bridge.${method}, which deletes chats`);
  }
});
