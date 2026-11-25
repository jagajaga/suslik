// SPDX-License-Identifier: AGPL-3.0-only

// Claude calls go through the owner's subscription token (OpenClaw's auth profile) first, the API key only as a
// fallback; a subscription request carries the OAuth beta and the Claude Code identity as its first system block.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { openDb, Store } from '../src/db.js';
import { claudeMessages, subscriptionToken, hasClaude, keyAllowed, CLAUDE_CODE_IDENTITY, OAUTH_BETA } from '../src/claude.js';
import { OWNER_ID } from '../src/auth.js';
import { Namer } from '../src/naming.js';
import { Folders } from '../src/folders.js';
import { Dossiers } from '../src/dossier.js';

/** OpenClaw's state database with the given auth profiles (as it stores them). */
function stateDb (profiles, file = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-oc-state-')), 'openclaw.sqlite')) {
  const db = new DatabaseSync(file);
  db.exec('CREATE TABLE IF NOT EXISTS config_machine_state (state_key TEXT NOT NULL PRIMARY KEY, value_json TEXT NOT NULL, updated_at_ms INTEGER NOT NULL) STRICT');
  db.prepare('INSERT OR REPLACE INTO config_machine_state VALUES (?, ?, ?)')
    .run('authProfiles.store', JSON.stringify({ version: 1, profiles }), Date.now());
  db.close();
  return file;
}
const withToken = (token, extra = {}) => stateDb({
  'anthropic:manual': { type: 'token', provider: 'anthropic', token, ...extra },
  'anthropic:default': { type: 'api_key', provider: 'anthropic', key: 'not-this-one' },
});

const answer = { content: [{ type: 'text', text: '{"ok":true}' }], usage: { input_tokens: 3, output_tokens: 2 } };
/** Fake Messages API: `status(call)` picks each answer's status (200 by default); streams when asked to. */
function fakeApi (status = () => 200) {
  const calls = [];
  const fetch = async (url, init) => {
    const body = JSON.parse(init.body);
    calls.push({ url, headers: init.headers, body });
    const s = status(calls.at(-1));
    if (s !== 200) return new Response(JSON.stringify({ error: { type: 'x', message: `refused ${s}` } }), { status: s });
    if (!body.stream) return new Response(JSON.stringify(answer), { status: 200 });
    const events = [
      { type: 'message_start', message: { usage: { input_tokens: 3 } } },
      { type: 'content_block_start', index: 0, content_block: { type: 'text', text: '' } },
      { type: 'content_block_delta', index: 0, delta: { type: 'text_delta', text: '{"ok":true}' } },
      { type: 'message_delta', delta: { stop_reason: 'end_turn' }, usage: { output_tokens: 2 } },
      { type: 'message_stop' },
    ];
    return new Response(events.map((e) => `event: ${e.type}\ndata: ${JSON.stringify(e)}\n\n`).join(''), { status: 200 });
  };
  return { fetch, calls };
}

const body = { model: 'claude-haiku-4-5', max_tokens: 10, system: 'Name the chat.', messages: [{ role: 'user', content: 'hi' }] };

test('with a subscription token: Bearer token, OAuth beta, the Claude Code identity first, no API key sent', async () => {
  const api = fakeApi();
  const logs = [];
  const r = await claudeMessages(api.fetch, { claudeTokenDb: withToken('sk-ant-oat01-sub'), anthropicKey: 'sk-ant-api-key' }, body, { log: (m) => logs.push(m), label: 'naming' });
  assert.equal(r.via, 'subscription');
  assert.equal(api.calls.length, 1);
  const [c] = api.calls;
  assert.equal(c.url, 'https://api.anthropic.com/v1/messages');
  assert.equal(c.headers.authorization, 'Bearer sk-ant-oat01-sub');
  assert.equal(c.headers['anthropic-beta'], OAUTH_BETA);
  assert.equal(c.headers['anthropic-version'], '2023-06-01');
  assert.equal(c.headers['x-api-key'], undefined);
  assert.equal(CLAUDE_CODE_IDENTITY, "You are Claude Code, Anthropic's official CLI for Claude.");
  assert.deepEqual(c.body.system, [{ type: 'text', text: CLAUDE_CODE_IDENTITY }, { type: 'text', text: 'Name the chat.' }]);
  assert.deepEqual(c.body.messages, body.messages);
  assert.ok(!logs.some((l) => /sk-ant/.test(l)), 'no secret in the log');
});

