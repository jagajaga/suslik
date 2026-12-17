// SPDX-License-Identifier: AGPL-3.0-only
// The Graphs cache against graph-tools' read-only copy (the experimental instance's graph, from which a pass deletes
// the owner's sealed items): a refusal (`not_ready: "copy"`) drops every cached view, an answer from a new pass
// (`copyPass`) drops those of the old one, and in copy mode (GRAPH_READ_ONLY_COPY=1) nothing is cached at all.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { Graphs, GraphsError } from '../src/graphs.js';
import { loadConfig } from './test-config.js';

const REFUSAL = { status: 503, body: { error: 'the copy is not ready', not_ready: 'copy' } };
const tick = () => new Promise((r) => setTimeout(r, 0));
const wait = (ms) => new Promise((r) => setTimeout(r, ms));

/**
 * graph-tools as the gateway sees it: `answer(pathname, nth)` gives `{ status, body }` (default: a 200 naming `pass`, or no
 * pass when it is null); `hold(pathname, nth)` true keeps that call (the nth to that path) open until `release()`. Every call is recorded.
 */
function upstream ({ pass = null, answer = () => null, hold = () => false } = {}) {
  const calls = [];
  const held = [];
  const st = { pass, seq: 0 };
  const fetchImpl = async (url) => {
    const u = new URL(url);
    calls.push(u.pathname + u.search);
    const n = ++st.seq;
    const passNow = st.pass;
    const nth = calls.filter((c) => c.startsWith(u.pathname)).length;
    const a = answer(u.pathname, nth) ?? { status: 200, body: { view: u.pathname.split('/').pop(), n, nodes: [], text: `answer ${n}`, ...(passNow ? { copyPass: passNow } : {}) } };
    if (hold(u.pathname, nth)) await new Promise((r) => held.push(r));
    return new Response(JSON.stringify(a.body), { status: a.status, headers: { 'content-type': 'application/json' } });
  };
  return { calls, fetchImpl, st, release: () => { for (const r of held.splice(0)) r(); }, held };
}

const tmpFile = (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-graphs-copy-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return path.join(dir, 'graphs-cache.json');
};
const notReady = (e) => e instanceof GraphsError && e.status === 503 && e.extra.not_ready === 'copy';

test('GRAPH_READ_ONLY_COPY=1 turns copy mode on; anything else leaves it off', () => {
  assert.equal(loadConfig({ GRAPH_READ_ONLY_COPY: '1' }).graphTools.readOnlyCopy, true);
  assert.equal(loadConfig({}).graphTools.readOnlyCopy, false);
  assert.equal(loadConfig({ GRAPH_READ_ONLY_COPY: '0' }).graphTools.readOnlyCopy, false);
});

test('not_ready drops every cached view, in memory and in the file; nothing stale is served after it', async (t) => {
  const file = tmpFile(t);
  let now = 1_000_000;
  let ready = true;
  const up = upstream({ pass: 'p1', answer: () => (ready ? null : REFUSAL) });
  const g = new Graphs({ url: 'http://g', fetchImpl: up.fetchImpl, now: () => now, file, saveDelayMs: 5 });
  await g.get('issues', {});
  await g.get('network', { limit: '250' });
  await g.get('pulse', {});
  await wait(30);
  assert.ok(fs.existsSync(file), 'kept views were written');
  assert.equal(g.cache.size, 3);

  ready = false;                                        // a pass is running: the copy refuses every route
  now += 11 * 60_000;                                   // network is past its life: served stale, refreshed behind
  assert.equal((await g.get('network', { limit: '250' })).stale, true);
  await tick();
  assert.equal(g.cache.size, 0, 'every view dropped from memory');
  assert.equal(fs.existsSync(file), false, 'and from the file');
  // issues and pulse were within their stale day: neither is served now, the refusal reaches the app
  await assert.rejects(g.get('issues', {}), notReady);
  await assert.rejects(g.get('pulse', {}), notReady);
  await assert.rejects(g.get('network', { limit: '250' }), notReady);
  await wait(30);
  assert.equal(fs.existsSync(file), false, 'no write brings them back');

  // a restart of the gateway finds nothing
  const g2 = new Graphs({ url: 'http://g', fetchImpl: up.fetchImpl, now: () => now, file });
  assert.equal(g2.cache.size, 0);
});

