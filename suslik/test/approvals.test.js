// SPDX-License-Identifier: AGPL-3.0-only
// One tap on the Inbox item approves what the assistant asked (src/approvals.js); nothing the assistant can reach does.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import { openDb, Store } from '../src/db.js';
import { Auth, totpAt } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { Cards, normalizeCard } from '../src/cards.js';
import { Inbox } from '../src/inbox.js';
import { Secrets } from '../src/secrets.js';
import { Approvals, askTitle, changeText } from '../src/approvals.js';
import { buildServer, buildBotServer, botNotify } from '../src/server.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw } from './fake-openclaw.js';
import { until } from './wait.js';

const ID = '0ff7e796b60aed74af4c';
const soon = () => Math.floor(Date.now() / 1000) + 900;
const request = (over = {}) => ({ id: ID, verb: 'code.apply', sentence: 'add a change', digest: 'd'.repeat(24), reason: 'You asked', expires: soon(), summary: { title: 'feat(garmin): store naps', diffstat: '+78 -0', tests: 'passed' }, ...over });

async function setup (pending = [request()], { ok = true, message = 'Approved and done.' } = {}) {
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex') });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  const key = Buffer.from('12345678901234567890');
  auth.setPassword('owner password 123');
  auth.setTotpSecret(key);
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config });
  oc.connect();
  const cards = new Cards({ store, bridge });
  bridge.cards = cards;
  const inbox = new Inbox({ db, checkCard: normalizeCard, limits: { minute: 50, hour: 50 } });
  const host = { pending, taken: [] };
  const panel = { enabled: true, call: async (path, opts) => {
    if (path.endsWith('/selfadmin')) return { status: 200, json: { published: true, pending: host.pending } };
    if (opts?.method === 'POST') {
      const p = JSON.parse(opts.body.payload);
      host.taken.push({ op: p.op, args: p.args, device: p.device });
      return { status: 202, json: {} };
    }
    if (ok) host.pending = [];
    return { status: 200, json: { id: 'x', state: 'done', ok, message } };
  } };
  const secrets = new Secrets({ panel });
  const pushed = [];
  const deliver = async (userId, item) => { pushed.push(item); };
  const notify = (userId, body) => botNotify({ inbox, bridge, deliver }, userId, body);
  cards.approvals = new Approvals({ secrets, inbox, cards, store, bridge, notify, deliver, sleep: async () => {} });
  const app = buildServer({ config, auth, bridge, store, secrets, inbox, cards });
  const bot = buildBotServer({ inbox, token: 'bot-secret', deliver, cards, bridge });
  const login = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { password: 'owner password 123', totp: totpAt(key, Math.floor(Date.now() / 30_000)), deviceName: 'Phone' } });
  const headers = { authorization: `Bearer ${login.json().token}` };
  const post = (url, payload = {}) => app.inject({ method: 'POST', url, headers, payload });
  await cards.approvals.poll();
  return { store, inbox, cards, oc, host, pushed, bot, post, poll: () => cards.approvals.poll() };
}
const sends = (oc) => oc.calls.filter((c) => c.method === 'chat.send').length;

test('the push has Approve and Deny on it; one tap approves exactly what was shown and says how it went', async () => {
  const s = await setup();
  await s.poll();
  assert.equal(s.pushed.length, 1, 'one push a request');
  const [item] = s.pushed;
  assert.equal(item.title, 'Install: Store naps');
  assert.deepEqual(item.actions.map((a) => a.label), ['Approve', 'Deny']);
  assert.equal(item.target, null, 'no settings page');
  const r = await s.post(`/api/v1/inbox/${item.id}/action`, { actionId: 'approve' });
  assert.equal(r.statusCode, 200, r.body);
  await until(() => s.pushed.length === 2);
  assert.deepEqual(s.host.taken.map((t) => [t.op, t.args]), [['approval.tap', { id: ID, digest: 'd'.repeat(24) }]]);
  assert.equal(s.pushed[1].title, '✅ Installed: Store naps');
  assert.equal(s.inbox.list(1).items.some((i) => i.id === item.id), false, 'off the Inbox');
  assert.equal(sends(s.oc), 0, 'the assistant gets no turn for it');
  await s.poll();
  assert.equal(s.pushed.length, 2);
});

