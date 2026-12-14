// SPDX-License-Identifier: AGPL-3.0-only

// The owner's Mac's local tools as one MCP server for the bot (src/mac-tools.js; research local-mcp.md): the Mac
// announces its tools on its live socket, the bot lists and calls them over MCP, each call is claimed by the plugin's
// hook first (owner sessions only) and forwarded to the Mac with a timeout; what ran is shown under the reply.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import http from 'node:http';
import WebSocket from 'ws';
import { openDb, Store, messageJson } from '../src/db.js';
import { Auth } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { buildServer, buildBotServer, MAC_MCP_PATH } from '../src/server.js';
import { MacTools, toolName, canonical, summarize, MAX_NAME, slug } from '../src/mac-tools.js';
import { guards } from './mac-tools-guards.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw } from './fake-openclaw.js';
import { until } from './wait.js';

const BOT = 'b'.repeat(64);
const MAC = 'm'.repeat(64);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function setup (t, opts = {}) {
  const appDir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-mactools-'));
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_APP_DIR: appDir });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config });
  const logs = [];
  // A call the Mac answers must not time out because a loaded CI box stalled: 10 s. The tests about a timeout, the
  // grace or the fallback set the one they wait out, and wait for its effect rather than sleeping past it.
  const macTools = new MacTools({ store, bridge, log: (l) => logs.push(l), callTimeoutMs: 10_000, graceMs: 300, waitOnlineMs: 250, fallbackMs: 200, ...opts });
  const app = buildServer({ config, auth, bridge, store, macTools, heartbeatMs: 0 });
  const bot = buildBotServer({ inbox: null, token: BOT, deliver: () => {}, bridge, macTools, macToolsToken: MAC });
  oc.connect();
  await app.listen({ port: 0, host: '127.0.0.1' });
  await bot.listen({ port: 0, host: '127.0.0.1' });
  const sockets = [];
  const streams = [];
  t.after(async () => { for (const ws of sockets) ws.terminate(); for (const s of streams) s.destroy(); await app.close(); await bot.close(); });
  const appPort = app.server.address().port;
  const botPort = bot.server.address().port;

  /** A signed-in device's live socket; `answer` plays the Mac's side of a call. */
  const device = async (name, { userId = 1 } = {}) => {
    const { token } = auth.issueToken(name, userId);
    const ws = new WebSocket(`ws://127.0.0.1:${appPort}/api/v1/events`, { headers: { authorization: `Bearer ${token}` } });
    sockets.push(ws);
    const got = [];
    ws.on('message', (d) => got.push(JSON.parse(d)));
    await new Promise((resolve, reject) => { ws.once('open', resolve); ws.once('error', reject); });
    return {
      ws, got,
      send: (m) => ws.send(JSON.stringify(m)),
      calls: () => got.filter((m) => m.type === 'mcp.call'),
    };
  };
  const rpc = async (method, params = {}, { token = MAC, id = 1 } = {}) => {
    const r = await fetch(`http://127.0.0.1:${botPort}${MAC_MCP_PATH}`, {
      method: 'POST', headers: { authorization: `Bearer ${token}`, 'content-type': 'application/json', accept: 'application/json, text/event-stream' },
      body: JSON.stringify({ jsonrpc: '2.0', id, method, params }),
    });
    return { status: r.status, body: r.status === 200 ? await r.json() : null, headers: r.headers };
  };
  const claim = async (body, token = BOT) => {
    const r = await fetch(`http://127.0.0.1:${botPort}/internal/mac-tools/claim`, { method: 'POST', headers: { authorization: `Bearer ${token}`, 'content-type': 'application/json' }, body: JSON.stringify(body) });
    return { status: r.status, body: await r.json() };
  };
  /** The bot's event stream: every notification it gets. */
  const events = () => new Promise((resolve) => {
    const got = [];
    const req = http.get({ host: '127.0.0.1', port: botPort, path: MAC_MCP_PATH, headers: { authorization: `Bearer ${MAC}`, accept: 'text/event-stream' } }, (res) => {
      res.setEncoding('utf8');
      res.on('data', (c) => { for (const m of c.matchAll(/data: (.*)\n/g)) got.push(JSON.parse(m[1])); });
      resolve({ got, status: res.statusCode });
    });
    streams.push(req);
  });
  return { store, bridge, macTools, auth, device, rpc, claim, events, logs, botPort };
}