test('not_ready from the rebuild after a fix rebuilds nothing more, and a get passes the 503 on', async () => {
  let ready = true;
  const up = upstream({ answer: () => (ready ? null : REFUSAL) });
  const g = new Graphs({ url: 'http://g', fetchImpl: up.fetchImpl });
  for (const v of ['issues', 'pulse', 'health', 'meetings']) await g.get(v, {});
  ready = false;
  const before = up.calls.length;
  g.forget();
  for (let i = 0; i < 10; i += 1) await tick();
  assert.equal(up.calls.length - before, 1, `the first refusal stops the rebuild: ${up.calls.slice(before)}`);
  assert.equal(g.cache.size, 0);
  const e = await g.get('issues', {}).catch((x) => x);
  assert.ok(notReady(e), String(e));
  assert.equal(e.status, 503);
});

test('a load in flight when not_ready arrives is not stored', async () => {
  let ready = true;
  const first = (p, nth) => p === '/graphs/meetings' && nth === 1;
  const up = upstream({ answer: (p, nth) => (ready || first(p, nth) ? null : REFUSAL), hold: first });
  const g = new Graphs({ url: 'http://g', fetchImpl: up.fetchImpl });
  const slow = g.get('meetings', {});                  // on its way, built before the refusal
  await tick();
  ready = false;
  await assert.rejects(g.get('health', {}), notReady);
  // a request after the refusal does not wait on the load from before it: it asks, and is refused
  const after = g.get('meetings', {}).then(() => 'the answer from before the refusal', (e) => e);
  await tick();
  up.release();
  await slow;
  assert.ok(notReady(await after));
  assert.equal(g.cache.size, 0, 'the answer from before the refusal is not kept');
  ready = true;
  await g.get('meetings', {});
  assert.equal(up.calls.filter((c) => c === '/graphs/meetings').length, 3, 'asked again');
});

test('an answer from a new copyPass discards every entry of the old pass', async (t) => {
  const file = tmpFile(t);
  const up = upstream({ pass: 'p1' });
  const g = new Graphs({ url: 'http://g', fetchImpl: up.fetchImpl, file, saveDelayMs: 5 });
  await g.get('issues', {});
  await g.get('pulse', {});
  assert.equal(g.cache.size, 2);
  up.st.pass = 'p2';                                    // a pass sealed something and graph-tools rebuilt
  g.forget = () => assert.fail('not a registry fix');
  await g.get('network', { limit: '60' });
  assert.deepEqual([...g.cache.values()].map((e) => [e.view, e.pass]), [['network', 'p2']]);
  const issues = await g.get('issues', {});
  assert.notEqual(issues.text, 'answer 1', 'the old pass\'s issues are never served');
  assert.equal(up.calls.filter((c) => c === '/graphs/issues').length, 2);
  await wait(30);
  const kept = JSON.parse(fs.readFileSync(file, 'utf8')).entries;
  assert.ok(Object.values(kept).every((e) => e.pass === 'p2'), JSON.stringify(kept));
});

