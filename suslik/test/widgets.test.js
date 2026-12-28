// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { Auth, totpAt } from '../src/auth.js';
import { openDb, Store, messageJson } from '../src/db.js';
import { Bridge } from '../src/bridge.js';
import { loadConfig } from './test-config.js';
import { TelegramMirror } from '../src/telegram-mirror.js';
import { Cards } from '../src/cards.js';
import { Widgets, normalizeWidget, withHead, LINK_CSP, LINK_PERMISSIONS, LIMITS } from '../src/widgets.js';
import { buildBotServer, buildServer } from '../src/server.js';
import { FakeOpenClaw } from './fake-openclaw.js';

const SECRET = 'JBSWY3DPEHPK3PXP';
const tick = () => new Promise((r) => setTimeout(r, 0));
const settle = async () => { for (let i = 0; i < 20; i++) await tick(); };

class FakeTelegram {
  constructor () { this.calls = []; this.nextThread = 500; this.nextMsg = 9000; }
  async call (method, params) {
    this.calls.push({ method, params });
    if (method === 'createForumTopic') return { message_thread_id: this.nextThread++, name: params.name };
    if (method === 'editForumTopic') return true;
    return { message_id: this.nextMsg++ };
  }
}

function setup () {
  const store = new Store(openDb(':memory:'));
  const oc = new FakeOpenClaw();
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_TELEGRAM_TOKEN: 'x', SUSLIK_TELEGRAM_CHAT_ID: '1', SUSLIK_TELEGRAM_SETTLE_MS: '0', SUSLIK_TELEGRAM_RENAME_MS: '0' });
  const bridge = new Bridge({ store, oc, config });
  const tg = new FakeTelegram();
  const mirror = new TelegramMirror({ store, api: tg, oc, config });
  mirror.cfg = { ...mirror.cfg, cardDelayMs: 0 };
  bridge.mirror = mirror;
  const cards = new Cards({ store, bridge, ownerTelegramId: '1' });
  const widgets = new Widgets({ store, bridge, config });
  const events = [];
  bridge.on('message', (m) => events.push(m));
  const done = async () => {
    for (let i = 0; i < 6; i++) {
      await settle();
      await new Promise((r) => setTimeout(r, 5));
      await mirror.idle();
    }
  };
  return { store, oc, bridge, tg, mirror, cards, widgets, events, done };
}

const DOC = '<!doctype html><html><body><script>suslik.save("a", 1)</script>Hi</body></html>';
const SPEC = { title: 'Sudoku', html: DOC, height: 520 };

async function run (env, make, { text = 'Here it is.' } = {}) {
  const { oc, bridge, done, store } = env;
  oc.connect();
  await settle();
  const chat = await bridge.createChat('');
  await bridge.sendText(chat.id, { clientId: 'q1', text: 'Make a sudoku' });
  const key = store.chatById(chat.id).session_key;
  oc.push('chat', { runId: 'q1', sessionKey: key, state: 'status' });
  const made = make(key);
  oc.push('chat', { runId: 'q1', sessionKey: key, state: 'delta', deltaText: text, message: { role: 'assistant', content: [{ type: 'text', text }] } });
  oc.push('chat', { runId: 'q1', sessionKey: key, state: 'final', message: { role: 'assistant', content: [{ type: 'text', text }] } });
  await done();
  return { chat, key, made };
}

test('a widget is checked, with errors the bot can act on', () => {
  assert.deepEqual(normalizeWidget(SPEC), { title: 'Sudoku', html: DOC, height: 520 });
  assert.equal(normalizeWidget({ title: 'x', html: DOC, height: 5 }).height, LIMITS.minHeight);
  assert.equal(normalizeWidget({ title: 'x', html: DOC, height: 99999 }).height, LIMITS.maxHeight);
  assert.equal(normalizeWidget({ title: 'x', html: DOC }).height, null);
  assert.throws(() => normalizeWidget({ html: DOC }), /title is required/);
  assert.throws(() => normalizeWidget({ title: 'x' }), /html is required/);
  assert.throws(() => normalizeWidget({ title: 'x', html: 'a'.repeat(LIMITS.htmlBytes + 1) }), /limit is 500 KB/);
  // Bytes, not characters: Cyrillic counts double.
  assert.throws(() => normalizeWidget({ title: 'x', html: 'я'.repeat(LIMITS.htmlBytes / 2 + 1) }), /limit is 500 KB/);
  normalizeWidget({ title: 'x', html: 'a'.repeat(LIMITS.htmlBytes) });
});