const FIREFOX = {
  id: 'firefox', name: 'Firefox',
  tools: [
    { name: 'navigate_page', description: 'Navigate to a URL', inputSchema: { type: 'object', properties: { url: { type: 'string' } }, required: ['url'] } },
    { name: 'list_pages', description: 'List tabs', inputSchema: { type: 'object', properties: {} }, annotations: { readOnlyHint: true } },
  ],
};

async function announced (s, mac, servers = [FIREFOX]) {
  mac.send({ type: 'mcp.tools', servers });
  await until(() => !s.macTools.list().length === !servers.length, { what: 'the announced tools to be listed' });
}

/** An owner chat whose bot session the hook claims calls for. */
function ownerChat (s, key = 'agent:main:suslik:test-1') {
  return s.store.createChat({ sessionKey: key, title: 'Firefox check', userId: 1 });
}

// ── names ───────────────────────────────────────────────────────────────────────────────────────────────────────

test('tools are namespaced mac_<server>__<tool>, only safe characters, never longer than the bot allows', () => {
  assert.equal(toolName('firefox', 'navigate_page'), 'mac_firefox__navigate_page');
  assert.equal(toolName('My Server!', 'do.thing'), 'mac_my_server__do_thing');
  assert.equal(slug(''), 'server');
  const long = toolName('a-very-long-server-name-indeed', 'and_a_tool_name_that_goes_on_and_on_and_on_forever');
  assert.ok(long.length <= MAX_NAME, `${long.length}`);
  assert.equal(`suslik-mac__${long}`.length <= 64, true);
  assert.notEqual(long, toolName('a-very-long-server-name-indeed', 'and_a_tool_name_that_goes_on_and_on_and_on_forever_2'), 'two long names stay apart');
  assert.match(long, /^[a-z0-9_-]+$/i);
});

test('canonical JSON sorts keys at every depth; summaries are one short line', () => {
  assert.equal(canonical({ b: 1, a: { d: [1, { z: 1, y: 2 }], c: null } }), canonical({ a: { c: null, d: [1, { y: 2, z: 1 }] }, b: 1 }));
  assert.equal(summarize({ content: [{ type: 'text', text: '\n\nTitle: Example Domain\nmore' }] }), 'Title: Example Domain');
  assert.equal(summarize({ content: [{ type: 'image', data: 'x', mimeType: 'image/png' }] }), 'Picture');
  assert.equal(summarize({}, 'x'.repeat(400)).length, 160);
});

// ── listing ─────────────────────────────────────────────────────────────────────────────────────────────────────

