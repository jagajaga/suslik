// SPDX-License-Identifier: AGPL-3.0-only

// Comments on selected text: the owner's message shows a numbered list, the bot gets the app's structured `prompt`,
// the Telegram copy shows the same list as every other "📱" message.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openDb, Store } from '../src/db.js';
import { Bridge, BridgeError } from '../src/bridge.js';
import { loadConfig } from './test-config.js';
import { inlineHtml, mdToTelegramHtml } from '../src/telegram-format.js';
import { FakeOpenClaw } from './fake-openclaw.js';

const tick = () => new Promise((r) => setTimeout(r, 0));
const settle = async () => { for (let i = 0; i < 20; i++) await tick(); };

function setup () {
  const store = new Store(openDb(':memory:'));
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config: loadConfig({ SUSLIK_PACE_MS: '0' }) });
  return { store, oc, bridge };
}

const LIST = '1. *«bus 27»* → is it crowded?\n2. *«Retiro»* → with a bike?';
const PROMPT = '[Suslik text comments] Answer each comment.';

test('the bot gets the prompt, the app and history get the list; a retry keeps both', async () => {
  const { oc, bridge } = setup();
  oc.connect();
  await settle();
  const chat = await bridge.createChat('Madrid');
  const sent = await bridge.sendText(chat.id, { clientId: 'c1', text: LIST, prompt: PROMPT });
  assert.equal(sent.text, LIST);
  assert.equal(sent.prompt, undefined, 'the prompt is never returned');
  const sends = oc.calls.filter((c) => c.method === 'chat.send');
  assert.equal(sends.length, 1);
  assert.equal(sends[0].params.message, PROMPT);
  const again = await bridge.sendText(chat.id, { clientId: 'c1', text: LIST, prompt: PROMPT });
  assert.equal(again.id, sent.id);
  assert.equal(oc.calls.filter((c) => c.method === 'chat.send').length, 1, 'the bot hears it once');
  const { messages } = await bridge.history(chat.id, 0, 50);
  assert.equal(messages.find((m) => m.id === sent.id).text, LIST);
});

test('a message sent while the bot is away is delivered later with its prompt', async () => {
  const { oc, bridge } = setup();
  const chat = await bridge.createChat('Madrid');
  const sent = await bridge.sendText(chat.id, { clientId: 'c2', text: LIST, prompt: PROMPT });
  assert.equal(sent.delivery, 'waiting');
  oc.connect();
  await settle();
  await bridge.pumpOutbox(chat.id, { now: true });
  await settle();
  const send = oc.calls.find((c) => c.method === 'chat.send');
  assert.equal(send.params.message, PROMPT);
});

test('without a prompt the bot gets the text, and a huge prompt is refused', async () => {
  const { oc, bridge } = setup();
  oc.connect();
  await settle();
  const chat = await bridge.createChat('Madrid');
  await bridge.sendText(chat.id, { clientId: 'p', text: 'plain' });
  assert.equal(oc.calls.find((c) => c.method === 'chat.send').params.message, 'plain');
  await assert.rejects(bridge.sendText(chat.id, { clientId: 'h', text: 'x', prompt: 'y'.repeat(100_001) }), (e) => e instanceof BridgeError && e.status === 413);
});

test('the Telegram copy renders the list: numbers kept, fragments italic, escaped markup literal', () => {
  const html = mdToTelegramHtml('1. *«a \\*b\\* \\_c\\_ \\[d\\] \\`e\\`»* → is <this> ok?\n2. *«two»* → **yes**\n\nOverall note');
  assert.ok(html.includes('1. <i>«a *b* _c_ [d] `e`»</i> → is &lt;this&gt; ok?'), html);
  assert.ok(html.includes('2. <i>«two»</i> → <b>yes</b>'), html);
  assert.ok(html.includes('Overall note'), html);
});

test('backslashes that escape nothing stay, and code spans keep theirs', () => {
  assert.equal(inlineHtml('C:\\dir and \\n'), 'C:\\dir and \\n');
  assert.equal(inlineHtml('`a\\*b`'), '<code>a\\*b</code>');
  assert.equal(inlineHtml('a\\\\b'), 'a\\b');
});