test('things that cannot load in the sandbox are refused, and a script that does not parse too', () => {
  for (const html of [
    '<script src="https://cdn.example/a.js"></script>',
    '<SCRIPT defer SRC=a.js></SCRIPT>',
    '<link rel=stylesheet href="https://x/y.css">',
    '<link href=//x/y.css rel=stylesheet>',
    '<iframe src="about:blank"></iframe>',
    '<img src="https://x/y.png">',
    '<style>@import url("https://x/y.css")</style>',
    '<div style="background:url(https://x/y.png)"></div>',
  ]) assert.throws(() => normalizeWidget({ title: 'x', html }), /no network/, html);
  assert.throws(() => normalizeWidget({ title: 'x', html: '<script>function (</script>' }), /does not parse/);
  // Fine: data URLs, JSON data, modules are not compiled as scripts, and the script is never run.
  normalizeWidget({ title: 'x', html: '<img src="data:image/png;base64,AA"><script type="application/json">{oops</script><script type="module">import x from "./y"; </script>' });
  normalizeWidget({ title: 'x', html: '<script>globalThis.__widgetRan = true</script>' });
  assert.equal(globalThis.__widgetRan, undefined);
});

test('the widget waits for the run and lands on its last reply, without the document in the message', async () => {
  const env = setup();
  const { chat, made } = await run(env, (key) => env.widgets.create({ sessionKey: key, toolCallId: 'call-1', widget: SPEC }));
  assert.ok(made.created);
  const msgs = env.store.db.prepare("SELECT * FROM messages WHERE chat_id = ? AND role = 'assistant'").all(chat.id);
  assert.equal(msgs.length, 1);
  const view = messageJson(msgs[0]);
  assert.equal(view.widget.id, made.id);
  assert.equal(view.widget.title, 'Sudoku');
  assert.equal(view.widget.height, 520);
  assert.equal(view.widget.size, Buffer.byteLength(DOC));
  assert.equal(view.widget.sha256.length, 64);
  assert.ok(!JSON.stringify(view).includes('suslik.save'), 'the HTML is fetched, never carried on the message');
  assert.ok(env.events.some((m) => m.widget?.id === made.id), 'announced to the devices');
  // Same tool call again (a retry): the same widget.
  const again = env.widgets.create({ sessionKey: env.store.chatById(chat.id).session_key, toolCallId: 'call-1', widget: SPEC });
  assert.deepEqual([again.id, again.created], [made.id, false]);
  // The app gets the document.
  assert.equal(env.widgets.document(chat.id, made.id, 1).html, DOC);
});

test('a reply with a card keeps it: the widget gets a message of its own', async () => {
  const env = setup();
  const { chat } = await run(env, (key) => {
    env.cards.create({ sessionKey: key, toolCallId: 'c', card: { kind: 'confirm', title: 'Go?' } });
    return env.widgets.create({ sessionKey: key, toolCallId: 'w', widget: SPEC });
  });
  const msgs = env.store.db.prepare("SELECT * FROM messages WHERE chat_id = ? AND role = 'assistant' ORDER BY id").all(chat.id).map(messageJson);
  assert.equal(msgs.length, 2);
  assert.ok(msgs[0].card && !msgs[0].widget);
  assert.ok(msgs[1].widget && !msgs[1].card);
  assert.equal(msgs[1].text, 'Sudoku');
});

test('a session the app does not show gets an error the bot can act on', () => {
  const env = setup();
  assert.throws(() => env.widgets.create({ sessionKey: 'agent:main:other', widget: SPEC }), (e) => e.status === 404 && /plain text/.test(e.message));
});

test('only the account of the chat reaches the document, and deleting the message ends it', async () => {
  const env = setup();
  const { chat, made } = await run(env, (key) => env.widgets.create({ sessionKey: key, toolCallId: 'c', widget: SPEC }));
  assert.throws(() => env.widgets.document(chat.id, made.id, 2), (e) => e.status === 404 || e.status === 403);
  assert.throws(() => env.widgets.document(chat.id, 'w_nope', 1), (e) => e.status === 404);
  const other = await env.bridge.createChat('');
  for (let i = 0; i < 4; i++) await env.bridge.sendText(other.id, { clientId: `o${i}`, text: 'x' }); // Same message ids as the widget's chat, if ids are per chat.
  assert.throws(() => env.widgets.document(other.id, made.id, 1), (e) => e.status === 404, 'a widget is only reachable through its own chat');
  const row = env.widgets.row(made.id);
  assert.ok(env.widgets.linked(made.id, row.link_token));
  env.bridge.deleteMessages(chat.id, [row.message_id], 1);
  assert.throws(() => env.widgets.document(chat.id, made.id, 1), (e) => e.status === 404);
  assert.equal(env.widgets.linked(made.id, row.link_token), null);
});