test('beta headers a call already sends are kept next to the OAuth beta; system blocks stay after the identity', async () => {
  const api = fakeApi();
  const system = [{ type: 'text', text: 'Rules.', cache_control: { type: 'ephemeral' } }];
  await claudeMessages(api.fetch, { claudeTokenDb: withToken('tok') }, { ...body, system }, { headers: { 'Anthropic-Beta': 'context-1m-2025-08-07, oauth-2025-04-20' } });
  const [c] = api.calls;
  assert.equal(c.headers['anthropic-beta'], `context-1m-2025-08-07,${OAUTH_BETA}`);
  assert.deepEqual(c.body.system, [{ type: 'text', text: CLAUDE_CODE_IDENTITY }, ...system]);
  const key = fakeApi();
  await claudeMessages(key.fetch, { anthropicKey: 'k' }, body, { headers: { 'anthropic-beta': 'context-1m-2025-08-07' }, userId: OWNER_ID });
  assert.equal(key.calls[0].headers['anthropic-beta'], 'context-1m-2025-08-07', 'the API key keeps its own betas, without OAuth');
});

test('no token (no database, no profile, expired): the API key, the system prompt as it was', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-oc-none-'));
  const cases = ['', path.join(dir, 'absent.sqlite'), stateDb({ 'anthropic:default': { type: 'api_key', key: 'x' } }),
    withToken('old', { expires: Date.now() - 1000 })];
  for (const claudeTokenDb of cases) {
    const api = fakeApi();
    const logs = [];
    const r = await claudeMessages(api.fetch, { claudeTokenDb, anthropicKey: 'sk-ant-api-key' }, body, { log: (m) => logs.push(m), label: 'folders', userId: OWNER_ID });
    assert.equal(r.via, 'api-key', claudeTokenDb);
    assert.equal(api.calls.length, 1);
    const [c] = api.calls;
    assert.equal(c.headers['x-api-key'], 'sk-ant-api-key');
    assert.equal(c.headers.authorization, undefined);
    assert.equal(c.headers['anthropic-beta'], undefined);
    assert.equal(c.body.system, 'Name the chat.');
    assert.deepEqual(logs, [], 'nothing to report: no fallback');
  }
  assert.equal(subscriptionToken(withToken('later', { expires: Date.now() + 3600_000 })), 'later', 'a token not yet expired is used');
  await assert.rejects(claudeMessages(fakeApi().fetch, {}, body), /no model configured/);
  assert.equal(hasClaude({}), false);
  assert.equal(hasClaude({ claudeTokenDb: withToken('t') }), true, 'a token alone is enough');
});

test('the token refused (401) or rate-limited (429): the same request again with the API key; other errors are not retried', async () => {
  for (const status of [401, 429]) {
    const api = fakeApi((c) => (c.headers.authorization ? status : 200));
    const logs = [];
    const r = await claudeMessages(api.fetch, { claudeTokenDb: withToken('tok'), anthropicKey: 'key' }, body, { log: (m) => logs.push(m), label: 'dossier', userId: OWNER_ID });
    assert.equal(r.via, 'api-key');
    assert.equal(api.calls.length, 2);
    assert.equal(api.calls[1].headers['x-api-key'], 'key');
    assert.equal(api.calls[1].headers.authorization, undefined);
    assert.equal(api.calls[1].body.system, 'Name the chat.', 'no identity block with the API key');
    assert.ok(logs.some((l) => l.includes(`dossier: subscription refused (HTTP ${status}), falling back to the API key`)), logs.join('\n'));
  }
  const busy = fakeApi((c) => (c.headers.authorization ? 500 : 200));
  await assert.rejects(claudeMessages(busy.fetch, { claudeTokenDb: withToken('tok'), anthropicKey: 'key' }, body, { userId: OWNER_ID }), (e) => e.status === 500);
  assert.equal(busy.calls.length, 1);
  const alone = fakeApi(() => 429);
  await assert.rejects(claudeMessages(alone.fetch, { claudeTokenDb: withToken('tok') }, body), (e) => e.status === 429);
  assert.equal(alone.calls.length, 1, 'no key, no second try');
});

