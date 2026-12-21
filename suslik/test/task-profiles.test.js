// SPDX-License-Identifier: AGPL-3.0-only
// Task profiles for the owner's own agent (src/task-profiles.js; docs/CIRCLES.md §12b): which task a session is, the
// hook's claims, graph-tools taking them back, the signed token, the owner's routes and the bot listener's routes.
// The end-to-end test with graph-tools and the keyring is tests/test_task_profiles_injection.py. Invented data only.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import http from 'node:http';
import { pathToFileURL } from 'node:url';
import { Contours } from '../src/contours.js';
import { TaskProfiles, WORDS, PROFILES } from '../src/task-profiles.js';
import { buildBotServer, PROFILES_TAKE_PATH } from '../src/server.js';

const VECTOR = JSON.parse(fs.readFileSync(new URL('./fixtures/profile-token-vector.json', import.meta.url), 'utf8'));

async function make ({ enabled = true, now = () => 1_800_000_000_000 } = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'circles-tp-'));
  const contours = new Contours({ dir, keyring: true });
  await contours.create({ contours: [{ name: 'Health', separate_storage: true }, { name: 'Work' }, { name: 'Hobbies' }] }, 'test');
  const ids = Object.fromEntries(contours.live().map((c) => [c.name, c.id]));
  const chats = { 'agent:main:suslik:mine': { id: 1, user_id: 1 }, 'agent:main:suslik:theirs': { id: 2, user_id: 9 }, 'agent:main:suslik:gone': { id: 3, user_id: 1, deleted: 1 } };
  const tp = new TaskProfiles({ contours, store: { chatByKey: (k) => chats[k] || null }, enabled, now });
  return { dir, contours, tp, ids };
}

function verify (dir, token) {
  const [body, sig] = token.split('.');
  const raw = Buffer.from(fs.readFileSync(path.join(dir, 'defs', 'profile.pub'), 'utf8'), 'base64');
  const key = crypto.createPublicKey({ key: Buffer.concat([Buffer.from('302a300506032b6570032100', 'hex'), raw]), format: 'der', type: 'spki' });
  assert.ok(crypto.verify(null, Buffer.concat([Buffer.from('suslik-profile-v1\n'), Buffer.from(body)]), key, Buffer.from(sig, 'base64url')));
  return JSON.parse(Buffer.from(body, 'base64url').toString());
}

test('which task a session is comes from its key and its proven requester, never its text', async () => {
  const { tp } = await make();
  assert.equal(tp.profileOf({ sessionKey: 'agent:main:suslik:mine' }), 'direct');
  assert.equal(tp.profileOf({ sessionKey: 'agent:main:suslik:theirs' }), 'other');
  assert.equal(tp.profileOf({ sessionKey: 'agent:main:suslik:gone' }), 'other');
  assert.equal(tp.profileOf({ sessionKey: 'agent:main:hook:gmail:msg-1' }), 'inbound');
  assert.equal(tp.profileOf({ sessionKey: 'hook:gmail:msg-1' }), 'inbound');
  assert.equal(tp.profileOf({ sessionKey: 'agent:main:cron:nightly:run:4' }), 'automation');
  assert.equal(tp.profileOf({ sessionKey: 'agent:main:subagent:helper', requester: { senderIsOwner: true } }), 'other');
  assert.equal(tp.profileOf({ sessionKey: 'agent:main:telegram:direct:1', requester: { senderIsOwner: true } }), 'direct');
  assert.equal(tp.profileOf({ sessionKey: 'agent:main:telegram:direct:1', requester: { senderIsOwner: 'yes' } }), 'other');
  assert.equal(tp.profileOf({ sessionKey: 'agent:main:hook:gmail:1', requester: { senderIsOwner: true } }), 'inbound', 'a hook is a hook');
  assert.equal(tp.profileOf({}), 'other');
});