test('the owner\'s Mac announces its tools: the bot lists them namespaced and hears list_changed', async (t) => {
  const s = await setup(t);
  const init = await s.rpc('initialize', { protocolVersion: '2025-06-18', capabilities: {}, clientInfo: { name: 'openclaw', version: '1' } });
  assert.equal(init.status, 200);
  assert.equal(init.body.result.capabilities.tools.listChanged, true);
  assert.ok(init.headers.get('mcp-session-id'));
  assert.deepEqual((await s.rpc('tools/list')).body.result.tools, []);
  const ev = await s.events();
  assert.equal(ev.status, 200);
  const mac = await s.device('MacBook');
  assert.equal(mac.got[0]?.type, 'hello');
  assert.ok(mac.got.some((m) => m.type === 'mcp.hello'), 'the owner\'s Mac is told the server takes tools');
  await announced(s, mac);
  const tools = (await s.rpc('tools/list')).body.result.tools;
  assert.deepEqual(tools.map((x) => x.name), ['mac_firefox__navigate_page', 'mac_firefox__list_pages']);
  assert.match(tools[0].description, /owner's Mac \(Firefox\): Navigate/);
  assert.deepEqual(tools[1].annotations, { readOnlyHint: true });
  await until(() => ev.got.some((m) => m.method === 'notifications/tools/list_changed'), { what: `list_changed (got ${JSON.stringify(ev.got)})` });
});

test('a device of another account is never listened to: its tools are not offered', async (t) => {
  const s = await setup(t);
  const { id } = s.auth.createTestUser('guest');
  const other = await s.device('Guest Mac', { userId: id });
  assert.ok(!other.got.some((m) => m.type === 'mcp.hello'));
  other.send({ type: 'mcp.tools', servers: [FIREFOX] });
  await sleep(100);
  assert.deepEqual((await s.rpc('tools/list')).body.result.tools, []);
});

test('the endpoint needs its own token: the bot token and no token are refused', async (t) => {
  const s = await setup(t);
  assert.equal((await s.rpc('tools/list', {}, { token: BOT })).status, 401);
  assert.equal((await s.rpc('tools/list', {}, { token: '' })).status, 401);
  assert.equal((await s.claim({ sessionKey: 'x' }, MAC)).status, 401, 'claims take the bot token');
});

test('a Mac that drops keeps its tools for the grace period, then they go with list_changed', async (t) => {
  // A grace long enough that a stalled CI box still asks within it; its end is waited for, not slept past.
  const s = await setup(t, { graceMs: 2000 });
  const ev = await s.events();
  const mac = await s.device('MacBook');
  await announced(s, mac);
  // The announce's own list_changed first (it comes over the stream after the list has the tools), then a clean slate.
  await until(() => ev.got.some((m) => m.method === 'notifications/tools/list_changed'), { what: "the announce's list_changed" });
  ev.got.length = 0;
  mac.ws.close();
  await until(() => !s.macTools.online, { what: 'the gateway to see the Mac drop' });
  assert.equal((await s.rpc('tools/list')).body.result.tools.length, 2, 'still listed during the grace');
  assert.ok(!ev.got.some((m) => m.method === 'notifications/tools/list_changed'), 'a drop within the grace is not a change');
  await until(async () => (await s.rpc('tools/list')).body.result.tools.length === 0, { what: 'the tools to go after the grace' });
  await until(() => ev.got.some((m) => m.method === 'notifications/tools/list_changed'), { what: 'list_changed after the grace' });
});

for (const [name, guard] of Object.entries(guards)) test(name, () => guard({ MacTools }));

test('the Mac turning its tools off (kill switch: an empty list) takes them away at once', async (t) => {
  const s = await setup(t);
  const mac = await s.device('MacBook');
  await announced(s, mac);
  await announced(s, mac, []);
  assert.equal((await s.rpc('tools/list')).body.result.tools.length, 0);
});

// ── calls ───────────────────────────────────────────────────────────────────────────────────────────────────────

test('an owner chat\'s call goes to the Mac and its answer (text and picture) comes back', async (t) => {
  const s = await setup(t);
  const chat = ownerChat(s);
  const mac = await s.device('MacBook');
  await announced(s, mac);
  mac.ws.on('message', (d) => {
    const m = JSON.parse(d);
    if (m.type !== 'mcp.call') return;
    mac.send({ type: 'mcp.result', callId: m.callId, content: [{ type: 'text', text: 'Navigated. Title: Example Domain' }, { type: 'image', data: 'iVBORw0KGgo=', mimeType: 'image/png' }], summary: 'example.com — Example Domain' });
  });
  const args = { url: 'https://example.com' };
  assert.deepEqual((await s.claim({ sessionKey: chat.session_key, toolName: 'suslik-mac__mac_firefox__navigate_page', params: args, runId: 'run-1' })).body, { ok: true });
  const r = await s.rpc('tools/call', { name: 'mac_firefox__navigate_page', arguments: args });
  assert.equal(r.body.result.isError, false);
  assert.deepEqual(r.body.result.content, [{ type: 'text', text: 'Navigated. Title: Example Domain' }, { type: 'image', data: 'iVBORw0KGgo=', mimeType: 'image/png' }]);
  assert.equal(r.body.result.summary, undefined, 'the card summary is not part of the bot\'s result');
  const call = mac.calls()[0];
  assert.deepEqual({ server: call.server, tool: call.tool, arguments: call.arguments, chat: call.chat }, { server: 'firefox', tool: 'navigate_page', arguments: args, chat: { id: chat.id, title: 'Firefox check' } });
});

test('a call nobody claimed is refused and never reaches the Mac', async (t) => {
  const s = await setup(t);
  const mac = await s.device('MacBook');
  await announced(s, mac);
  const r = await s.rpc('tools/call', { name: 'mac_firefox__list_pages', arguments: {} });
  assert.equal(r.body.result.isError, true);
  assert.match(r.body.result.content[0].text, /only for the owner's own chats/);
  await sleep(50);
  assert.equal(mac.calls().length, 0);
});

test('a non-owner\'s chat cannot claim: the hook is told to block, and nothing reaches the Mac', async (t) => {
  const s = await setup(t);
  const { id } = s.auth.createTestUser('guest');
  const theirs = s.store.createChat({ sessionKey: 'agent:main:suslik:guest-1', title: 'Guest chat', userId: id });
  const mac = await s.device('MacBook');
  await announced(s, mac);
  const c = await s.claim({ sessionKey: theirs.session_key, toolName: 'suslik-mac__mac_firefox__list_pages', params: {}, requester: { senderIsOwner: true } });
  assert.equal(c.body.ok, false, 'a guest chat stays a guest chat whatever the requester says');
  const r = await s.rpc('tools/call', { name: 'mac_firefox__list_pages', arguments: {} });
  assert.equal(r.body.result.isError, true);
  await sleep(50);
  assert.equal(mac.calls().length, 0);
});

test('sessions outside Suslik: only a requester that is the owner may claim', async (t) => {
  const s = await setup(t);
  assert.equal((await s.claim({ sessionKey: 'agent:main:telegram:group:-100', toolName: 'suslik-mac__mac_firefox__list_pages', params: {}, requester: { channel: 'telegram', senderIsOwner: false } })).body.ok, false);
  assert.equal((await s.claim({ sessionKey: 'agent:main:cron:x', toolName: 'suslik-mac__mac_firefox__list_pages', params: {} })).body.ok, false, 'no requester: not proven, refused');
  assert.equal((await s.claim({ sessionKey: 'agent:main:main', toolName: 'suslik-mac__mac_firefox__list_pages', params: {}, requester: { channel: 'telegram', senderIsOwner: true } })).body.ok, true);
});

test('a claim lets exactly one call through', async (t) => {
  const s = await setup(t);
  const chat = ownerChat(s);
  const mac = await s.device('MacBook');
  await announced(s, mac);
  mac.ws.on('message', (d) => { const m = JSON.parse(d); if (m.type === 'mcp.call') mac.send({ type: 'mcp.result', callId: m.callId, content: [{ type: 'text', text: 'tabs' }] }); });
  await s.claim({ sessionKey: chat.session_key, toolName: 'suslik-mac__mac_firefox__list_pages', params: {} });
  assert.equal((await s.rpc('tools/call', { name: 'mac_firefox__list_pages', arguments: {} })).body.result.isError, false);
  assert.equal((await s.rpc('tools/call', { name: 'mac_firefox__list_pages', arguments: {} })).body.result.isError, true, 'the second call has no claim');
});

test('a Mac that does not answer: the call ends with a timeout error and the Mac is told to cancel', async (t) => {
  const s = await setup(t, { callTimeoutMs: 400 });
  const chat = ownerChat(s);
  const mac = await s.device('MacBook');
  await announced(s, mac);
  await s.claim({ sessionKey: chat.session_key, toolName: 'suslik-mac__mac_firefox__list_pages', params: {} });
  const t0 = Date.now();
  const r = await s.rpc('tools/call', { name: 'mac_firefox__list_pages', arguments: {} });
  assert.equal(r.body.result.isError, true);
  assert.match(r.body.result.content[0].text, /did not answer within/);
  assert.ok(Date.now() - t0 >= 380, 'waited for the timeout');
  await until(() => mac.got.some((m) => m.type === 'mcp.cancel' && m.callId === mac.calls()[0].callId), { what: 'the Mac to be told to cancel' });
});

test('no Mac online: a clear "your Mac is offline" error', async (t) => {
  const s = await setup(t);
  const chat = ownerChat(s);
  await s.claim({ sessionKey: chat.session_key, toolName: 'suslik-mac__mac_firefox__list_pages', params: {} });
  const r = await s.rpc('tools/call', { name: 'mac_firefox__list_pages', arguments: {} });
  assert.equal(r.body.result.isError, true);
  assert.match(r.body.result.content[0].text, /Your Mac is offline/);
});

test('a call during a drop waits for the Mac to come back and goes to the new socket', async (t) => {
  const s = await setup(t, { waitOnlineMs: 10_000, graceMs: 20_000 });
  const chat = ownerChat(s);
  const first = await s.device('MacBook');
  await announced(s, first);
  first.ws.close();
  await until(() => !s.macTools.online, { what: 'the gateway to see the Mac drop' });
  await s.claim({ sessionKey: chat.session_key, toolName: 'suslik-mac__mac_firefox__list_pages', params: {} });
  const pending = s.rpc('tools/call', { name: 'mac_firefox__list_pages', arguments: {} });
  await sleep(100);
  const again = await s.device('MacBook');
  again.ws.on('message', (d) => { const m = JSON.parse(d); if (m.type === 'mcp.call') again.send({ type: 'mcp.result', callId: m.callId, content: [{ type: 'text', text: 'back' }] }); });
  await announced(s, again);
  const r = await pending;
  assert.equal(r.body.result.content[0].text, 'back');
});

test('a result from another socket for someone else\'s call is ignored', async (t) => {
  const s = await setup(t, { callTimeoutMs: 300 });
  const chat = ownerChat(s);
  const mac = await s.device('MacBook');
  const other = await s.device('Other Mac');
  await announced(s, mac);
  mac.ws.on('message', (d) => { const m = JSON.parse(d); if (m.type === 'mcp.call') other.send({ type: 'mcp.result', callId: m.callId, content: [{ type: 'text', text: 'spoofed' }] }); });
  await s.claim({ sessionKey: chat.session_key, toolName: 'suslik-mac__mac_firefox__list_pages', params: {} });
  const r = await s.rpc('tools/call', { name: 'mac_firefox__list_pages', arguments: {} });
  assert.equal(r.body.result.isError, true, 'only the socket the call went to can answer it');
});

// ── what ran, in the chat ───────────────────────────────────────────────────────────────────────────────────────

test('what ran is attached under the run\'s last reply as localTools when the run ends', async (t) => {
  const s = await setup(t, { fallbackMs: 5000 });
  const chat = ownerChat(s);
  const mac = await s.device('MacBook');
  await announced(s, mac);
  mac.ws.on('message', (d) => { const m = JSON.parse(d); if (m.type === 'mcp.call') mac.send({ type: 'mcp.result', callId: m.callId, content: [{ type: 'text', text: 'ok' }], summary: 'example.com — Example Domain' }); });
  await s.claim({ sessionKey: chat.session_key, toolName: 'suslik-mac__mac_firefox__navigate_page', params: { url: 'https://example.com' }, runId: 'run-7' });
  await s.rpc('tools/call', { name: 'mac_firefox__navigate_page', arguments: { url: 'https://example.com' } });
  const reply = s.store.addMessage(chat.id, { role: 'assistant', text: 'The title is Example Domain.', runId: 'run-7' });
  s.macTools.attachPending(chat.id, 'run-7');
  const m = messageJson(s.store.message(chat.id, reply.id));
  assert.deepEqual(m.localTools.map(({ ms, ...x }) => x), [{ server: 'Firefox', tool: 'navigate_page', summary: 'example.com — Example Domain', ok: true }]);
  await until(() => mac.got.some((e) => e.type === 'message' && e.message.id === reply.id && e.message.localTools?.length === 1), { what: 'every device to hear the updated reply' });
});

test('a call refused on the Mac (Local tools off) shows as failed; a run that wrote nothing gets a short message of its own', async (t) => {
  const s = await setup(t, { fallbackMs: 100 });
  const chat = ownerChat(s);
  const mac = await s.device('MacBook');
  await announced(s, mac);
  mac.ws.on('message', (d) => { const m = JSON.parse(d); if (m.type === 'mcp.call') mac.send({ type: 'mcp.result', callId: m.callId, content: [{ type: 'text', text: 'Local tools are off on the owner\'s Mac.' }], isError: true, summary: 'Local tools are off' }); });
  await s.claim({ sessionKey: chat.session_key, toolName: 'suslik-mac__mac_firefox__navigate_page', params: { url: 'https://example.com' }, runId: 'run-9' });
  const r = await s.rpc('tools/call', { name: 'mac_firefox__navigate_page', arguments: { url: 'https://example.com' } });
  assert.equal(r.body.result.isError, true);
  const shown = await until(() => s.store.messagesAfter(chat.id, 0, 10).map(messageJson).find((m) => m.localTools), { what: 'the calls attached after the fallback' });
  assert.equal(shown.localTools[0].ok, false);
  assert.equal(shown.localTools[0].summary, 'Local tools are off');
});

// ── the plugin's hook (openclaw-plugin/suslik-cards) ───────────────────────────────────────────────────────────

/** The plugin loaded with a stand-in for OpenClaw's SDK, pointed at this test's bot listener. */
async function loadPlugin (botPort) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-plugin-'));
  const sdk = path.join(dir, 'node_modules', 'openclaw');
  fs.mkdirSync(sdk, { recursive: true });
  fs.writeFileSync(path.join(sdk, 'package.json'), JSON.stringify({ name: 'openclaw', type: 'module', exports: { './plugin-sdk/plugin-entry': './plugin-entry.js' } }));
  fs.writeFileSync(path.join(sdk, 'plugin-entry.js'), 'export const definePluginEntry = (e) => e;\n');
  fs.copyFileSync(new URL('../openclaw-plugin/suslik-cards/index.js', import.meta.url), path.join(dir, 'index.js'));
  fs.writeFileSync(path.join(dir, 'package.json'), JSON.stringify({ type: 'module' }));
  const tokenFile = path.join(dir, 'token');
  fs.writeFileSync(tokenFile, BOT);
  process.env.SUSLIK_CARDS_URL = `http://127.0.0.1:${botPort}`;
  process.env.SUSLIK_NOTIFY_TOKEN_FILE = tokenFile;
  const entry = (await import(path.join(dir, 'index.js'))).default;
  const hooks = [];
  entry.register({ registerTool () {}, registerInteractiveHandler () {}, on (name, fn, opts) { hooks.push({ name, fn, opts }); } });
  const hook = hooks.find((h) => h.name === 'before_tool_call');
  assert.ok(hook, 'the plugin registers before_tool_call');
  assert.equal(hook.opts?.matcher, undefined, 'MCP tools have no canonical id: the hook sees every tool and picks ours by name');
  return hook.fn;
}

test('the plugin\'s hook: owner chats pass, other accounts\' chats and unproven sessions are blocked, other tools untouched', async (t) => {
  const s = await setup(t);
  const chat = ownerChat(s);
  const { id } = s.auth.createTestUser('guest');
  const theirs = s.store.createChat({ sessionKey: 'agent:main:suslik:guest-2', title: 'Guest', userId: id });
  const hook = await loadPlugin(s.botPort);
  const name = 'suslik-mac__mac_firefox__list_pages';
  assert.equal(await hook({ toolName: name, params: {} }, { sessionKey: chat.session_key }), undefined, 'owner chat: no decision, the call goes on');
  const blocked = await hook({ toolName: name, params: {} }, { sessionKey: theirs.session_key, requester: { channel: 'suslik', senderIsOwner: true } });
  assert.equal(blocked?.block, true);
  assert.match(blocked.blockReason, /only for the owner's own chats/);
  assert.equal((await hook({ toolName: name, params: {} }, { sessionKey: 'agent:main:cron:nightly' }))?.block, true, 'no requester: blocked');
  assert.equal(await hook({ toolName: 'exec', params: { command: 'ls' } }, { sessionKey: theirs.session_key }), undefined, 'other tools are not this hook\'s business');
  // The claim it made lets the owner chat's call through, once.
  const mac = await s.device('MacBook');
  await announced(s, mac);
  mac.ws.on('message', (d) => { const m = JSON.parse(d); if (m.type === 'mcp.call') mac.send({ type: 'mcp.result', callId: m.callId, content: [{ type: 'text', text: 'tabs' }] }); });
  assert.equal((await s.rpc('tools/call', { name: 'mac_firefox__list_pages', arguments: {} })).body.result.isError, false);
});

test('the plugin\'s hook fails closed: the gateway unreachable blocks the Mac tools', async (t) => {
  const s = await setup(t);
  const hook = await loadPlugin(1); // nothing listens on port 1
  const r = await hook({ toolName: 'suslik-mac__mac_firefox__list_pages', params: {} }, { sessionKey: 'agent:main:main', requester: { senderIsOwner: true } });
  assert.equal(r?.block, true);
  assert.match(r.blockReason, /unreachable/);
  void s;
});

test('arguments that match no claim are refused when more than one claim for the tool is open', async (t) => {
  const s = await setup(t);
  const chat = ownerChat(s);
  const mac = await s.device('MacBook');
  await announced(s, mac);
  await s.claim({ sessionKey: chat.session_key, toolName: 'suslik-mac__mac_firefox__navigate_page', params: { url: 'https://a.example' } });
  await s.claim({ sessionKey: chat.session_key, toolName: 'suslik-mac__mac_firefox__navigate_page', params: { url: 'https://b.example' } });
  const r = await s.rpc('tools/call', { name: 'mac_firefox__navigate_page', arguments: { url: 'https://evil.example' } });
  assert.equal(r.body.result.isError, true);
  await sleep(50);
  assert.equal(mac.calls().length, 0);
});

test('a run id the chat never saw: after the fallback the calls go under the newest reply, no extra message', async (t) => {
  const s = await setup(t, { fallbackMs: 100 });
  const chat = ownerChat(s);
  const mac = await s.device('MacBook');
  await announced(s, mac);
  mac.ws.on('message', (d) => { const m = JSON.parse(d); if (m.type === 'mcp.call') mac.send({ type: 'mcp.result', callId: m.callId, content: [{ type: 'text', text: 'tabs' }] }); });
  await s.claim({ sessionKey: chat.session_key, toolName: 'suslik-mac__mac_firefox__list_pages', params: {}, runId: 'hook-run' });
  await s.rpc('tools/call', { name: 'mac_firefox__list_pages', arguments: {} });
  const reply = s.store.addMessage(chat.id, { role: 'assistant', text: 'Two tabs.', runId: 'chat-run' });
  await until(() => s.store.messagesAfter(chat.id, 0, 10).map(messageJson).some((m) => m.localTools), { what: 'the calls attached after the fallback' });
  const msgs = s.store.messagesAfter(chat.id, 0, 10).map(messageJson);
  assert.equal(msgs.length, 1, msgs.map((m) => m.text).join(' | '));
  assert.equal(msgs[0].id, reply.id);
  assert.equal(msgs[0].localTools.length, 1);
});