test('the token is read again when OpenClaw changes its database', async () => {
  const file = withToken('first');
  assert.equal(subscriptionToken(file), 'first');
  stateDb({ 'anthropic:manual': { type: 'token', provider: 'anthropic', token: 'second-longer' } }, file);
  assert.equal(subscriptionToken(file), 'second-longer');
  fs.rmSync(file);
  assert.equal(subscriptionToken(file), '');
});

test('naming, folders (streamed) and dossiers all call Claude through the subscription token', async () => {
  const claudeTokenDb = withToken('sub-token');
  const ai = { claudeTokenDb, namingModel: 'claude-haiku-4-5', foldersModel: 'claude-sonnet-5', namingPerDay: 10 };
  const check = (api, logs, label) => {
    assert.equal(api.calls.length, 1, label);
    assert.equal(api.calls[0].headers.authorization, 'Bearer sub-token', label);
    assert.equal(api.calls[0].body.system[0].text, CLAUDE_CODE_IDENTITY, label);
    assert.ok(logs.some((l) => /via=subscription/.test(l)), `${label}: ${logs.join('\n')}`);
  };
  {
    const api = fakeApi(); const logs = [];
    const namer = new Namer({ store: new Store(openDb(':memory:')), config: { ai }, fetch: api.fetch, log: (m) => logs.push(m) });
    assert.equal(namer.enabled, true, 'a token alone turns naming on');
    await namer.name('a chat', 1, { parse: (t) => JSON.parse(t) });
    check(api, logs, 'naming');
  }
  {
    const api = fakeApi(); const logs = [];
    const folders = new Folders({ store: new Store(openDb(':memory:')), config: { ai }, fetch: api.fetch, log: (m) => logs.push(m) });
    assert.equal(folders.enabled, true);
    assert.equal(await folders.askModel('sys', 'text', {}, { purpose: 'file' }), '{"ok":true}');
    assert.equal(api.calls[0].body.stream, true);
    check(api, logs, 'folders');
  }
  {
    const api = fakeApi(); const logs = [];
    const dossiers = new Dossiers({ store: new Store(openDb(':memory:')), config: { ai }, msGet: async () => null, fetchImpl: api.fetch, log: (m) => logs.push(m) });
    assert.equal(await dossiers.askModel('text'), '{"ok":true}');
    check(api, logs, 'dossier');
  }
});

// --- the API key is the owner's alone (owner, 2026-11-25: "only for me")

const notOwner = [2, 7, undefined, null, 0, '2'];