test('restricted tasks read every contour not locked away, until the owner says otherwise; his chats read all', async () => {
  const t = await make();
  assert.deepEqual(t.tp.scope('direct'), { full: true, allowed: [] });
  assert.deepEqual(t.tp.scope('inbound').allowed.sort(), [t.ids.Work, t.ids.Hobbies].sort());
  t.tp.setProfile('inbound', { contours: [t.ids.Hobbies], version: 0 }, 'app:test');
  assert.deepEqual(t.tp.scope('inbound').allowed, [t.ids.Hobbies]);
  assert.throws(() => t.tp.setProfile('inbound', { contours: [], version: 0 }, 'x'), /changed since/);
  assert.throws(() => t.tp.setProfile('direct', { contours: [], version: 0 }, 'x'), /always read everything/);
  assert.throws(() => t.tp.setProfile('inbound', { contours: ['ct_nothere'], version: 1 }, 'x'), /No such contour/);
  // an automation moved to another line
  t.tp.setJob('nightly', { profile: 'inbound' }, 'x');
  assert.equal(t.tp.profileOf({ sessionKey: 'agent:main:cron:nightly:run:9' }), 'inbound');
  assert.throws(() => t.tp.setJob('nightly', { profile: 'direct' }, 'x'), /restricted/);
  // each change is in the hash chain
  const ops = t.contours.db.prepare('SELECT op FROM change ORDER BY seq').all().map((r) => r.op);
  assert.ok(ops.includes('profile.set') && ops.includes('profile.job'));
  const page = t.tp.page();
  assert.deepEqual(page.profiles.map((p) => p.id), PROFILES);
  assert.ok(page.profiles.every((p) => p.name && p.text));
  assert.equal(page.profiles.find((p) => p.id === 'inbound').contours.find((c) => c.id === t.ids.Health).locked_away, true);
});

test('graphiti search is closed to restricted tasks; its write is the memory gate\'s; other tools are not ours', async () => {
  const { tp } = await make();
  const hook = 'agent:main:hook:gmail:1';
  assert.equal(tp.claim({ sessionKey: hook, toolName: 'graphiti__search_memory_facts', params: { query: 'x' } }).ok, false);
  assert.equal(tp.claim({ sessionKey: hook, toolName: 'graphiti__search_memory_facts', params: {} }).reason, WORDS.refused);
  assert.equal(tp.claim({ sessionKey: hook, toolName: 'graphiti__add_memory', params: {} }).ok, true);
  assert.equal(tp.claim({ sessionKey: 'agent:main:suslik:mine', toolName: 'graphiti__search_memory_facts', params: {} }).ok, true);
  assert.equal(tp.claim({ sessionKey: hook, toolName: 'exec', params: {} }).ok, true);
  assert.equal(tp.claims.length, 0);
});

test('graph-tools takes a claim back once, with a signed token for that task', async () => {
  const t = await make();
  t.tp.claim({ sessionKey: 'agent:main:hook:gmail:1', toolName: 'graph-tools__recall', params: { terms: ['x'] } });
  // nobody claimed another tool, or other arguments
  assert.throws(() => t.tp.take({ tool: 'about', args: { person: 'x' } }), (e) => e.status === 403);
  assert.throws(() => t.tp.take({ tool: 'recall', args: { terms: ['y'] } }), (e) => e.status === 403);
  // defaults graph-tools adds are fine: the claim's own arguments must match
  const got = t.tp.take({ tool: 'recall', args: { terms: ['x'], limit: 25 } });
  const p = verify(t.dir, got.token);
  assert.equal(p.profile, 'inbound');
  assert.equal(p.full, false);
  assert.deepEqual(p.allowed.sort(), [t.ids.Work, t.ids.Hobbies].sort());
  assert.equal(p.tool, 'recall');
  assert.ok(p.exp > 1_800_000_000_000);
  assert.throws(() => t.tp.take({ tool: 'recall', args: { terms: ['x'] } }), (e) => e.status === 403, 'used once');
});

test('two tasks making the same call at once: the call gets what both may see', async () => {
  const t = await make();
  t.tp.claim({ sessionKey: 'agent:main:suslik:mine', toolName: 'graph-tools__recall', params: { terms: ['x'] } });
  t.tp.claim({ sessionKey: 'agent:main:hook:gmail:1', toolName: 'graph-tools__recall', params: { terms: ['x'] } });
  const p = verify(t.dir, t.tp.take({ tool: 'recall', args: { terms: ['x'] } }).token);
  assert.equal(p.full, false);
  assert.deepEqual(p.allowed.sort(), [t.ids.Work, t.ids.Hobbies].sort());
});

