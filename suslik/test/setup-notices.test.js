// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import { setupNotices } from '../src/setup-notices.js';
import { openDb } from '../src/db.js';
import { Auth } from '../src/auth.js';
import { buildInternalServer } from '../src/server.js';
import { loadConfig } from './test-config.js';

test('graph off for want of a key gives one notice that says how to add one', () => {
  const n = setupNotices({ graphState: 'off-no-openai-key' });
  assert.equal(n.length, 1);
  assert.equal(n[0].dedupe, 'setup-graph-off');
  assert.equal(n[0].kind, 'setup');
  assert.equal(n[0].priority, 'normal');
  assert.equal(n[0].title, 'Your knowledge graph is off');
  assert.equal(n[0].body, 'Long-term memory reads facts out of your notes with an Anthropic or OpenAI API key, or a Claude subscription; a ChatGPT subscription cannot be used for it. Add a key in the app: Settings ▸ Secrets, Anthropic API key (or OpenAI API key).');
  assert.ok(!/searchable|embed/i.test(n[0].body));
});

test('graph off on a small machine says it is the memory, not a key', () => {
  const n = setupNotices({ graphState: 'off-small-machine' });
  assert.equal(n.length, 1);
  assert.equal(n[0].dedupe, 'setup-graph-off');
  assert.equal(n[0].title, 'Your knowledge graph is off');
  assert.equal(n[0].body, 'This server has too little memory to run Suslik\'s long-term memory: it needs 4 GB of memory or more.');
  assert.ok(!n[0].body.includes('./install secret'));
});

test('meeting notes are never offered: a server setup made cannot switch them on', () => {
  const all = ['ELEVENLABS_API_KEY', 'FIREFLIES_API_KEY', 'SERPAPI_KEY'];
  const said = JSON.stringify(setupNotices({ graphState: 'off-no-openai-key', meetingsOn: false, featuresOff: all }));
  assert.doesNotMatch(said, /meeting|fireflies/i);
  assert.deepEqual(setupNotices({ graphState: 'on', featuresOff: ['FIREFLIES_API_KEY'] }), [], 'the Fireflies key alone is nothing to say');
  assert.ok(!('meetingsOn' in loadConfig({ SUSLIK_MEETINGS_URL: '' }).setup));
});

test('all on gives none', () => {
  assert.deepEqual(setupNotices({ graphState: 'on' }), []);
});

test('POST /internal/setup/owner returns the credentials once, then 409', async () => {
  const config = loadConfig({ SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_OWNER_NAME: 'Sam' });
  const auth = new Auth({ db: openDb(':memory:'), config });
  const internal = buildInternalServer({ auth, bridge: null });
  const a = await internal.inject({ method: 'POST', url: '/internal/setup/owner', payload: {} });
  assert.equal(a.statusCode, 200, a.body);
  const j = a.json();
  assert.equal(j.username, 'owner');
  assert.ok(j.password.length >= 24);
  assert.ok(j.totp_uri.startsWith('otpauth://totp/Suslik:Sam?'));
  assert.equal((await internal.inject({ method: 'POST', url: '/internal/setup/owner', payload: {} })).statusCode, 409);
});

import { Inbox } from '../src/inbox.js';
import { sendSetupNotices } from '../src/setup-notices.js';

function noticeSetup () {
  const state = { now: 1_800_000_000_000 };
  const inbox = new Inbox({ db: openDb(':memory:'), clock: () => state.now });
  const sent = [];
  const notify = async (userId, body) => { sent.push(body.dedupeKey); return inbox.create(userId, body); };
  const run = () => sendSetupNotices({ inbox, notify, setup: { graphState: 'off-no-openai-key', featuresOff: ['SERPAPI_KEY'] } });
  return { state, inbox, sent, run };
}

test('start-up notices are created once, with their dedupe keys', async () => {
  const { inbox, sent, run } = noticeSetup();
  await run();
  assert.deepEqual(sent, ['setup-graph-off', 'setup-features-off']);
  const items = inbox.list(1);
  assert.equal((items.items || items).length, 2);
});

test('a restart more than a day later does not send them again', async () => {
  const { state, sent, run } = noticeSetup();
  await run();
  state.now += 3 * 86_400_000;
  await run();
  assert.equal(sent.length, 2);
});

test('a dismissed notice does not come back on restart', async () => {
  const { inbox, sent, run } = noticeSetup();
  await run();
  inbox.db.prepare('UPDATE inbox SET dismissed_at = created_at + 5').run();
  await run();
  assert.equal(sent.length, 2);
});

test('one failing notice is logged and the other still goes out', async () => {
  const { inbox } = noticeSetup();
  const logs = [];
  const sent = [];
  const notify = async (u, b) => { if (b.dedupeKey === 'setup-graph-off') throw new Error('boom'); sent.push(b.dedupeKey); return inbox.create(u, b); };
  await sendSetupNotices({ inbox, notify, setup: { graphState: 'off', featuresOff: ['SERPAPI_KEY'] }, log: (m) => logs.push(m) });
  assert.deepEqual(sent, ['setup-features-off']);
  assert.equal(logs.length, 1);
});