test('a load in flight across a pass change is not stored, nor shown once its pass is known to be over', async () => {
  const up = upstream({ pass: 'p1', hold: (p, nth) => p === '/graphs/meetings' && nth === 1 });
  const g = new Graphs({ url: 'http://g', fetchImpl: up.fetchImpl });
  await g.get('health', {});
  const slow = g.get('meetings', {});                  // built after p1, answered late
  await tick();
  up.st.pass = 'p2';
  await g.get('issues', {});                            // the first answer of p2
  up.release();
  const late = await slow.catch((e) => e);
  assert.ok(notReady(late), `an answer of the pass that is over is refused: ${JSON.stringify(late)}`);
  assert.deepEqual([...g.cache.values()].map((e) => e.view), ['issues'], 'p1 answers are gone and the late one is not kept');
  assert.equal(g.pass, 'p2', 'the late answer does not take the pass back');
  await g.get('meetings', {});
  assert.equal(up.calls.filter((c) => c === '/graphs/meetings').length, 2, 'asked again');
});

test('copy mode writes no cache file, reads none, and removes one left from before', async (t) => {
  const file = tmpFile(t);
  const old = { version: 1, entries: { 'issues?': { at: Date.now(), view: 'issues', q: {}, body: { view: 'issues', text: 'sealed fact' } } } };
  fs.writeFileSync(file, JSON.stringify(old));
  fs.writeFileSync(`${file}.123.tmp`, JSON.stringify(old));
  const up = upstream({ pass: 'p1' });
  const g = new Graphs({ url: 'http://g', fetchImpl: up.fetchImpl, file, saveDelayMs: 5, readOnlyCopy: true });
  assert.equal(g.cache.size, 0, 'not read');
  assert.equal(fs.existsSync(file), false, 'removed at start');
  assert.equal(fs.existsSync(`${file}.123.tmp`), false, 'a half-written one too');
  const a = await g.get('issues', {});
  assert.notEqual(a.text, 'sealed fact');
  await g.get('network', { limit: '250' });
  g.forget();
  await wait(30);
  assert.equal(fs.existsSync(file), false, 'never written');
  assert.deepEqual(fs.readdirSync(path.dirname(file)), []);
});

test('copy mode serves no cached and no stale answer, every request asks again; peek is null', async () => {
  let now = 1_000_000;
  const up = upstream({ pass: 'p1' });
  const g = new Graphs({ url: 'http://g', fetchImpl: up.fetchImpl, now: () => now, readOnlyCopy: true });
  const first = await g.get('pulse', {});
  const second = await g.get('pulse', {});             // well within its 30 minutes
  assert.equal(up.calls.length, 2, 'a second request asks again');
  assert.notEqual(second.n, first.n);
  now += 31 * 60_000;
  const third = await g.get('pulse', {});
  assert.equal(third.stale, false);
  assert.equal(up.calls.length, 3, 'never a stale answer from here');
  assert.equal(g.cache.size, 0);
  // identical requests on their way at once are one call
  const [x, y] = await Promise.all([g.get('health', {}), g.get('health', {})]);
  assert.equal(x.n, y.n);
  assert.equal(up.calls.length, 4);

  assert.equal(g.peek('health'), null);
  await tick();
  assert.equal(up.calls.length, 4, 'peek asks nothing: the caller asks with get');
  // the main instance still peeks
  const main = new Graphs({ url: 'http://g', fetchImpl: upstream().fetchImpl });
  await main.get('health', {});
  assert.ok(main.peek('health'));
});

test('the gateway hands the mode to Graphs (src/main.js)', () => {
  const main = fs.readFileSync(new URL('../src/main.js', import.meta.url), 'utf8');
  const made = main.match(/new Graphs\(\{[^;]*\}\);/s)?.[0] || '';
  assert.match(made, /readOnlyCopy: config\.graphTools\.readOnlyCopy/);
});

test('copy mode refuses a 200 that names no copyPass: 503, nothing cached', async () => {
  const up = upstream({ pass: null });
  const g = new Graphs({ url: 'http://g', fetchImpl: up.fetchImpl, readOnlyCopy: true });
  await assert.rejects(g.get('issues', {}), notReady);
  assert.equal(g.cache.size, 0);
  // the main instance takes such answers as before
  const main = new Graphs({ url: 'http://g', fetchImpl: up.fetchImpl });
  assert.equal((await main.get('issues', {})).view, 'issues');
});