test('a claim expires', async () => {
  let now = 1_800_000_000_000;
  const t = await make({ now: () => now });
  t.tp.claim({ sessionKey: 'agent:main:suslik:mine', toolName: 'graph-tools__about', params: { person: 'x' } });
  now += 61_000;
  assert.throws(() => t.tp.take({ tool: 'about', args: { person: 'x' } }), (e) => e.status === 403);
});

test('off: nothing is claimed, and taking is a 404', async () => {
  const t = await make({ enabled: false });
  assert.deepEqual(t.tp.claim({ sessionKey: 'agent:main:hook:gmail:1', toolName: 'graphiti__search_memory_facts' }), { ok: true });
  assert.throws(() => t.tp.take({ tool: 'recall', args: {} }), (e) => e.status === 404);
  assert.ok(!fs.existsSync(path.join(t.dir, 'defs', 'profile.pub')));
});

test('the token format is the one graph-tools and the keyring verify (shared vector)', async () => {
  const t = await make();
  t.tp.key = crypto.createPrivateKey({ key: Buffer.concat([Buffer.from('302e020100300506032b657004220420', 'hex'), Buffer.from(VECTOR.seed_hex, 'hex')]), format: 'der', type: 'pkcs8' });
  assert.equal(t.tp.sign(VECTOR.payload), VECTOR.token);
});

test('the signing key stays in core/, its public half in defs/, and survives a restart', async () => {
  const t = await make();
  const pub = fs.readFileSync(path.join(t.dir, 'defs', 'profile.pub'), 'utf8');
  assert.equal(Buffer.from(pub, 'base64').length, 32);
  assert.equal((fs.statSync(path.join(t.dir, 'core', 'profile.key')).mode & 0o777).toString(8), '600');
  const again = new TaskProfiles({ contours: t.contours, enabled: true });
  assert.equal(fs.readFileSync(path.join(t.dir, 'defs', 'profile.pub'), 'utf8'), pub);
  assert.ok(again.enabled);
});

test('the bot listener: the hook claims with the bot secret, graph-tools takes with the circles bearer only', async () => {
  const t = await make();
  const app = buildBotServer({ inbox: null, token: 'bot-secret', deliver: async () => {}, taskProfiles: t.tp, circlesBearer: () => 'circles-bearer' });
  const claim = (auth) => app.inject({ method: 'POST', url: '/internal/profiles/claim', headers: { authorization: `Bearer ${auth}` }, payload: { sessionKey: 'agent:main:hook:gmail:1', toolName: 'graph-tools__recall', params: { terms: ['x'] } } });
  assert.equal((await claim('circles-bearer')).statusCode, 401);
  assert.equal((await claim('bot-secret')).statusCode, 200);
  const take = (auth) => app.inject({ method: 'POST', url: PROFILES_TAKE_PATH, headers: { authorization: `Bearer ${auth}` }, payload: { tool: 'recall', args: { terms: ['x'] } } });
  assert.equal((await take('bot-secret')).statusCode, 401, 'the assistant\'s secret cannot take a token');
  const r = await take('circles-bearer');
  assert.equal(r.statusCode, 200);
  assert.equal(verify(t.dir, r.json().token).profile, 'inbound');
  assert.equal((await take('circles-bearer')).statusCode, 403);
  const off = buildBotServer({ inbox: null, token: 'bot-secret', deliver: async () => {}, circlesBearer: () => '' });
  assert.equal((await off.inject({ method: 'POST', url: PROFILES_TAKE_PATH, headers: { authorization: 'Bearer ' }, payload: {} })).statusCode, 401);
});