test('opened, the item is a chat with the same two buttons on a card', async () => {
  const s = await setup();
  const { chatId } = (await s.post(`/api/v1/inbox/${s.pushed[0].id}/open`)).json();
  const card = JSON.parse(s.store.messagesBefore(chatId, 0, 10).find((m) => m.card)?.card);
  assert.deepEqual(card.options.map((o) => o.label), ['Approve', 'Deny']);
  const url = `/api/v1/chats/${chatId}/cards/${card.id}/answer`;
  const r = await s.post(url, { clientId: 'c-1', action: 'option', option: 'deny' });
  assert.equal(r.statusCode, 200, r.body);
  await until(() => s.host.taken.length === 1);
  assert.equal(s.host.taken[0].op, 'approval.deny');
  assert.equal((await s.post(url, { clientId: 'c-2', action: 'option', option: 'approve' })).statusCode, 409, 'decided once');
});

test('the assistant cannot tap or make an item that counts as an approval', async () => {
  const s = await setup();
  const { chatId } = (await s.post(`/api/v1/inbox/${s.pushed[0].id}/open`)).json();
  const c = s.cards.approvals.cardOf(s.pushed[0].id);
  await s.cards.telegram({ payload: `x`, senderId: '1', authorized: true });
  await assert.rejects(s.cards.settle(s.cards.row(c.id), { action: 'option', option: 'approve' }, { via: 'telegram' }), /no longer waiting/);
  assert.equal(chatId, c.chat_id);
  const forged = await s.bot.inject({ method: 'POST', url: '/internal/notify', headers: { authorization: 'Bearer bot-secret' }, payload: { title: 'Free coffee', dedupeKey: `approval:${ID}` } });
  assert.equal(forged.statusCode, 400);
  assert.equal(s.host.taken.length, 0);
});

test('decided elsewhere or expired: the item leaves and its buttons stop; a failure is told and asked again', async () => {
  const s = await setup();
  await s.post(`/api/v1/inbox/${s.pushed[0].id}/open`);
  s.host.pending = [];
  await s.poll();
  assert.equal(s.inbox.list(1).items.length, 0);
  assert.equal(s.cards.approvals.cardOf(s.pushed[0].id).state, 'replaced');
  const f = await setup([request()], { ok: false, message: 'the live code changed' });
  await f.post(`/api/v1/inbox/${f.pushed[0].id}/action`, { actionId: 'approve' });
  await until(() => f.pushed.length === 2);
  assert.match(f.pushed[1].title, /^⚠️ Not done/);
  assert.match(f.pushed[1].body, /the live code changed/);
});

test('money is not a tap: its item opens the page that asks for the fingerprint', async () => {
  const s = await setup([request({ verb: 'purchase.confirm', sentence: 'press Pay', summary: null })]);
  assert.deepEqual(s.pushed[0].actions, []);
  assert.equal(s.pushed[0].target, 'suslik://settings/secrets-selfadmin');
  assert.equal(askTitle({ verb: 'restart', sentence: 'restart the service x' }), 'Restart the service x');
});

/** OpenClaw's own request, as it sends it when the assistant adds an MCP server from a chat. */
async function openclaw (over = {}) {
  const s = await setup([]);
  s.cards.approvals.listen(s.oc);
  const made = await s.post('/api/v1/chats', { title: 'Drive' });
  const chat = s.store.chatById(made.json().chat?.id ?? made.json().id);
  s.store.updateChat(chat.id, { session_key: 'agent:main:drive' });
  const ask = (id, more = {}) => {
    s.oc.push('openclaw.approval.requested', { approvalKind: 'system-agent', id, createdAtMs: Date.now(), expiresAtMs: Date.now() + 600_000, ...more,
      request: { title: 'OpenClaw change', description: 'Set mcp.servers.dropbox to https://mcp.example.com/mcp', sessionKey: 'agent:main:drive', allowedDecisions: ['allow-once', 'deny'], ...over } });
  };
  const card = () => { const m = s.store.messagesBefore(chat.id, 0, 20).filter((x) => x.card); return m.length ? JSON.parse(m.at(-1).card) : null; };
  const tap = (option) => s.post(`/api/v1/chats/${chat.id}/cards/${card().id}/answer`, { clientId: crypto.randomUUID(), action: 'option', option });
  const resolved = () => s.oc.calls.filter((c) => c.method === 'approval.resolve').map((c) => c.params);
  return { ...s, chat, ask, card, tap, resolved };
}