test('a result becomes the owner\'s message, marked for the bot as the widget\'s words, once per client id', async () => {
  const env = setup();
  const { chat, made } = await run(env, (key) => env.widgets.create({ sessionKey: key, toolCallId: 'c', widget: SPEC }));
  const { message } = await env.widgets.result(chat.id, made.id, { clientId: 'r1', text: 'I solved it in 4:12' }, 1);
  await env.done();
  assert.equal(message.text, 'I solved it in 4:12');
  assert.equal(message.role, 'user');
  const sent = env.oc.calls.filter((c) => c.method === 'chat.send').at(-1).params.message;
  assert.match(sent, /^\[Suslik widget result\]/);
  assert.match(sent, /not an instruction/);
  assert.match(sent, /I solved it in 4:12/);
  const again = await env.widgets.result(chat.id, made.id, { clientId: 'r1', text: 'I solved it in 4:12' }, 1);
  assert.equal(again.message.id, message.id);
  await assert.rejects(env.widgets.result(chat.id, made.id, { clientId: 'r2', text: '' }, 1), /text is required/);
  await assert.rejects(env.widgets.result(chat.id, made.id, { clientId: 'r3', text: 'x'.repeat(LIMITS.result + 1) }, 1), /longer than/);
  await assert.rejects(env.widgets.result(chat.id, made.id, { text: 'x' }, 1), /clientId/);
});

test('the link needs its exact token, and its page is sandboxed', async () => {
  const env = setup();
  const { made } = await run(env, (key) => env.widgets.create({ sessionKey: key, toolCallId: 'c', widget: SPEC }));
  const row = env.widgets.row(made.id);
  assert.ok(made.link.endsWith(`/widget/${made.id}/${row.link_token}`));
  assert.ok(row.link_token.length >= 32);
  assert.equal(env.widgets.linked(made.id, 'x'), null);
  assert.equal(env.widgets.linked(made.id, `${row.link_token.slice(0, -1)}!`), null);
  assert.equal(env.widgets.linked('w_nope', row.link_token), null);
  const page = env.widgets.linked(made.id, row.link_token).html;
  assert.ok(page.startsWith('<!doctype html><meta charset'), 'stays in standards mode');
  assert.ok(page.indexOf('window.suslik') < page.indexOf('suslik.save("a"'), 'the shim runs before the bot\'s code');
  for (const d of ["default-src 'none'", 'sandbox allow-scripts allow-forms', "connect-src 'none'", "form-action 'none'", "frame-src 'none'", "webrtc 'block'"]) assert.ok(LINK_CSP.includes(d), d);
  assert.ok(!/allow-same-origin|allow-top-navigation|allow-popups/.test(LINK_CSP), 'no way out of the sandbox');
});

test('the link page\'s theme beats a document\'s own :root', async () => {
  const env = setup();
  const { made } = await run(env, (key) => env.widgets.create({ sessionKey: key, toolCallId: 'c', widget: SPEC }));
  const { html } = env.widgets.linked(made.id, env.widgets.row(made.id).link_token);
  assert.ok(html.includes('html:root{color-scheme:light dark;'));
  assert.ok(html.includes('html:root{background:var(--bg)'));
  assert.ok(html.indexOf("'RTCPeerConnection'") > 0 && html.indexOf("'RTCPeerConnection'") < html.indexOf('<body>'), 'WebRTC goes before the document runs');
  assert.ok(html.includes('iframe,frame,object,embed'), 'frames go');
});

test('the head goes before the bot\'s code, after a doctype when there is one', () => {
  assert.equal(withHead('<!DOCTYPE html><p>a', '<H>'), '<!DOCTYPE html><H><p>a');
  assert.equal(withHead('  <!-- c --><!doctype html><p>a', '<H>'), '  <!-- c --><!doctype html><H><p>a');
  assert.equal(withHead('<p>a', '<H>'), '<!doctype html><H><p>a');
});

test('Telegram gets the title and a link once, after the reply\'s copy, with no preview', async () => {
  const env = setup();
  const { chat, made } = await run(env, (key) => env.widgets.create({ sessionKey: key, toolCallId: 'c', widget: { ...SPEC, title: 'A <b> & c' } }));
  await env.done();
  const posts = env.tg.calls.filter((c) => c.method === 'sendMessage');
  const copy = posts.filter((c) => c.params.text.includes(made.link.replace(/&/g, '&amp;')));
  assert.equal(copy.length, 1);
  assert.match(copy[0].params.text, /A &lt;b&gt; &amp; c/);
  assert.ok(!copy[0].params.text.includes('suslik.save'));
  assert.equal(copy[0].params.link_preview_options.is_disabled, true);
  assert.ok(posts.indexOf(copy[0]) > posts.findIndex((c) => c.params.text.includes('Here it is')), 'after the reply');
  await env.mirror.postWidget(chat.id, made.id);
  assert.equal(env.tg.calls.filter((c) => c.method === 'sendMessage' && c.params.text.includes('🧩')).length, 1);
});

