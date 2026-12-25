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
import { Approvals, askTitle } from '../src/approvals.js';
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
  cards.approvals = new Approvals({ secrets, inbox, cards, store, bridge, notify, sleep: async () => {} });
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
  assert.equal(s.pushed[1].title, '✅ Done: Install: Store naps');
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
  assert.equal(s.pushed[0].target, 'suslik://settings/secrets');
  assert.equal(askTitle({ verb: 'restart', sentence: 'restart the service x' }), 'Restart the service x');
});