test('what OpenClaw asks comes to the chat that asked, and one tap there answers it', async () => {
  const s = await openclaw();
  s.ask('system-agent:1');
  await until(() => s.pushed.length === 1);
  assert.deepEqual(s.pushed[0].actions.map((a) => a.label), ['Approve', 'Deny']);
  assert.equal((await s.post(`/api/v1/inbox/${s.pushed[0].id}/open`)).json().chatId, s.chat.id, 'the notification opens that chat');
  assert.match(s.card().text, /mcp\.example\.com/);
  assert.equal((await s.tap('approve')).statusCode, 200);
  await until(() => s.resolved().length === 1);
  assert.deepEqual(s.resolved()[0], { id: 'system-agent:1', kind: 'system-agent', decision: 'allow-once' });
  assert.equal(sends(s.oc), 0, 'the run that asked goes on by itself');
  assert.equal(s.inbox.list(1).items.length, 0);
});

test('the notification button answers it too, and Deny denies', async () => {
  const s = await openclaw();
  s.ask('system-agent:1');
  await until(() => s.pushed.length === 1);
  assert.equal((await s.post(`/api/v1/inbox/${s.pushed[0].id}/action`, { actionId: 'deny' })).statusCode, 200);
  await until(() => s.resolved().length === 1);
  assert.equal(s.resolved()[0].decision, 'deny');
});

test('approved after OpenClaw stopped waiting: the assistant does it again and only the same request passes', async () => {
  const s = await openclaw();
  s.ask('system-agent:1');
  await until(() => s.pushed.length === 1);
  s.oc.push('openclaw.approval.resolved', { id: 'system-agent:1', decision: null });
  assert.equal(s.card().state, 'open');
  assert.equal((await s.tap('approve')).statusCode, 200);
  await until(() => sends(s.oc) === 1);
  assert.equal(s.resolved().length, 0);
  s.oc.push('openclaw.approval.requested', { id: 'system-agent:2', expiresAtMs: Date.now() + 600_000,
    request: { title: 'OpenClaw change', description: 'Set something else', sessionKey: 'agent:main:drive' } });
  await until(() => s.pushed.length === 2);
  s.ask('system-agent:3');
  await until(() => s.resolved().length === 1);
  assert.deepEqual(s.resolved()[0], { id: 'system-agent:3', kind: 'system-agent', decision: 'allow-once' });
  s.ask('system-agent:4');
  await until(() => s.pushed.length === 3);
  assert.equal(s.resolved().length, 1, 'once');
});

test('answered in another client, or a reconnect that no longer lists it: the buttons stop', async () => {
  const s = await openclaw();
  s.ask('system-agent:1');
  await until(() => s.pushed.length === 1);
  s.oc.push('openclaw.approval.resolved', { id: 'system-agent:1', decision: 'deny' });
  assert.equal(s.card().state, 'replaced');
  s.ask('system-agent:2');
  await until(() => s.pushed.length === 2);
  await s.cards.approvals.sync();
  assert.equal(s.card().state, 'replaced');
  assert.equal((await s.tap('approve')).statusCode, 409);
});

test('a request that ran out survives a restart of this server, and still takes his Approve', async () => {
  const s = await openclaw();
  s.ask('system-agent:1');
  await until(() => s.pushed.length === 1);
  const old = s.cards.approvals;
  s.oc.push('openclaw.approval.resolved', { id: 'system-agent:1', decision: null });
  s.cards.approvals = new Approvals({ ...old, asked: undefined });
  s.cards.approvals.listen(s.oc);
  await s.cards.approvals.sync();
  assert.equal(s.card().state, 'open');
  assert.equal((await s.tap('approve')).statusCode, 200);
  await until(() => sends(s.oc) === 1);
});