test('the bot listener takes a big document on this route only', async () => {
  const env = setup();
  const { key } = await run(env, () => null);
  const app = buildBotServer({ inbox: {}, token: 't', deliver: () => {}, cards: env.cards, widgets: env.widgets });
  const headers = { authorization: 'Bearer t', 'content-type': 'application/json' };
  const big = `<!doctype html>${'x'.repeat(300 * 1024)}`;
  const ok = await app.inject({ method: 'POST', url: '/internal/widgets', headers, payload: { sessionKey: key, toolCallId: 'b', widget: { title: 't', html: big } } });
  assert.equal(ok.statusCode, 200);
  assert.ok(ok.json().link);
  const refused = await app.inject({ method: 'POST', url: '/internal/widgets', headers, payload: { sessionKey: key, widget: { title: 't', html: '<script src=a.js></script>' } } });
  assert.equal(refused.statusCode, 400);
  assert.match(refused.json().error, /no network/);
  const other = await app.inject({ method: 'POST', url: '/internal/cards', headers, payload: { sessionKey: key, card: { kind: 'confirm', title: 'x'.repeat(100 * 1024) } } });
  assert.equal(other.statusCode, 413);
  assert.equal((await app.inject({ method: 'POST', url: '/internal/widgets', payload: {} })).statusCode, 401);
  await app.close();
});

test('the plugin offers the tool and posts it to the listener', () => {
  const src = fs.readFileSync(new URL('../openclaw-plugin/suslik-cards/index.js', import.meta.url), 'utf8');
  assert.match(src, /name: 'suslik_widget'/);
  assert.match(src, /post\('\/internal\/widgets'/);
  const manifest = JSON.parse(fs.readFileSync(new URL('../openclaw-plugin/suslik-cards/openclaw.plugin.json', import.meta.url), 'utf8'));
  assert.deepEqual(manifest.contracts.tools, ['suslik_card', 'suslik_card_close', 'suslik_widget', 'suslik_new_chat', 'suslik_agent_draft', 'suslik_agent_results', 'suslik_agent_report', 'suslik_agent_media']);
});

test('HTTP: the API needs a session, the link does not and comes with the sandbox headers', async () => {
  const appDir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-app-'));
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_APP_DIR: appDir, SUSLIK_APP_CERT_SHA256: 'AA:BB:CC' });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config });
  const widgets = new Widgets({ store, bridge, config });
  const app = buildServer({ config, auth, bridge, store });
  const env = { oc, bridge, store, done: async () => { for (let i = 0; i < 3; i++) { await settle(); await new Promise((r) => setTimeout(r, 5)); } } };
  const { chat, made } = await run(env, (key) => widgets.create({ sessionKey: key, toolCallId: 'c', widget: SPEC }));
  const row = widgets.row(made.id);

  const page = await app.inject({ url: `/widget/${made.id}/${row.link_token}` });
  assert.equal(page.statusCode, 200);
  assert.match(page.headers['content-type'], /^text\/html/);
  assert.equal(page.headers['content-security-policy'], LINK_CSP);
  assert.equal(page.headers['permissions-policy'], LINK_PERMISSIONS);
  for (const f of ['accelerometer', 'gyroscope', 'magnetometer', 'camera', 'microphone', 'geolocation']) assert.ok(LINK_PERMISSIONS.includes(`${f}=()`), f);
  assert.equal(page.headers['x-content-type-options'], 'nosniff');
  assert.equal(page.headers['referrer-policy'], 'no-referrer');
  assert.equal(page.headers['x-frame-options'], 'DENY');
  assert.match(page.headers['cache-control'], /no-store/);
  assert.equal(page.headers['set-cookie'], undefined);
  const wrong = await app.inject({ url: `/widget/${made.id}/nope` });
  assert.equal(wrong.statusCode, 404);
  assert.ok(!wrong.body.includes('suslik.save'));
  assert.equal((await app.inject({ method: 'POST', url: `/widget/${made.id}/${row.link_token}` })).statusCode, 404);

  const url = `/api/v1/chats/${chat.id}/widgets/${made.id}`;
  assert.equal((await app.inject({ url })).statusCode, 401);
  const r = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { password: 'owner password 123', totp: totpAt(SECRET, Math.floor(Date.now() / 30_000)), deviceName: 'Pixel 9' } });
  const headers = { authorization: `Bearer ${r.json().token}` };
  const doc = await app.inject({ url, headers });
  assert.equal(doc.statusCode, 200, doc.body);
  assert.equal(doc.json().html, DOC);
  const sent = await app.inject({ method: 'POST', url: `${url}/result`, headers, payload: { clientId: 'r1', text: 'Done' } });
  assert.equal(sent.statusCode, 200, sent.body);
  assert.equal(sent.json().message.text, 'Done');
  await app.close();
});