test('keys setup was not given give one notice naming the features and how to add a key', () => {
  const n = setupNotices({ graphState: 'on', featuresOff: ['SERPAPI_KEY', 'TG_API_ID', 'TG_API_HASH', 'NOT_A_KEY'] });
  assert.equal(n.length, 1);
  assert.equal(n[0].dedupe, 'setup-features-off');
  assert.equal(n[0].title, 'Some features are off');
  assert.ok(n[0].body.includes('live flight prices; Telegram contacts and media in the backup.'));
  assert.ok(n[0].body.includes('Add a key in the app: Settings ▸ Secrets.') && n[0].body.includes('Settings ▸ Connections'));
  assert.ok(!n[0].body.includes('NOT_A_KEY'));
  assert.deepEqual(setupNotices({ graphState: 'on', featuresOff: [] }), []);
});

test('the server reads the keys setup was not given from its environment', () => {
  const c = loadConfig({ SUSLIK_SETUP_FEATURES_OFF: 'SERPAPI_KEY,bad name,TRAVELPAYOUTS_TOKEN' });
  assert.deepEqual(c.setup.featuresOff, ['SERPAPI_KEY', 'TRAVELPAYOUTS_TOKEN']);
  assert.deepEqual(loadConfig({}).setup.featuresOff, []);
});

import { backupReminder, remindBackups, BACKUPS_OFF, BACKUP_KEY_UNCONFIRMED, BACKUP_REMIND_MS } from '../src/setup-notices.js';

const KEY_TODO = { destination: { kind: 's3', provider: 'hetzner', host: 'fsn1.your-objectstorage.com', bucket: 'b-1' }, canConfirmKey: true, keyProblem: null, keyConfirmed: false };

test('which backup reminder the summary calls for', () => {
  assert.equal(backupReminder({ destination: null, canConfirmKey: false }), BACKUPS_OFF);
  assert.equal(backupReminder(KEY_TODO), BACKUP_KEY_UNCONFIRMED);
  assert.equal(backupReminder({ ...KEY_TODO, keyConfirmed: true }), null);
  assert.equal(backupReminder({ ...KEY_TODO, keyProblem: 'no_key' }), null, 'a key that cannot be shown is the Backups page\'s to say');
  assert.equal(backupReminder({ problem: 'not_set_up' }), null, 'an older connector without destination: nothing');
  assert.equal(backupReminder(undefined), null);
  assert.match(BACKUPS_OFF.body, /Settings ▸ Backups/);
  assert.match(BACKUP_KEY_UNCONFIRMED.body, /Settings ▸ Backups/);
});

function reminderSetup (backup) {
  const state = { now: 1_800_000_000_000, backup };
  const inbox = new Inbox({ db: openDb(':memory:'), clock: () => state.now });
  const sent = [];
  const notify = async (userId, body) => { sent.push(body.dedupeKey); return inbox.create(userId, body); };
  const run = () => remindBackups({ inbox, notify, readBackup: async () => state.backup });
  const live = (key) => inbox.db.prepare('SELECT COUNT(*) AS n FROM inbox WHERE dedupe_key = ? AND dismissed_at IS NULL').get(key).n;
  return { state, inbox, sent, run, live };
}

test('backups off: reminded once, again only after a dismissal and a few days, gone once a place is set', async () => {
  const w = reminderSetup({ destination: null, canConfirmKey: false, keyConfirmed: false });
  await w.run();
  await w.run();
  w.state.now += 5 * 86_400_000;
  await w.run();
  assert.deepEqual(w.sent, ['backup-off'], 'never twice while one is in the Inbox');
  w.inbox.db.prepare('UPDATE inbox SET dismissed_at = ?').run(Math.floor(w.state.now / 1000));
  w.state.now += 86_400_000;
  await w.run();
  assert.equal(w.sent.length, 1, 'dismissed: not again at once');
  w.state.now += BACKUP_REMIND_MS;
  await w.run();
  assert.deepEqual(w.sent, ['backup-off', 'backup-off']);
  w.state.backup = { ...KEY_TODO };
  await w.run();
  assert.equal(w.live('backup-off'), 0, 'a place is set: the off reminder goes');
  assert.equal(w.live('backup-key-unconfirmed'), 1, 'and the key one comes');
  w.state.backup = { ...KEY_TODO, keyConfirmed: true, keyConfirmedAt: 5 };
  await w.run();
  assert.equal(w.live('backup-key-unconfirmed'), 0, 'confirmed: the reminder goes');
  assert.deepEqual(w.sent, ['backup-off', 'backup-off', 'backup-key-unconfirmed']);
});

test('an unknown summary or a failing connector reminds of nothing and throws nothing', async () => {
  const w = reminderSetup(undefined);
  await w.run();
  assert.deepEqual(w.sent, []);
  const logs = [];
  await remindBackups({ inbox: w.inbox, notify: async () => {}, readBackup: async () => { throw new Error('down'); }, log: (m) => logs.push(m) });
  assert.equal(logs.length, 1);
});