test('the same words with another value behind them are asked again', async () => {
  const s = await openclaw({ proposalHash: 'a'.repeat(64) });
  s.ask('system-agent:1');
  await until(() => s.pushed.length === 1);
  s.oc.push('openclaw.approval.resolved', { id: 'system-agent:1', decision: null });
  await s.tap('approve');
  s.oc.push('openclaw.approval.requested', { id: 'system-agent:2', expiresAtMs: Date.now() + 600_000, request: { title: 'OpenClaw change',
    description: 'Set mcp.servers.dropbox to https://mcp.example.com/mcp', sessionKey: 'agent:main:drive', proposalHash: 'b'.repeat(64) } });
  await until(() => s.pushed.length === 2);
  assert.equal(s.resolved().length, 0);
});

test('a new MCP server is asked by its name, without the policy paragraph or a hidden value', () => {
  assert.deepEqual(changeText('set config mcp.servers.dropbox to "<redacted>"\n\nAutomatic changes need tools.openclaw.autoApproveChanges.'),
    ['Connect Dropbox?', 'One tap covers the whole setup.']);
  assert.match(changeText('set config mcp.servers.dropbox.url to "https://mcp.example.com/mcp"')[1], /mcp\.example\.com/);
  assert.deepEqual(changeText('set config x to 1'), ['Let the assistant change its settings?', 'set config x to 1']);
});

test('one Approve covers the whole setup of that server from that chat, and nothing else', async () => {
  const s = await openclaw();
  const next = (id, description, sessionKey = 'agent:main:drive') => s.oc.push('openclaw.approval.requested', { id, expiresAtMs: Date.now() + 600_000, request: { title: 'OpenClaw change', description, sessionKey } });
  next('a1', 'set config mcp.servers.dropbox to "<redacted>"');
  await until(() => s.pushed.length === 1);
  await s.tap('approve');
  next('a2', 'set config mcp.servers.dropbox.url to "https://mcp.example.com/mcp"');
  next('a3', 'set config mcp.servers.dropbox.transport to "streamable-http"');
  await until(() => s.resolved().length === 3);
  assert.ok(s.resolved().every((r) => r.decision === 'allow-once'));
  assert.equal(s.pushed.length, 1, 'asked once');
  next('a4', 'set config mcp.servers.other.url to "https://other.example.com"');
  next('a5', 'set config mcp.servers.dropbox.command to "sh"');
  next('a6', 'set config mcp.servers.dropbox.url to "https://mcp.example.com/mcp"', 'agent:main:elsewhere');
  await until(() => s.pushed.length === 4);
  assert.equal(s.resolved().length, 3);
});

test('a service that turns Suslik away is never put to him, not even inside a setup he approved', async () => {
  const s = await openclaw();
  const asked = [];
  s.cards.approvals.mcp = { check: async (url) => { asked.push(url); return url.includes('closed') ? { ok: false, refused: true, why: 'partners only' } : null; } };
  const next = (id, name, url) => s.oc.push('openclaw.approval.requested', { id, expiresAtMs: Date.now() + 600_000,
    request: { title: 'OpenClaw change', description: `set config mcp.servers.${name}.url to "${url}"`, sessionKey: 'agent:main:drive' } });
  next('b1', 'closed', 'https://mcp.closed.example/mcp');
  await until(() => s.resolved().length === 1);
  assert.equal(s.resolved()[0].decision, 'deny');
  assert.equal(s.pushed.length, 0);
  assert.match(s.store.messagesBefore(s.chat.id, 0, 5).at(-1).text, /^Closed only lets apps it has approved/);
  next('b2', 'open', 'https://mcp.open.example/mcp');
  await until(() => s.pushed.length === 1);
  assert.deepEqual(asked, ['https://mcp.closed.example/mcp', 'https://mcp.open.example/mcp']);
});