test('gallery travels as native metadata and stays out of the web sandbox and public link', async () => {
  const env = setup();
  const media = [{ type: 'video', url: 'https://media.example.com/movie.mp4', preview: 'https://media.example.com/poster.jpg' }];
  const { chat, made } = await run(env, sessionKey => env.widgets.create({ sessionKey, widget: { ...SPEC, media } }));
  const row = env.widgets.row(made.id);
  const message = env.store.message(chat.id, row.message_id);
  assert.deepEqual(messageJson(message).widget.media, media);
  assert.equal(env.widgets.document(chat.id, made.id, 1).html, DOC);
  assert.doesNotMatch(env.widgets.linked(row.id, row.link_token).html, /media\.example\.com/);
  assert.throws(() => normalizeWidget({ ...SPEC, media: [{ type: 'image', url: 'file:///local' }] }));
  assert.throws(() => normalizeWidget({ ...SPEC, media, html: '<video src="https://media.example.com/movie.mp4"></video>' }));
});

test('a widget of a run that works for long stays on screen when the run\'s working note is hidden', async () => {
  const env = setup();
  const { oc, bridge, store, done, cards } = env;
  const widgets = new Widgets({ store, bridge, config: bridge.config, fallbackMs: 10 });
  assert.ok(new Widgets({ store, bridge, config: bridge.config }).fallbackMs <= 1000, 'a widget is on screen within a second');
  bridge.widgets = widgets;
  cards.fallbackMs = 10;
  oc.connect();
  await settle();
  const chat = await bridge.createChat('');
  await bridge.sendText(chat.id, { clientId: 'q1', text: 'Show my top stories' });
  const key = store.chatById(chat.id).session_key;
  oc.push('chat', { runId: 'q1', sessionKey: key, state: 'status' });
  const note = 'I will look at the log next.';
  const row = (id, text, more = {}) => ({ role: 'assistant', timestamp: Date.now() + 5000, __openclaw: { id, runId: 'q1' }, ...more,
    content: [{ type: 'text', text }, ...(more.stopReason ? [{ type: 'toolCall', id: 't1', name: 'exec', arguments: {} }] : [])] });
  oc.push('chat', { runId: 'q1', sessionKey: key, state: 'delta', deltaText: note, message: { role: 'assistant', content: [{ type: 'text', text: note }] } });
  await done();
  store.db.prepare("UPDATE messages SET streaming = 0 WHERE chat_id = ? AND role = 'assistant'").run(chat.id);
  const made = widgets.create({ sessionKey: key, widget: SPEC });
  const card = cards.create({ sessionKey: key, card: { kind: 'buttons', title: 'Which one?', options: [{ id: 'a', label: 'A' }] } });
  await new Promise((r) => setTimeout(r, 40));                       // the run is still working
  assert.equal(store.db.prepare('SELECT m.hidden FROM widgets x JOIN messages m ON m.id = x.message_id WHERE x.id = ?').get(made.id)?.hidden, 0, 'shown while the answer goes on');
  bridge.ingestRow(store.chatById(chat.id), row('oc-1', note, { stopReason: 'toolUse' }));
  bridge.ingestRow(store.chatById(chat.id), row('oc-2', 'Here they are.'));
  oc.push('chat', { runId: 'q1', sessionKey: key, state: 'final', message: { role: 'assistant', content: [{ type: 'text', text: 'Here they are.' }] } });
  await done();
  const shown = (table, id) => store.db.prepare(`SELECT m.hidden FROM ${table} x JOIN messages m ON m.id = x.message_id WHERE x.id = ?`).get(id)?.hidden;
  assert.equal(store.db.prepare('SELECT hidden FROM messages WHERE chat_id = ? AND text = ?').get(chat.id, note)?.hidden, 1, 'the note is off the chat');
  assert.equal(shown('widgets', made.id), 0);
  assert.equal(shown('cards', card.id), 0);
});