test('the API key answers only calls made for the owner: other accounts and calls that do not say whose get none', async () => {
  assert.equal(OWNER_ID, 1);
  assert.equal(keyAllowed({ anthropicKey: 'k' }, OWNER_ID), true);
  assert.equal(keyAllowed({ anthropicKey: 'k' }, '1'), true, 'an id read as text is still the owner');
  assert.equal(keyAllowed({}, OWNER_ID), false, 'no key, nothing to allow');
  for (const userId of notOwner) {
    assert.equal(keyAllowed({ anthropicKey: 'k' }, userId), false, String(userId));
    assert.equal(hasClaude({ anthropicKey: 'k' }, userId), false, String(userId));
    assert.equal(hasClaude({ anthropicKey: 'k', claudeTokenDb: withToken('t') }, userId), true, 'the subscription is for everyone');
    const api = fakeApi();
    await assert.rejects(claudeMessages(api.fetch, { anthropicKey: 'sk-ant-api-key' }, body, { userId }),
      (e) => /API key is only for the owner's account/.test(e.message));
    assert.equal(api.calls.length, 0, `no call with the key for ${userId}`);
  }
  assert.equal(hasClaude({ anthropicKey: 'k' }, OWNER_ID), true);
});

test('another account whose subscription call is limited (429) or refused (401) gets a clear error, not the key', async () => {
  for (const status of [401, 429]) {
    for (const userId of notOwner) {
      const api = fakeApi((c) => (c.headers.authorization ? status : 200));
      const logs = [];
      await assert.rejects(
        claudeMessages(api.fetch, { claudeTokenDb: withToken('tok'), anthropicKey: 'sk-ant-api-key' }, body, { userId, log: (m) => logs.push(m), label: 'naming chat 5' }),
        (e) => e.status === status && e.message === `Claude subscription refused (HTTP ${status}); the API key is only for the owner's account`);
      assert.equal(api.calls.length, 1, 'one call, with the subscription');
      assert.ok(!api.calls.some((c) => c.headers['x-api-key']), 'the key is never sent');
      assert.ok(logs.some((l) => l.includes(`no API key fallback for user ${userId ?? 'unknown'}`)), logs.join('\n'));
    }
  }
  const api = fakeApi((c) => (c.headers.authorization ? 429 : 200));
  const r = await claudeMessages(api.fetch, { claudeTokenDb: withToken('tok'), anthropicKey: 'sk-ant-api-key' }, body, { userId: OWNER_ID });
  assert.equal(r.via, 'api-key', 'the owner still falls back');
});

test('naming, folders and dossiers use the key only for the owner\'s account', async () => {
  const ai = { anthropicKey: 'sk-ant-api-key', namingModel: 'claude-haiku-4-5', foldersModel: 'claude-sonnet-5', namingPerDay: 10 };
  const keyCalls = (api) => api.calls.filter((c) => c.headers['x-api-key'] === 'sk-ant-api-key').length;
  {
    const api = fakeApi();
    const store = new Store(openDb(':memory:'));
    store.db.prepare("INSERT INTO users (id, name, role, created_at) VALUES (2, 'tester', 'test', 0)").run();
    const mine = store.createChat({ sessionKey: 'agent:main:owner', userId: OWNER_ID });
    const theirs = store.createChat({ sessionKey: 'agent:main:tester', userId: 2 });
    const namer = new Namer({ store, config: { ai }, fetch: api.fetch });
    assert.equal(namer.enabled, true, 'the key turns naming on for the owner');
    await assert.rejects(namer.name('a chat', theirs.id, { parse: (t) => JSON.parse(t) }), /only for the owner's account/);
    await assert.rejects(namer.name('a chat', '-', { parse: (t) => JSON.parse(t) }), /only for the owner's account/);
    assert.equal(keyCalls(api), 0, 'a test user\'s chat, or no chat, is never named with the key');
    await namer.name('a chat', mine.id, { parse: (t) => JSON.parse(t) });
    assert.equal(keyCalls(api), 1);
  }
  {
    const api = fakeApi();
    const folders = new Folders({ store: new Store(openDb(':memory:')), config: { ai }, fetch: api.fetch });
    assert.equal(folders.enabled, true, 'the key turns folders on for the owner');
    await assert.rejects(folders.askModel('sys', 'text', {}, { purpose: 'file', userId: 2 }), /only for the owner's account/);
    await assert.rejects(folders.askModel('sys', 'text', {}, { purpose: 'file' }), /only for the owner's account/);
    assert.equal(keyCalls(api), 0);
    assert.equal(await folders.askModel('sys', 'text', {}, { purpose: 'file', userId: OWNER_ID }), '{"ok":true}');
    assert.equal(keyCalls(api), 1);
  }
  {
    // a subscription that is limited: the owner's folders fall back to the key, a test user's do not
    const api = fakeApi((c) => (c.headers.authorization ? 429 : 200));
    const folders = new Folders({ store: new Store(openDb(':memory:')), config: { ai: { ...ai, claudeTokenDb: withToken('tok') } }, fetch: api.fetch });
    await assert.rejects(folders.askModel('sys', 'text', {}, { purpose: 'file', userId: 2 }), (e) => e.status === 429 && /only for the owner's account/.test(e.message));
    assert.equal(keyCalls(api), 0);
    assert.equal(await folders.askModel('sys', 'text', {}, { purpose: 'file', userId: OWNER_ID }), '{"ok":true}');
    assert.equal(keyCalls(api), 1);
  }
  {
    const api = fakeApi();
    const dossiers = new Dossiers({ store: new Store(openDb(':memory:')), config: { ai }, msGet: async () => null, fetchImpl: api.fetch });
    await assert.rejects(dossiers.askModel('text', 2), /only for the owner's account/);
    assert.equal(keyCalls(api), 0);
    assert.equal(await dossiers.askModel('text', OWNER_ID), '{"ok":true}');
    assert.equal(keyCalls(api), 1);
  }
});