// ── the plugin's hook ────────────────────────────────────────────────────────────────────────────
async function loadPlugin (port, on) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-plugin-tp-'));
  const sdk = path.join(dir, 'node_modules', 'openclaw');
  fs.mkdirSync(sdk, { recursive: true });
  fs.writeFileSync(path.join(sdk, 'package.json'), JSON.stringify({ name: 'openclaw', type: 'module', exports: { './plugin-sdk/plugin-entry': './plugin-entry.js' } }));
  fs.writeFileSync(path.join(sdk, 'plugin-entry.js'), 'export const definePluginEntry = (e) => e;\n');
  fs.copyFileSync(new URL('../openclaw-plugin/suslik-cards/index.js', import.meta.url), path.join(dir, 'index.js'));
  fs.writeFileSync(path.join(dir, 'package.json'), JSON.stringify({ type: 'module' }));
  fs.writeFileSync(path.join(dir, 'token'), 'tok');
  process.env.SUSLIK_CARDS_URL = `http://127.0.0.1:${port}`;
  process.env.SUSLIK_NOTIFY_TOKEN_FILE = path.join(dir, 'token');
  if (on) process.env.SUSLIK_TASK_PROFILES = 'on'; else delete process.env.SUSLIK_TASK_PROFILES;
  const entry = (await import(`${pathToFileURL(path.join(dir, 'index.js')).href}?${Date.now()}`)).default;
  const hooks = [];
  entry.register({ registerTool () {}, registerInteractiveHandler () {}, on (name, fn) { if (name === 'before_tool_call') hooks.push(fn); } });
  delete process.env.SUSLIK_TASK_PROFILES;
  return { count: hooks.length, hook: async (event, ctx) => { for (const h of hooks) { const r = await h(event, ctx); if (r) return r; } return undefined; } };
}

test('the plugin claims every memory read for its task, blocks what the gateway refuses, and fails closed', async (t) => {
  const seen = [];
  const srv = http.createServer((req, res) => {
    let b = '';
    req.on('data', (c) => { b += c; });
    req.on('end', () => {
      const j = JSON.parse(b);
      seen.push({ url: req.url, ...j });
      res.setHeader('content-type', 'application/json');
      if (req.url === '/internal/memory/claim') return res.end(JSON.stringify({ ok: true }));
      res.end(JSON.stringify(j.toolName.startsWith('graphiti__') ? { ok: false, reason: WORDS.refused } : { ok: true }));
    });
  });
  await new Promise((r) => srv.listen(0, '127.0.0.1', r));
  t.after(() => srv.close());
  const off = await loadPlugin(srv.address().port, false);
  const on = await loadPlugin(srv.address().port, true);
  assert.equal(on.count, off.count + 1, 'one more hook, only when task profiles are on');
  const ctx = { sessionKey: 'agent:main:hook:gmail:1', requester: { channel: 'telegram', senderIsOwner: true, senderId: 'x' } };
  assert.equal(await on.hook({ toolName: 'graph-tools__recall', params: { terms: ['x'] } }, ctx), undefined);
  assert.deepEqual(await on.hook({ toolName: 'graphiti__search_memory_facts', params: { query: 'x' } }, ctx), { block: true, blockReason: WORDS.refused });
  assert.equal(await on.hook({ toolName: 'exec', params: {} }, ctx), undefined);
  const claims = seen.filter((s) => s.url === '/internal/profiles/claim');
  assert.equal(claims.length, 2, 'only memory tools are claimed; the memory write is the memory gate\'s');
  assert.deepEqual([claims[0].sessionKey, claims[0].toolName, claims[0].params, claims[0].requester],
    [ctx.sessionKey, 'graph-tools__recall', { terms: ['x'] }, { channel: 'telegram', senderIsOwner: true }]);
  // off: nothing is claimed
  seen.length = 0;
  assert.equal(await off.hook({ toolName: 'graphiti__search_memory_facts', params: {} }, ctx), undefined);
  assert.equal(seen.filter((s) => s.url === '/internal/profiles/claim').length, 0);
  // the gateway down: blocked
  const down = await loadPlugin(1, true);
  const d = await down.hook({ toolName: 'graph-tools__recall', params: {} }, ctx);
  assert.equal(d?.block, true);
  assert.match(d.blockReason, /unreachable/);
});
