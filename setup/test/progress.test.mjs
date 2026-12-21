// SPDX-License-Identifier: AGPL-3.0-only
import assert from 'node:assert/strict';
import { after, test } from 'node:test';
import { PROGRESS_KEYS_RETRY_MS, PROGRESS_LATE_CAUSES, progressStopped, PROGRESS_LATE_MS, PROGRESS_TEXT, progressInputFromNote, progressModel, renderProgress, PROGRESS_SIGNIN } from '../src/progress.js';

const MIN = 60000;
const T0 = 1_800_000_000_000;
const STEP_IDS = ['boot', 'docker', 'fetch', 'certificate', 'install', 'database', 'assistant', 'suslik'];
const steps = (states) => STEP_IDS.map((id, i) => ({ id, state: states[i] || 'pending' }));
const status = (body) => ({ type: 'status', http: 200, body: { failed: null, action: null, done: false, result: null, ...body } });
const server = { type: 'server', id: '1', name: 'suslik-203-0-113-7', host: '203.0.113.7' };
const start = (mode = 'cloud') => progressModel(null, { type: 'start', mode, provider: 'hetzner' }, T0);
const row = (m, id) => m.rows.find((r) => r.id === id);

test('maps contract steps to labelled rows', () => {
  let m = progressModel(start(), server, T0);
  m = progressModel(m, status({ steps: [...steps(['done', 'done', 'running']), { id: 'telegram' }] }), T0 + 1000);
  assert.deepEqual(m.rows.map((r) => r.id), ['created', ...STEP_IDS.slice(0, 8), 'telegram']);
  assert.equal(row(m, 'created').label, 'Server created');
  assert.equal(row(m, 'boot').label, 'Booting');
  assert.equal(row(m, 'fetch').label, 'Fetching Suslik');
  assert.equal(row(m, 'certificate').label, 'Secure address');
  assert.equal(row(m, 'suslik').label, 'Suslik server ready');
  assert.equal(row(m, 'fetch').state, 'running');
  assert.equal(row(m, 'docker').state, 'done');
  assert.equal(row(m, 'install').state, 'pending');
  assert.equal(row(m, 'telegram').label, 'telegram');
  assert.equal(progressModel(null, { type: 'start', mode: 'linux' }, T0).rows.some((r) => r.id === 'created'), false);
});

test('before any answer: one waiting row with elapsed minutes, polling every 5 s', () => {
  let m = progressModel(start(), server, T0);
  m = progressModel(m, { type: 'tick' }, T0 + 3 * MIN + 5000);
  assert.deepEqual(m.rows.map((r) => r.id), ['created', 'waiting']);
  assert.equal(row(m, 'waiting').label, 'Waiting for the server to answer');
  assert.equal(row(m, 'waiting').elapsed, 3);
  assert.equal(m.pollEveryMs, 5000);
  assert.equal(m.failure, null);
  m = progressModel(m, { type: 'netError' }, T0 + 4 * MIN);
  assert.equal(m.failure, null);
});

test('unreachable for 20 minutes fails with delete offer', () => {
  let m = progressModel(start(), server, T0);
  m = progressModel(m, { type: 'tick' }, T0 + 19 * MIN);
  assert.equal(m.failure, null);
  m = progressModel(m, { type: 'tick' }, T0 + 20 * MIN);
  assert.equal(m.failure.message, 'The server has not answered for 20 minutes.');
  assert.equal(m.failure.serverName, 'suslik-203-0-113-7');
  assert.equal(m.failure.consoleUrl, 'https://console.hetzner.cloud/');
  assert.deepEqual(m.failure.actions, ['again', 'delete', 'keep']);
  assert.equal(m.pollEveryMs, 0);
  const d = progressModel(progressModel(null, { type: 'start', mode: 'cloud', provider: 'digitalocean' }, T0), server, T0);
  assert.equal(progressModel(d, { type: 'tick' }, T0 + 21 * MIN).failure.consoleUrl, 'https://cloud.digitalocean.com/droplets');
  const l = progressModel(progressModel(null, { type: 'start', mode: 'linux' }, T0), server, T0);
  assert.deepEqual(progressModel(l, { type: 'tick' }, T0 + 21 * MIN).failure.actions, []);
});

test('network errors after the first answer are reconnecting, not failure', () => {
  let m = progressModel(start(), server, T0);
  m = progressModel(m, status({ steps: steps(['done', 'done', 'done', 'done', 'running']) }), T0 + MIN);
  m = progressModel(m, { type: 'netError' }, T0 + 2 * MIN);
  assert.equal(m.reconnecting, true);
  assert.equal(m.failure, null);
  assert.equal(row(m, 'install').state, 'running');
  m = progressModel(m, { type: 'status', http: 502, body: null }, T0 + 10 * MIN);
  assert.equal(m.failure, null);
  m = progressModel(m, status({ steps: steps(['done', 'done', 'done', 'done', 'running']) }), T0 + 11 * MIN);
  assert.equal(m.reconnecting, false);
  m = progressModel(m, { type: 'netError' }, T0 + 12 * MIN);
  m = progressModel(m, { type: 'tick' }, T0 + 31 * MIN - 1);
  assert.equal(m.failure, null);
  m = progressModel(m, { type: 'tick' }, T0 + 31 * MIN);
  assert.equal(m.failure.kind, 'unanswered');
});

test('a failed step shows its log tail and delete/keep', () => {
  const failed = { step: 'install', message: 'compose up failed', log_tail: 'line 1\nline 2 [hidden]' };
  let m = progressModel(start(), server, T0);
  m = progressModel(m, status({ steps: steps(['done', 'done', 'done', 'done', 'failed']), failed }), T0 + MIN);
  assert.equal(m.failure.step, 'install');
  assert.equal(m.failure.message, 'Compose up failed', 'a sentence: a capital first letter, the rest as the server wrote it');
  assert.equal(m.failure.logTail, 'line 1\nline 2 [hidden]');
  assert.deepEqual(m.failure.actions, ['retry', 'delete']);
  assert.equal(m.pollEveryMs, 0);
  const l = progressModel(progressModel(null, { type: 'start', mode: 'linux' }, T0), server, T0);
  const lm = progressModel(l, status({ steps: steps(['done']), failed }), T0 + MIN);
  assert.deepEqual(lm.failure.actions, ['retry']);
  assert.match(lm.failure.hint, /run the command again/);
});

test('on the Linux path a failed step keeps polling, so running the command again reaches the page', () => {
  // v1.0.0-rc2 fresh install: the rerun finished setup, the page sat on the old failure until Try again
  const failed = { step: 'install', message: 'the key was refused', log_tail: '' };
  let m = progressModel(progressModel(null, { type: 'start', mode: 'linux' }, T0), server, T0);
  m = progressModel(m, status({ steps: steps(['done', 'done', 'done', 'done', 'failed']), failed }), T0 + MIN);
  assert.equal(m.failure.kind, 'step');
  assert.equal(m.pollEveryMs, 10000);
  m = progressModel(m, status({ steps: steps(['done', 'done', 'done', 'done', 'running']) }), T0 + 2 * MIN);
  assert.equal(m.failure, null);
  assert.equal(m.pollEveryMs, 3000);
  const result = { server_url: 'https://203-0-113-7.sslip.io', pair_code: 'ABCD2345' };
  m = progressModel(m, status({ steps: steps(Array(8).fill('done')), done: true, result }), T0 + 3 * MIN);
  assert.deepEqual(m.done, result);
  assert.equal(m.pollEveryMs, 0);
});

test("the server's failure message is shown as a sentence, word for word after its first letter", () => {
  for (const [given, shown] of [
    ['the Anthropic API key was refused (HTTP 401): check it and enter it again', 'The Anthropic API key was refused (HTTP 401): check it and enter it again'],
    ['Already one.', 'Already one.'], ['[Errno 28] No space left', '[Errno 28] No space left'], ['', ''],
  ]) {
    const m = progressModel(progressModel(start(), server, T0), status({ steps: steps(['done', 'failed']), failed: { step: 'docker', message: given, log_tail: '' } }), T0 + MIN);
    assert.equal(m.failure.message, shown);
  }
});

test('403 and 410 have their own messages', () => {
  const m = progressModel(start(), server, T0);
  const a = progressModel(m, { type: 'status', http: 403, body: null }, T0 + 1);
  assert.equal(a.failure.message, 'The server refused the setup code.');
  const b = progressModel(m, { type: 'status', http: 410, body: null }, T0 + 1);
  assert.match(b.failure.message, /^This setup is finished and its result was already collected \(an app connected, or a day passed\)\./);
  assert.match(b.failure.message, /owner credentials/);
  assert.equal(a.pollEveryMs, 0);
  assert.notEqual(a.failure.message, b.failure.message);
});

test('a cloud server that refuses the setup code can be deleted from the page', () => {
  const m = progressModel(progressModel(null, { type: 'start', mode: 'cloud', provider: 'hetzner' }, T0), server, T0);
  const a = progressModel(m, { type: 'status', http: 403, body: null }, T0 + 1);
  assert.deepEqual(a.failure.actions, ['delete']);
  assert.equal(a.failure.consoleUrl, 'https://console.hetzner.cloud/');
  const l = progressModel(progressModel(null, { type: 'start', mode: 'linux' }, T0), server, T0);
  assert.deepEqual(progressModel(l, { type: 'status', http: 403, body: null }, T0 + 1).failure.actions, []);
});

test('a slow step warns but does not fail', () => {
  let m = progressModel(start(), server, T0);
  m = progressModel(m, status({ steps: steps(['done', 'done', 'running']) }), T0 + MIN);
  m = progressModel(m, status({ steps: steps(['done', 'done', 'running']) }), T0 + 31 * MIN);
  assert.equal(m.slow, null);
  m = progressModel(m, status({ steps: steps(['done', 'done', 'running']) }), T0 + 31 * MIN + 1);
  assert.equal(m.slow, 'This is taking longer than usual.');
  assert.equal(m.failure, null);
  assert.ok(m.pollEveryMs > 0);
  m = progressModel(m, status({ steps: steps(['done', 'done', 'done', 'running']) }), T0 + 32 * MIN);
  assert.equal(m.slow, null);
});

test('sign-in action is carried with its fields; a paste field only when needs_code', () => {
  const act = { kind: 'sign-in', provider: 'claude-subscription', url: 'https://claude.ai/x', user_code: null, needs_code: true, expires: 1 };
  let m = progressModel(start(), server, T0);
  m = progressModel(m, status({ steps: steps(['done']), action: act }), T0 + MIN);
  assert.deepEqual(m.action, act);
  const waiting = steps(['done', 'done', 'done', 'done', 'done', 'done', 'running']);
  m = progressModel(m, status({ steps: waiting, action: act }), T0 + MIN);
  assert.equal(row(m, 'assistant').label, 'Waiting for Claude sign-in');
  m = progressModel(m, status({ steps: steps(['done']), action: null }), T0 + 2 * MIN);
  assert.equal(m.action, null);
});

test('try again clears the failure and polls again', () => {
  const failed = { step: 'install', message: 'x', log_tail: '' };
  let m = progressModel(start(), server, T0);
  m = progressModel(m, status({ steps: steps(['done', 'done', 'done', 'done', 'failed']), failed }), T0 + MIN);
  m = progressModel(m, { type: 'retrying' }, T0 + 2 * MIN);
  assert.equal(m.failure, null);
  assert.ok(m.pollEveryMs > 0);
});

test('done with result moves to the done screen exactly once', () => {
  const result = { server_url: 'https://203-0-113-7.sslip.io', pair_code: 'ABCD2345' };
  let m = progressModel(start(), server, T0);
  m = progressModel(m, status({ steps: steps(Array(8).fill('done')), done: true, result }), T0 + MIN);
  assert.deepEqual(m.done, result);
  assert.equal(m.doneEntered, true);
  assert.equal(m.pollEveryMs, 0);
  m = progressModel(m, status({ steps: steps(Array(8).fill('done')), done: true, result }), T0 + 2 * MIN);
  assert.equal(m.doneEntered, false);
  assert.deepEqual(m.done, result);
  m = progressModel(m, { type: 'status', http: 410, body: null }, T0 + 3 * MIN);
  assert.equal(m.failure, null);
  assert.deepEqual(m.done, result);
});

test('deleted and delete errors', () => {
  let m = progressModel(start(), server, T0);
  const e = progressModel(m, { type: 'deleteError' }, T0 + 1);
  assert.deepEqual(e.deleteError, { serverName: 'suslik-203-0-113-7', consoleUrl: 'https://console.hetzner.cloud/' });
  m = progressModel(m, { type: 'deleted' }, T0 + 1);
  assert.equal(m.deleted, true);
  assert.equal(m.pollEveryMs, 0);
  assert.equal(progressModel(m, { type: 'tick' }, T0 + 30 * MIN).failure, null);
});

test('progressInputFromNote adapts the gate notes', () => {
  const body = new TextEncoder().encode('{"done":false}');
  assert.deepEqual(progressInputFromNote({ kind: 'status', status: 200, body }), { type: 'status', http: 200, body: { done: false } });
  assert.deepEqual(progressInputFromNote({ kind: 'status', status: 403, body: new Uint8Array() }), { type: 'status', http: 403, body: null });
  assert.deepEqual(progressInputFromNote({ kind: 'serverKnown', id: '1', name: 'n', host: '' }), { type: 'server', id: '1', name: 'n', host: '' });
  assert.deepEqual(progressInputFromNote({ kind: 'deleted' }), { type: 'deleted' });
  assert.deepEqual(progressInputFromNote({ kind: 'providerError', op: 7, status: 500, body: new Uint8Array() }), { type: 'deleteError' });
  assert.equal(progressInputFromNote({ kind: 'providerError', op: 4, status: 500 }), null);
  assert.equal(progressInputFromNote({ kind: 'posted', op: 'retry', status: 204 }), null);
});

test('prev is never mutated', () => {
  const m = progressModel(start(), server, T0);
  const snap = structuredClone(m);
  progressModel(m, status({ steps: steps(['running']) }), T0 + 1);
  assert.deepEqual(m, snap);
});

test('renderProgress exposes the contract test ids and posts retry (fake DOM)', () => {
  class El {
    constructor(tag) { this.tag = tag; this.children = []; this.attrs = {}; this.textContent = ''; this.value = ''; }
    setAttribute(k, v) { this.attrs[k] = v; }
    append(...k) { this.children.push(...k); }
    get lastElementChild() { return this.children.at(-1); }
    replaceChildren(...k) { this.children = k; }
    walk(f) { f(this); this.children.forEach((c) => c.walk(f)); }
  }
  const doc = { createElement: (t) => new El(t) };
  const calls = [];
  let push;
  const deps = {
    document: doc, mode: 'cloud', provider: 'hetzner', now: () => T0,
    api: { tick() { calls.push('tick'); }, retry() { calls.push('retry'); }, deleteServer() { calls.push('delete'); }, sendSigninCode(t) { calls.push('code:' + t); }, serverShown(h) { calls.push('shown:' + h); } },
    ui: { button(label, fn) { const b = new El('button'); b.textContent = label; b.fn = fn; return b; } },
    links: { safeLink: (u) => (u.startsWith('https://claude.ai/') || u.startsWith('https://console.') ? u : null), anchor: (t, u) => { const a = new El('a'); a.textContent = t; a.url = u; return a; } },
    clearResume() { calls.push('clear'); },
    subscribe(cb) { push = cb; return () => { push = null; }; },
    onDone(r) { calls.push('done'); },
  };
  const view = renderProgress(null, deps);
  const ids = () => { const out = {}; view.element.walk((e) => { if (e.attrs['data-testid']) out[e.attrs['data-testid']] = e; }); return out; };
  push({ kind: 'serverKnown', id: '1', name: 'suslik-203-0-113-7', host: '203.0.113.7' });
  assert.equal(ids()['server-address'].textContent, '203.0.113.7');
  assert.deepEqual(calls, ['shown:203.0.113.7']);
  const enc = (o) => new TextEncoder().encode(JSON.stringify(o));
  const act = { kind: 'sign-in', url: 'https://claude.ai/x?state=0123456789abcdef', user_code: null, needs_code: true };
  push({ kind: 'status', status: 200, body: enc({ steps: steps(['done', 'running']), failed: null, action: act, done: false, result: null }) });
  assert.equal(ids()['progress-step-docker'].attrs['data-state'], 'running');
  assert.ok(ids()['signin-url'] && ids()['signin-paste'] && ids()['signin-send']);
  assert.equal(ids()['signin-user-code'], undefined);
  ids()['signin-paste'].value = ' Code_123#0123456789abcdef ';
  ids()['signin-send'].fn();
  assert.ok(calls.includes('code:Code_123#0123456789abcdef'));
  push({ kind: 'status', status: 200, body: enc({ steps: steps(['done', 'failed']), failed: { step: 'docker', message: 'boom', log_tail: 'tail' }, action: null, done: false, result: null }) });
  assert.equal(ids()['failure-step'].textContent, 'Installing Docker');
  assert.equal(ids()['failure-log'].textContent, 'tail');
  assert.equal(ids()['signin-url'], undefined);
  ids()['failure-retry'].fn();
  assert.ok(calls.includes('retry'));
  assert.equal(ids().failure, undefined);
  view.dispose();
  assert.equal(push, null);
});

test('try again after a long pause is not a false unanswered failure', () => {
  let m = progressModel(start(), server, T0);
  m = progressModel(m, status({ steps: steps(['done', 'failed']), failed: { step: 'docker', message: 'x', log_tail: '' } }), T0 + MIN);
  m = progressModel(m, { type: 'retrying' }, T0 + 26 * MIN);
  assert.equal(m.failure, null);
  assert.ok(m.pollEveryMs > 0);
});

test('keep it after unanswered polls slowly and recovers when the server answers', () => {
  let m = progressModel(start(), server, T0);
  m = progressModel(m, { type: 'tick' }, T0 + 20 * MIN);
  assert.equal(m.failure.kind, 'unanswered');
  m = progressModel(m, { type: 'keep' }, T0 + 21 * MIN);
  assert.equal(m.failure, null);
  assert.equal(m.pollEveryMs, 60000);
  m = progressModel(m, { type: 'tick' }, T0 + 60 * MIN);
  assert.equal(m.failure, null);
  m = progressModel(m, status({ steps: steps(['done']) }), T0 + 61 * MIN);
  assert.equal(row(m, 'boot').state, 'done');
  assert.equal(m.pollEveryMs, 3000);
});

test('the slow clock starts at the step start time when given', () => {
  const s = steps(['done', 'running']);
  s[1].started = T0 / 1000 - 31 * 60;
  const m = progressModel(progressModel(start(), server, T0), status({ steps: s }), T0);
  assert.equal(m.slow, 'This is taking longer than usual.');
});

test('deleting clears an earlier delete error; sub-minute wait reads <1 min in the view model', () => {
  let m = progressModel(start(), server, T0);
  m = progressModel(m, { type: 'deleteError' }, T0 + 1);
  m = progressModel(m, { type: 'deleting' }, T0 + 2);
  assert.equal(m.deleteError, null);
  assert.equal(m.deleting, true);
  m = progressModel(m, { type: 'deleteError' }, T0 + 3);
  assert.equal(m.deleting, false);
  assert.ok(m.deleteError);
});

const liveViews = [];
after(() => liveViews.forEach((v) => v.dispose()));

function fakeView(mode, extra = {}) {
  class El {
    constructor(tag) { this.tag = tag; this.children = []; this.attrs = {}; this.textContent = ''; this.value = ''; }
    setAttribute(k, v) { this.attrs[k] = v; }
    append(...k) { this.children.push(...k); }
    get lastElementChild() { return this.children.at(-1); }
    replaceChildren(...k) { this.children = k; }
    walk(f) { f(this); this.children.forEach((c) => c.walk(f)); }
  }
  const calls = [];
  let push;
  const deps = {
    document: { createElement: (t) => new El(t) }, mode, provider: 'hetzner', now: () => T0,
    api: { tick() {}, retry() {}, deleteServer() { calls.push('delete'); }, sendSigninCode() {}, serverShown() {} },
    ui: { button(label, fn) { const b = new El('button'); b.textContent = label; b.fn = fn; return b; } },
    links: { safeLink: (u) => (u.startsWith('https://claude.ai/') ? u : null), anchor: (t, u) => { const a = new El('a'); a.textContent = t; a.url = u; return a; } },
    clearResume() { calls.push('clear'); },
    sendLinuxAnswers() { calls.push('answers'); },
    subscribe(cb) { push = cb; return () => {}; },
    ...extra,
  };
  const view = renderProgress(null, deps);
  liveViews.push(view);
  const ids = () => { const out = {}; const texts = []; view.element.walk((e) => { if (e.attrs['data-testid']) out[e.attrs['data-testid']] = e; if (e.textContent) texts.push(e.textContent); }); out.texts = texts; return out; };
  const enc = (o) => new TextEncoder().encode(JSON.stringify(o));
  const st = (action) => push({ kind: 'status', status: 200, body: enc({ steps: steps(['done']), failed: null, action, done: false, result: null }) });
  return { calls, ids, st, note: (n) => push(n), view };
}

test('an unsafe sign-in url is dropped; user_code shows with a copy button', () => {
  const v = fakeView('cloud');
  v.st({ kind: 'sign-in', url: 'https://evil.example/x', user_code: 'WXYZ-1234', needs_code: false });
  assert.equal(v.ids()['signin-url'], undefined);
  assert.equal(v.ids()['signin-user-code'].textContent, 'WXYZ-1234');
  assert.ok(v.ids().texts.includes('Copy code'));
  assert.equal(v.ids()['signin-paste'], undefined);
  v.st({ kind: 'sign-in', url: 'https://claude.ai/x', user_code: null, needs_code: false });
  assert.equal(v.ids()['signin-url'].url, 'https://claude.ai/x');
  assert.equal(v.ids()['signin-user-code'], undefined);
});

// The Claude sign-in sat under the progress as a bare link and a box: it now has a heading, says setup waits
// for it, and says what opens, what to click and what to paste, in three steps.
test('the Claude sign-in is a titled box with three plain steps around the link and the paste box', () => {
  const v = fakeView('cloud');
  v.st({ kind: 'sign-in', url: 'https://claude.ai/oauth/authorize?code=true', user_code: null, needs_code: true });
  const ids = v.ids();
  const box = ids['signin-box'];
  assert.ok(box);
  assert.equal(box.children[0].textContent, 'Sign in with your Claude account');
  assert.deepEqual(ids['signin-steps'].children.map((li) => li.textContent), PROGRESS_SIGNIN.pasteSteps);
  assert.equal(PROGRESS_SIGNIN.pasteSteps.length, 3);
  const order = box.children.map((c) => c.attrs['data-testid'] ?? c.tag);
  assert.ok(order.indexOf('signin-steps') < order.indexOf('signin-url'));
  assert.ok(ids['signin-paste'] && ids['signin-send']);
  assert.match(PROGRESS_SIGNIN.pasteSteps.join(' '), /new tab.*Authorize.*Copy all of it.*Come back to this tab, paste/);
  v.st({ kind: 'sign-in', url: 'https://claude.ai/x', user_code: 'WXYZ-1234', needs_code: false });
  assert.deepEqual(v.ids()['signin-steps'].children.map((li) => li.textContent), PROGRESS_SIGNIN.codeSteps);
});

test('the linux answers action sends once per appearance, shows progress and an error', () => {
  const v = fakeView('linux');
  v.st({ kind: 'answers' });
  v.st({ kind: 'answers' });
  assert.deepEqual(v.calls, ['answers']);
  assert.ok(v.ids().texts.includes('Sending your answers…'));
  v.note({ kind: 'providerError', op: 9, status: 400, body: new Uint8Array() });
  assert.ok(v.ids().texts.some((t) => t.startsWith('Could not send your answers')));
  v.st({ kind: 'answers' });
  assert.deepEqual(v.calls, ['answers']);
  v.st(null);
  v.st({ kind: 'answers' });
  assert.deepEqual(v.calls, ['answers', 'answers']);
});

test('a lost or 5xx answers upload is sent again after a backoff', () => {
  let t = T0;
  const v = fakeView('linux', { now: () => t });
  v.st({ kind: 'answers' });
  v.note({ kind: 'providerError', op: 'linuxAnswers', status: 0, body: new Uint8Array() });
  assert.ok(v.ids().texts.some((x) => x.startsWith('Could not reach the server with your answers')));
  v.st({ kind: 'answers' });
  assert.deepEqual(v.calls, ['answers']);
  t += 3000;
  v.st({ kind: 'answers' });
  assert.deepEqual(v.calls, ['answers', 'answers']);
  assert.ok(v.ids().texts.includes('Sending your answers…'));
  v.note({ kind: 'providerError', op: 'linuxAnswers', status: 503, body: new Uint8Array() });
  t += 3000;
  v.st({ kind: 'answers' });
  assert.equal(v.calls.length, 2); // the backoff doubled
  t += 3000;
  v.st({ kind: 'answers' });
  assert.equal(v.calls.length, 3);
});

test('refused answers show the server\'s words and a way to change them; a fresh gate sends again', () => {
  const changes = [];
  const v = fakeView('linux', { onChangeAnswers: () => changes.push(1) });
  v.st({ kind: 'answers' });
  const body = new TextEncoder().encode(JSON.stringify({ error: 'OWNER_TZ is not a time zone' }));
  v.note({ kind: 'providerError', op: 'linuxAnswers', status: 400, body });
  assert.ok(v.ids().texts.includes('The server did not take your answers: OWNER_TZ is not a time zone'));
  v.ids()['answers-change'].fn();
  assert.deepEqual(changes, [1]);
  v.st({ kind: 'answers' });
  assert.deepEqual(v.calls, ['answers']);
  // main.js rebuilds the gate with the new answers: the server is announced again
  v.note({ kind: 'serverKnown', id: '', name: '', host: '203.0.113.9' });
  v.st({ kind: 'answers' });
  assert.deepEqual(v.calls, ['answers', 'answers']);
  assert.equal(v.ids()['answers-change'], undefined);
  const c = fakeView('cloud');
  c.st({ kind: 'answers' });
  assert.deepEqual(c.calls, []);
});

test('answersAccepted ends the sending notice; clearResume runs once on deleted', () => {
  const v = fakeView('linux');
  v.st({ kind: 'answers' });
  v.note({ kind: 'answersAccepted' });
  assert.equal(v.ids().texts.includes('Sending your answers…'), false);
  v.note({ kind: 'deleted' });
  v.note({ kind: 'deleted' });
  assert.deepEqual(v.calls.filter((c) => c === 'clear'), ['clear']);
});

test('the keys action sends the keys, in both modes, at most every few seconds while asked', () => {
  for (const mode of ['cloud', 'linux']) {
    let t = T0;
    const v = fakeView(mode, { now: () => t, sendKeys() { v.calls.push('keys'); } });
    v.st(null);
    assert.deepEqual(v.calls, []);
    v.st({ kind: 'keys' });
    v.st({ kind: 'keys' });
    assert.deepEqual(v.calls, ['keys']);
    assert.ok(v.ids().texts.includes('Sending your extra keys to your server…'));
    t += PROGRESS_KEYS_RETRY_MS;
    v.st({ kind: 'keys' });
    assert.deepEqual(v.calls, ['keys', 'keys']);
    t += PROGRESS_KEYS_RETRY_MS;
    v.st(null);
    assert.deepEqual(v.calls, ['keys', 'keys']);
    assert.ok(!v.ids().texts.includes('Sending your extra keys to your server…'));
  }
});

// A server that goes silent cannot say what went wrong: the panel names where it stalled and shows
// the last log the page has (run 45667015926: only "has not answered for 20 minutes").
test('a server that never answered: the panel names the wait and shows what the page saw', () => {
  let m = progressModel(start(), server, T0);
  for (let i = 1; i <= 240; i++) m = progressModel(m, { type: 'status', http: 0, body: null }, T0 + i * 5000);
  m = progressModel(m, { type: 'tick' }, T0 + 20 * MIN);
  assert.equal(m.failure.kind, 'unanswered');
  assert.equal(m.failure.message, 'The server has not answered for 20 minutes.');
  assert.equal(m.failure.step, 'waiting');
  assert.equal(m.failure.logTail, [
    '+0:00 Server suslik-203-0-113-7 at 203.0.113.7',
    '+0:05 No answer from the server (240 times, the last at +20:00)',
  ].join('\n'));
});

test('a server that went silent mid-setup: the step its last status showed running, and the page log', () => {
  let m = progressModel(start(), server, T0);
  m = progressModel(m, { type: 'status', http: 0, body: null }, T0 + MIN);
  m = progressModel(m, status({ steps: steps(['done', 'done', 'done', 'running']) }), T0 + 2 * MIN);
  m = progressModel(m, status({ steps: steps(['done', 'done', 'done', 'done', 'running']) }), T0 + 3 * MIN);
  m = progressModel(m, { type: 'status', http: 502, body: null }, T0 + 4 * MIN);
  m = progressModel(m, { type: 'status', http: 0, body: null }, T0 + 5 * MIN);
  m = progressModel(m, { type: 'tick' }, T0 + 23 * MIN);
  assert.equal(m.failure.kind, 'unanswered');
  assert.equal(m.failure.step, 'install');
  assert.equal(m.failure.logTail, [
    '+0:00 Server suslik-203-0-113-7 at 203.0.113.7',
    '+1:00 No answer from the server',
    '+2:00 The server answered',
    '+2:00 Booting: done', '+2:00 Installing Docker: done', '+2:00 Fetching Suslik: done', '+2:00 Secure address: running',
    '+3:00 Secure address: done', '+3:00 Installing: running',
    "+4:00 The server's address answered HTTP 502",
    '+5:00 No answer from the server',
  ].join('\n'));
  // the page's log keeps its newest lines only
  let n = progressModel(start(), server, T0);
  for (let i = 0; i < 60; i++) n = progressModel(n, { type: 'status', http: i % 2 ? 0 : 502, body: null }, T0 + i * 1000);
  assert.equal(n.journal.length, 40);
  assert.equal(n.journal.at(-1).text, 'No answer from the server');
});

test('no step running: the first not done; a failed step\'s log tail wins over the page log', () => {
  let m = progressModel(start(), server, T0);
  m = progressModel(m, status({ steps: steps(['done', 'done', 'done', 'done', 'failed']), failed: { step: 'install', message: 'x', log_tail: 'compose: out of memory' } }), T0 + MIN);
  m = progressModel(m, { type: 'retrying' }, T0 + 2 * MIN);
  m = progressModel(m, status({ steps: steps(['done', 'done', 'done', 'done']) }), T0 + 3 * MIN);
  m = progressModel(m, { type: 'tick' }, T0 + 23 * MIN);
  assert.equal(m.failure.kind, 'unanswered');
  assert.equal(m.failure.step, 'install');
  assert.equal(m.failure.logTail, 'compose: out of memory');
});

test('the silent-server panel carries failure-step and failure-log (fake DOM)', () => {
  class El {
    constructor(tag) { this.tag = tag; this.children = []; this.attrs = {}; this.textContent = ''; this.value = ''; }
    setAttribute(k, v) { this.attrs[k] = v; }
    removeAttribute(k) { delete this.attrs[k]; }
    append(...k) { this.children.push(...k); }
    replaceChildren(...k) { this.children = k; }
    walk(f) { f(this); this.children.forEach((c) => c.walk(f)); }
  }
  let t = T0;
  let push;
  const view = renderProgress(null, {
    document: { createElement: (x) => new El(x) }, mode: 'cloud', provider: 'hetzner', now: () => t,
    api: { tick() {}, retry() {}, deleteServer() {}, sendSigninCode() {}, serverShown() {} },
    ui: { button(label, fn) { const b = new El('button'); b.textContent = label; b.fn = fn; return b; } },
    links: { safeLink: (u) => u, anchor: (x, u) => { const a = new El('a'); a.textContent = x; a.url = u; return a; } },
    clearResume() {}, subscribe(cb) { push = cb; return () => {}; }, onDone() {},
  });
  const ids = () => { const out = {}; view.element.walk((e) => { if (e.attrs['data-testid']) out[e.attrs['data-testid']] = e; }); return out; };
  push({ kind: 'serverKnown', id: '1', name: 'suslik-ab12', host: '203.0.113.7' });
  t = T0 + 5000;
  push({ kind: 'status', status: 0, body: new Uint8Array() });
  t = T0 + 20 * MIN;
  push({ kind: 'status', status: 0, body: new Uint8Array() });
  assert.equal(ids().failure.attrs['data-kind'], 'unanswered');
  assert.equal(ids()['failure-step'].textContent, 'Waiting for an answer');
  assert.equal(ids()['failure-step'].attrs['data-step'], 'waiting');
  assert.equal(ids()['failure-log'].textContent, '+0:00 Server suslik-ab12 at 203.0.113.7\n+0:05 No answer from the server (2 times, the last at +20:00)');
  assert.ok(ids()['failure-delete-server']);
  view.dispose();
});

// A refused key (status failed.retry "answers"): a retry only asks for the answers again, so the page
// asks the person for new ones instead of offering "Try again" (which waited forever on "Sending your answers…").
const KEY_REFUSED = { step: 'install', message: 'the Anthropic API key was refused (HTTP 401): check it and enter it again', log_tail: 'checking the key', retry: 'answers' };

test('a failure whose retry asks for the answers: change them, on Linux and on a cloud server', () => {
  const l = progressModel(progressModel(progressModel(null, { type: 'start', mode: 'linux' }, T0), server, T0),
    status({ steps: steps(['done', 'done', 'done', 'done', 'failed']), failed: KEY_REFUSED }), T0 + MIN);
  assert.equal(l.failure.message, 'The Anthropic API key was refused (HTTP 401): check it and enter it again');
  assert.deepEqual(l.failure.actions, ['answers']);
  assert.equal(l.failure.hint, null);
  // a cloud server keeps going too: new answers go to it (no new server); deleting it stays possible
  const c = progressModel(progressModel(start(), server, T0), status({ steps: steps(['done', 'done', 'done', 'done', 'failed']), failed: KEY_REFUSED }), T0 + MIN);
  assert.deepEqual(c.failure.actions, ['answers', 'delete']);
  assert.equal(c.failure.hint, 'This server stays: enter the key again, or another one, and send it. Or delete the server and start over.');
  const plain = { ...KEY_REFUSED, retry: undefined };
  assert.deepEqual(progressModel(l, status({ steps: steps(['done', 'done', 'done', 'done', 'failed']), failed: plain }), T0 + 2 * MIN).failure.actions, ['retry']);
});

function failedView({ mode = 'linux', ...extra } = {}) {
  const retries = [];
  const changes = [];
  const v = fakeView(mode, { api: { tick() {}, retry() { retries.push(1); }, deleteServer() {}, sendSigninCode() {}, serverShown() {} },
    onChangeAnswers: () => changes.push(1), ...extra });
  const enc = (o) => new TextEncoder().encode(JSON.stringify(o));
  const failedSt = () => v.note({ kind: 'status', status: 200, body: enc({ steps: steps(['done', 'done', 'done', 'done', 'failed']), failed: KEY_REFUSED, action: null, done: false, result: null }) });
  return { ...v, retries, changes, failedSt };
}

test('a refused key: "Change answers", and the fresh gate\'s answers go to the server after one retry', () => {
  const v = failedView();
  v.st({ kind: 'answers' });
  v.note({ kind: 'answersAccepted' });
  v.st(null);
  v.failedSt();
  assert.equal(v.ids()['failure-retry'], undefined);
  v.ids()['failure-change'].fn();
  assert.deepEqual(v.changes, [1]);
  v.failedSt();
  assert.deepEqual(v.retries, []);                     // not on the old gate: it would only be asked again
  v.note({ kind: 'serverKnown', id: '', name: '', host: '203.0.113.7' });   // main.js: a fresh gate, the new answers
  v.failedSt();
  assert.deepEqual(v.retries, [1]);
  v.failedSt();
  assert.deepEqual(v.retries, [1]);                    // once
  v.st({ kind: 'answers' });
  assert.deepEqual(v.calls, ['answers', 'answers']);   // the fresh gate sends the new answers
  assert.ok(v.ids().texts.includes('Sending your answers…'));
});

// Cloud: the server took its first answers in its cloud-init. After a refused key the person types a new one,
// main.js puts it in the same gate (no fresh gate: it holds the provider, for Delete) and calls answersChanged:
// the retry goes at once, and when the server asks for the answers this gate sends them.
test('a refused key on a cloud server: new answers go to the same server, after one retry', () => {
  const v = failedView({ mode: 'cloud' });
  v.st({ kind: 'answers' });
  assert.deepEqual(v.calls, []);                       // a cloud server's own ask is not answered from its first answers
  v.failedSt();
  assert.equal(v.ids()['failure-retry'], undefined);
  assert.ok(v.ids()['failure-delete-server']);
  v.ids()['failure-change'].fn();
  assert.deepEqual(v.changes, [1]);
  v.failedSt();
  assert.deepEqual(v.retries, []);                     // nothing until the new answers are in the gate
  v.view.answersChanged();
  assert.deepEqual(v.retries, [1]);
  assert.equal(v.ids().failure, undefined);            // the failure goes at once
  v.failedSt();                                        // the server has not taken the retry yet
  assert.equal(v.ids().failure, undefined);
  v.st({ kind: 'answers' });
  v.st({ kind: 'answers' });
  assert.deepEqual(v.calls, ['answers']);              // sent once
  assert.ok(v.ids().texts.includes('Sending your answers…'));
  v.note({ kind: 'answersAccepted' });
  v.st(null);
  v.failedSt();                                        // refused again: change them again
  v.ids()['failure-change'].fn();
  v.view.answersChanged();
  v.st({ kind: 'answers' });
  assert.deepEqual(v.retries, [1, 1]);
  assert.deepEqual(v.calls, ['answers', 'answers']);
});

// The refused key's panel says it in a plain sentence; its log line ("checking the Anthropic API key: HTTP 401")
// waits under a closed "Details". Any other failure shows its log tail at once.
test('a refused key keeps its log line under a closed Details; other failures show the log', () => {
  const v = failedView({ mode: 'cloud' });
  v.failedSt();
  const ids = v.ids();
  const details = ids['failure-details'];
  assert.ok(details);
  assert.equal(details.tag, 'details');
  assert.equal(details.attrs.open, undefined);
  assert.equal(details.children[0].tag, 'summary');
  assert.equal(details.children[0].children[0].textContent, 'Details');
  let inside = false;
  details.walk((e) => { if (e.attrs['data-testid'] === 'failure-log') inside = true; });
  assert.ok(inside);
  const plain = fakeView('cloud');
  const enc = (o) => new TextEncoder().encode(JSON.stringify(o));
  plain.note({ kind: 'status', status: 200, body: enc({ steps: steps(['done', 'done', 'done', 'done', 'failed']), failed: { step: 'install', message: 'compose up failed', log_tail: 'x' }, action: null, done: false, result: null }) });
  assert.equal(plain.ids()['failure-details'], undefined);
  assert.ok(plain.ids()['failure-log']);
});

test('answersChanged does nothing on Linux, where a fresh gate carries the new answers', () => {
  const v = failedView();
  v.failedSt();
  v.view.answersChanged();
  assert.deepEqual(v.retries, []);
});

test('a server that asks again for answers this gate already sent says so and offers to change them', () => {
  const v = failedView();
  v.st({ kind: 'answers' });
  v.note({ kind: 'answersAccepted' });
  v.st(null);
  v.st({ kind: 'answers' });                           // asked again (an older server, or answers thrown away)
  assert.deepEqual(v.calls, ['answers']);              // the gate would ignore a second send
  assert.ok(v.ids().texts.includes('Your server asks for your answers again. Check them and send them.'));
  assert.ok(!v.ids().texts.includes('Sending your answers…'));
  v.ids()['answers-change'].fn();
  assert.deepEqual(v.changes, [1]);
  v.note({ kind: 'serverKnown', id: '', name: '', host: '203.0.113.7' });
  v.st({ kind: 'answers' });
  assert.deepEqual(v.calls, ['answers', 'answers']);
});

test('a deleted server offers to start again, and nothing spins any more', () => {
  const starts = [];
  const v = fakeView('cloud', { onStartAgain: () => starts.push(1) });
  assert.equal(v.ids()['progress-start-again'], undefined);
  assert.equal(v.ids()['progress-step-waiting'].attrs['data-state'], 'running');
  v.note({ kind: 'deleted' });
  const waiting = v.ids()['progress-step-waiting'];
  assert.notEqual(waiting.attrs['data-state'], 'running');
  assert.deepEqual(waiting.children.map((c) => c.textContent), ['Waiting for the server to answer', 'stopped']);
  assert.ok(v.ids().texts.includes('Server deleted. Backup storage may still be billed separately.'));
  v.ids()['progress-start-again'].fn();
  assert.deepEqual(starts, [1]);
});

test('after "Try again", the failure the server still reports for a few seconds is not shown again', () => {
  const failed = { step: 'install', message: 'compose up failed', log_tail: 'x' };
  const st = (s, extra = {}) => status({ steps: steps(['done', 'done', 'done', 'done', s]), ...extra });
  let m = progressModel(progressModel(progressModel(null, { type: 'start', mode: 'linux' }, T0), server, T0), st('failed', { failed }), T0 + MIN);
  assert.ok(m.failure);
  m = progressModel(m, { type: 'retrying' }, T0 + MIN + 1000);
  m = progressModel(m, st('failed', { failed }), T0 + MIN + 6000);           // the server has not taken the retry yet
  assert.equal(m.failure, null);
  assert.equal(row(m, 'install').state, 'running');
  m = progressModel(m, st('running'), T0 + MIN + 11000);                    // it has
  m = progressModel(m, st('failed', { failed }), T0 + 2 * MIN);             // and the step failed again: shown
  assert.ok(m.failure);
  m = progressModel(m, { type: 'retrying' }, T0 + 2 * MIN);
  m = progressModel(m, st('failed', { failed }), T0 + 2 * MIN + 31000);     // a retry that never arrived: shown again
  assert.ok(m.failure);
});

test('a retry that redoes an earlier step shows only that one running', () => {
  const failed = { step: 'assistant', message: 'key refused', log_tail: 'x', retry: 'answers' };
  let m = progressModel(progressModel(progressModel(null, { type: 'start', mode: 'linux' }, T0), server, T0),
    status({ steps: steps(['done', 'done', 'done', 'done', 'done', 'done', 'failed']), failed }), T0 + MIN);
  m = progressModel(m, { type: 'retrying' }, T0 + MIN);
  m = progressModel(m, status({ steps: steps(['done', 'done', 'done', 'done', 'running', 'done', 'failed']), failed }), T0 + MIN + 3000);
  assert.deepEqual(m.rows.filter((r) => r.state === 'running').map((r) => r.id), ['install']);
  assert.equal(m.failure, null);
});

// The panel and the row say what happened: setup stopped and waits for new answers. "Installing" alone
// (the step's own label) read as still installing.
test('a refused key reads as stopped for your answers, not as still installing', () => {
  const v = failedView();
  v.failedSt();
  const ids = v.ids();
  assert.equal(ids['failure-step'].textContent, 'Needs your answers');
  assert.equal(ids['failure-step'].attrs['data-step'], 'install');
  const row = ids['progress-step-install'];
  assert.equal(row.attrs['data-state'], 'failed');
  assert.deepEqual(row.children.map((c) => c.textContent), ['Installing', 'stopped: needs your answers']);
  const m = progressModel(progressModel(progressModel(null, { type: 'start', mode: 'linux' }, T0), server, T0),
    status({ steps: steps(['done', 'done', 'done', 'done', 'failed']), failed: { step: 'install', message: 'compose up failed', log_tail: 'x' } }), T0 + MIN);
  assert.equal(m.rows.find((r) => r.id === 'install').note, 'stopped');           // a plain failure: stopped too
});

test('a step done the second it started (a run of setup.sh again skips it) shows no time', () => {
  let m = progressModel(progressModel(null, { type: 'start', mode: 'linux' }, T0), server, T0);
  const at = 1_800_000_000;
  const s = (id, started, finished) => ({ id, state: 'done', started, finished });
  m = progressModel(m, status({ steps: [s('boot', at, at), s('docker', at, at), s('fetch', at, at + 37), { id: 'certificate', state: 'running', started: at + 37 }] }), T0 + MIN);
  assert.deepEqual(m.rows.slice(0, 3).map((r) => [r.id, r.elapsed]), [['boot', null], ['docker', null], ['fetch', 37]]);
});

// ---- a server whose setup stopped before it could answer (the provider says it is off) ----------

test('the provider saying the server is off stops at once, with Try again and Delete server', () => {
  assert.deepEqual(progressInputFromNote({ kind: 'serverStopped' }), { type: 'stopped' });
  let m = progressModel(start(), server, T0);
  m = progressModel(m, { type: 'netError' }, T0 + 40000);
  m = progressModel(m, { type: 'stopped' }, T0 + 55000);
  assert.equal(m.failure.kind, 'stopped');
  assert.equal(m.failure.step, 'stopped');
  assert.equal(m.failure.message, PROGRESS_TEXT.stoppedEarly);
  assert.equal(m.failure.hint, PROGRESS_TEXT.stoppedEarlyHint);
  assert.deepEqual(m.failure.actions, ['again', 'delete']);
  assert.equal(m.failure.serverName, 'suslik-203-0-113-7');
  assert.equal(m.failure.consoleUrl, 'https://console.hetzner.cloud/');
  assert.equal(m.pollEveryMs, 0);
  assert.match(m.journal.at(-1).text, /switched off/);
  // frozen: later ticks and statuses change nothing; nor does a second note
  const again = progressModel(m, { type: 'stopped' }, T0 + 60000);
  assert.equal(again.journal.length, m.journal.length);
  assert.equal(progressModel(m, { type: 'tick' }, T0 + 30 * MIN).failure.kind, 'stopped');
  assert.equal(progressModel(m, status({ steps: steps(['done']) }), T0 + MIN).failure.kind, 'stopped');
});

test('switched off wins over an earlier silence or refusal, never over done or deleted', () => {
  let m = progressModel(progressModel(start(), server, T0), { type: 'tick' }, T0 + 20 * MIN);
  assert.equal(m.failure.kind, 'unanswered');
  assert.equal(progressModel(m, { type: 'stopped' }, T0 + 21 * MIN).failure.kind, 'stopped');
  const refused = progressModel(progressModel(start(), server, T0), { type: 'status', http: 403, body: null }, T0 + MIN);
  assert.equal(progressModel(refused, { type: 'stopped' }, T0 + 2 * MIN).failure.kind, 'stopped');
  const deleted = progressModel(progressModel(start(), server, T0), { type: 'deleted' }, T0 + MIN);
  assert.equal(progressModel(deleted, { type: 'stopped' }, T0 + 2 * MIN).failure, null);
  const done = progressModel(progressModel(start(), server, T0), status({ steps: steps(STEP_IDS.map(() => 'done')), done: true, result: { server_url: 'https://x' } }), T0 + MIN);
  assert.equal(progressModel(done, { type: 'stopped' }, T0 + 2 * MIN).failure, null);
  // a Linux server is never looked up at a provider
  const l = progressModel(progressModel(start('linux'), server, T0), { type: 'stopped' }, T0 + MIN);
  assert.equal(l.failure, null);
});

test('after 5 minutes without an answer the page says it is late and why; never before, never once answered', () => {
  assert.equal(PROGRESS_LATE_MS, 5 * MIN);
  let m = progressModel(start(), server, T0);
  m = progressModel(m, { type: 'tick' }, T0 + PROGRESS_LATE_MS - 1);
  assert.equal(m.late, false);
  m = progressModel(m, { type: 'tick' }, T0 + PROGRESS_LATE_MS);
  assert.equal(m.late, true);
  assert.equal(m.failure, null);
  m = progressModel(m, status({ steps: steps(['done', 'running']) }), T0 + PROGRESS_LATE_MS + 1000);
  assert.equal(m.late, false);
  // a failure replaces it
  const f = progressModel(progressModel(start(), server, T0), { type: 'tick' }, T0 + 20 * MIN);
  assert.equal(f.late, false);
  // "Keep it" waits on quietly
  const k = progressModel(f, { type: 'keep' }, T0 + 21 * MIN);
  assert.equal(progressModel(k, { type: 'tick' }, T0 + 40 * MIN).late, false);
});

test('the late notice lists the causes for the path; the cloud one and the linux one differ', () => {
  for (const mode of ['cloud', 'linux']) {
    let t = T0;
    const v = fakeView(mode, { now: () => t });
    v.note({ kind: 'serverKnown', id: '1', name: 'suslik-203-0-113-7', host: '203.0.113.7' });
    assert.equal(v.ids()['progress-late'], undefined);
    t = T0 + PROGRESS_LATE_MS;
    v.note({ kind: 'status', status: 0, body: new Uint8Array() });
    const late = v.ids()['progress-late'];
    assert.ok(late, mode);
    const texts = [];
    late.walk((e) => { if (e.textContent) texts.push(e.textContent); });
    assert.equal(texts[0], PROGRESS_TEXT.late);
    assert.deepEqual(texts.slice(1), PROGRESS_LATE_CAUSES[mode]);
  }
  assert.notDeepEqual(PROGRESS_LATE_CAUSES.cloud, PROGRESS_LATE_CAUSES.linux);
});

test('Try again on a switched-off server asks the page to delete and recreate it, and shows the delete', () => {
  const tries = [];
  const v = fakeView('cloud', { onTryAgain: () => { tries.push('again'); return true; } });
  v.note({ kind: 'serverKnown', id: '1', name: 'suslik-203-0-113-7', host: '203.0.113.7' });
  v.note({ kind: 'serverStopped' });
  const ids = v.ids();
  assert.equal(ids.failure.attrs['data-kind'], 'stopped');
  assert.equal(ids['failure-step'].textContent, PROGRESS_TEXT.switchedOff);
  assert.ok(ids.texts.includes(PROGRESS_TEXT.stoppedEarly));
  assert.ok(ids.texts.includes(PROGRESS_TEXT.stoppedEarlyHint + ' ' + PROGRESS_TEXT.tryAgainHint));
  assert.ok(ids['failure-delete-server']);
  assert.equal(ids['failure-retry'], undefined);
  assert.ok(!ids.texts.includes('Keep it'));
  ids['failure-again'].fn();
  assert.deepEqual(tries, []);
  v.ids()['confirm-replace'].fn();
  assert.deepEqual(tries, ['again']);
  assert.ok(v.ids().texts.includes(PROGRESS_TEXT.deleting));
  // nothing was posted to the server, which cannot answer
  assert.deepEqual(v.calls, []);
});

test('without a way to recreate (no onTryAgain) the panel offers no Try again and does not promise one', () => {
  const v = fakeView('cloud');
  v.note({ kind: 'serverKnown', id: '1', name: 'suslik-203-0-113-7', host: '203.0.113.7' });
  v.note({ kind: 'serverStopped' });
  assert.equal(v.ids()['failure-again'], undefined);
  assert.ok(v.ids().texts.includes(PROGRESS_TEXT.stoppedEarlyHint));
  assert.ok(!v.ids().texts.some((t) => t.includes(PROGRESS_TEXT.tryAgainHint)));
  assert.ok(v.ids()['failure-delete-server']);
});

test('a Try again the page refuses (a delete already on its way) does not show a delete', () => {
  const v = fakeView('cloud', { onTryAgain: () => false });
  v.note({ kind: 'serverKnown', id: '1', name: 'suslik-203-0-113-7', host: '203.0.113.7' });
  v.note({ kind: 'serverStopped' });
  v.ids()['failure-again'].fn();
  v.ids()['confirm-replace'].fn();
  assert.ok(!v.ids().texts.includes(PROGRESS_TEXT.deleting));
});

test('the server\'s notice (it builds its images itself) shows while setup runs, and goes with it', () => {
  const v = fakeView('cloud');
  const enc = (o) => new TextEncoder().encode(JSON.stringify(o));
  const say = (extra) => v.note({ kind: 'status', status: 200, body: enc({ steps: steps(['done', 'done', 'done', 'done', 'running']), failed: null, action: null, done: false, result: null, ...extra }) });
  v.note({ kind: 'serverKnown', id: '1', name: 'suslik-203-0-113-7', host: '203.0.113.7' });
  const NOTE = 'This release has no prebuilt images, so your server builds them itself: setup takes about 30 minutes instead of 10.';
  say({ notice: NOTE });
  assert.ok(v.ids().texts.includes(NOTE));
  say({ notice: null });
  assert.ok(!v.ids().texts.includes(NOTE));
  say({ notice: 7 });
  assert.ok(!v.ids().texts.some((t) => t === '7'));
  say({ notice: 'x'.repeat(400) });
  assert.ok(v.ids().texts.includes('x'.repeat(300)));
  // a failure replaces it
  say({ notice: NOTE, steps: steps(['done', 'done', 'done', 'done', 'failed']), failed: { step: 'install', message: 'boom', log_tail: '' } });
  assert.ok(!v.ids().texts.includes(NOTE));
});

test('the waiting row stops spinning once the page gave up on the wait, and spins again on Keep it', () => {
  let m = progressModel(start(), server, T0);
  assert.equal(row(m, 'waiting').state, 'running');
  const off = progressModel(m, { type: 'stopped' }, T0 + MIN);
  assert.deepEqual([row(off, 'waiting').state, row(off, 'waiting').note, row(off, 'waiting').elapsed], ['failed', 'switched off', null]);
  m = progressModel(m, { type: 'tick' }, T0 + 20 * MIN);
  assert.deepEqual([row(m, 'waiting').state, row(m, 'waiting').note], ['failed', 'no answer']);
  m = progressModel(m, { type: 'keep' }, T0 + 21 * MIN);
  assert.equal(row(m, 'waiting').state, 'running');
  const refused = progressModel(progressModel(start(), server, T0), { type: 'status', http: 403, body: null }, T0 + MIN);
  assert.deepEqual([row(refused, 'waiting').state, row(refused, 'waiting').note], ['failed', 'refused the code']);
  const gone = progressModel(progressModel(start(), server, T0), { type: 'deleted' }, T0 + MIN);
  assert.deepEqual([row(gone, 'waiting').state, row(gone, 'waiting').note], ['pending', 'stopped']);
});

test('on a switched-off server the reason and what Try again does come before the server and the console', () => {
  const v = fakeView('cloud', { onTryAgain: () => true });
  v.note({ kind: 'serverKnown', id: '1', name: 'suslik-203-0-113-7', host: '203.0.113.7' });
  v.note({ kind: 'serverStopped' });
  const t = v.ids().texts;
  const why = t.indexOf(PROGRESS_TEXT.stoppedEarlyHint + ' ' + PROGRESS_TEXT.tryAgainHint);
  assert.ok(t.indexOf(PROGRESS_TEXT.stoppedEarly) < why && why < t.indexOf('Server: suslik-203-0-113-7'));
});

test('the view says when setup stops and when it goes on again (deps.onStopped)', () => {
  const seen = [];
  const v = fakeView('cloud', { onStopped: (x) => seen.push(x), onTryAgain: () => true });
  v.note({ kind: 'serverKnown', id: '1', name: 'suslik-203-0-113-7', host: '203.0.113.7' });
  assert.deepEqual(seen, []);
  v.note({ kind: 'serverStopped' });
  assert.deepEqual(seen, [true]);
  v.note({ kind: 'serverStopped' });
  assert.deepEqual(seen, [true]);
  v.note({ kind: 'deleted' });
  assert.deepEqual(seen, [true]);
  // a failed step stops setup until Try again
  const steps2 = [];
  const w = fakeView('cloud', { onStopped: (x) => steps2.push(x) });
  const enc = (o) => new TextEncoder().encode(JSON.stringify(o));
  w.note({ kind: 'status', status: 200, body: enc({ steps: steps(['done', 'failed']), failed: { step: 'docker', message: 'x', log_tail: '' }, action: null, done: false, result: null }) });
  w.ids()['failure-retry'].fn();
  assert.deepEqual(steps2, [true, false]);
  assert.equal(progressStopped(null), false);
  assert.equal(progressStopped({ done: { x: 1 }, failure: { kind: 'step' } }), false);
});

// The Hetzner run of 2026-12-10 showed "Database 4 s" while it ran and "2 s" once done: the running time was the
// page's clock minus the server's `started`, two clocks a few seconds apart.
test('a step the page saw start counts on the page clock, so its time never shrinks when it finishes', () => {
  let m = progressModel(progressModel(null, { type: 'start', mode: 'linux' }, T0), server, T0);
  const at = T0 / 1000 + 2;                                    // the server's clock is 2 s ahead of the page's
  m = progressModel(m, status({ steps: [{ id: 'install', state: 'running', started: at - 50 }, { id: 'database', state: 'pending' }] }), T0);
  m = progressModel(m, status({ steps: [{ id: 'install', state: 'done', started: at - 50, finished: at }, { id: 'database', state: 'running', started: at + 1 }] }), T0 + 1000);
  m = progressModel(m, status({ steps: [{ id: 'install', state: 'done', started: at - 50, finished: at }, { id: 'database', state: 'running', started: at + 1 }] }), T0 + 3000);
  assert.equal(row(m, 'database').elapsed, 2);                 // seen start at T0+1000: 2 s on the page's clock
  m = progressModel(m, status({ steps: [{ id: 'install', state: 'done', started: at - 50, finished: at }, { id: 'database', state: 'done', started: at + 1, finished: at + 4 }] }), T0 + 4000);
  assert.equal(row(m, 'database').elapsed, 3);
  // already running when the page came (a reload): only the server's start to go by
  assert.equal(row(m, 'install').elapsed, 50);
  let r = progressModel(progressModel(null, { type: 'start', mode: 'linux' }, T0), server, T0);
  r = progressModel(r, status({ steps: [{ id: 'install', state: 'running', started: T0 / 1000 - 30 }] }), T0);
  assert.equal(row(r, 'install').elapsed, 30);
});

test('backups the owner chose not to have are shown skipped, not ticked', () => {
  let m = progressModel(progressModel(null, { type: 'start', mode: 'linux' }, T0), server, T0);
  m = progressModel(m, status({ steps: [{ id: 'backups', state: 'done' }], backup: { state: 'off' } }), T0);
  assert.equal(row(m, 'backups').state, 'skipped');
  assert.equal(row(m, 'backups').note, 'Backups are off.');
  m = progressModel(m, status({ steps: [{ id: 'backups', state: 'done' }], backup: { state: 'on', first: 'ok' } }), T0);
  assert.equal(row(m, 'backups').state, 'done');
});

test('sign-in validates the current link, distinguishes delivery from acceptance and recovers after failure', () => {
  const calls = [];
  const v = fakeView('cloud', { api: { sendSigninCode: (code) => calls.push(code) } });
  const a = { kind: 'sign-in', url: 'https://claude.ai/oauth?state=0123456789abcdef', needs_code: true };
  v.st(a);
  const post = (value) => {
    v.ids()['signin-paste'].value = value;
    v.ids()['signin-send'].fn();
  };
  const code = 'Code_123#0123456789abcdef';
  post('Code_123#abcdef0123456789');
  assert.match(v.ids().texts.join(' '), /another sign-in/);
  assert.deepEqual(calls, []);
  for (const status of [0, 409, 500]) {
    post(code);
    assert.ok(v.ids()['signin-send'].disabled);
    assert.equal(v.ids()['signin-paste'].value, '');
    v.note({ kind: 'posted', op: 'signinCode', status });
    assert.equal(v.ids()['signin-send'].disabled, false);
  }
  post(code);
  v.note({ kind: 'posted', op: 'signinCode', status: 204 });
  v.st(a);
  assert.match(v.ids().texts.join(' '), /Checking with Claude/);
  assert.equal(v.ids()['signin-send'].disabled, true);
  v.st({ ...a, error: 'The pasted code is from another sign-in.' });
  assert.match(v.ids().texts.join(' '), /another sign-in/);
  assert.equal(v.ids()['signin-send'].disabled, false);
  v.st({ ...a, error: code });
  assert.match(v.ids().texts.join(' '), /Claude refused/);
  assert.ok(!v.ids().texts.join(' ').includes(code));
  v.st(null);
  assert.equal(v.ids()['signin-feedback'], undefined);
});

test('resuming a sign-in waits for acceptance and never replays a processed code', () => {
  const calls = [];
  const deps = { resumeSignin: () => 'saved', api: { sendSigninCode: (code) => calls.push(code) } };
  const action = { kind: 'sign-in', provider: 'claude-subscription', url: 'https://claude.ai/test', needs_code: true };
  const statusNote = (signin_early) => ({ kind: 'status', status: 200,
    body: new TextEncoder().encode(JSON.stringify({ steps: [], action, signin_early })) });
  const v = fakeView('cloud', deps);
  v.st(action);
  v.st(action);
  assert.equal(v.ids()['signin-url'], undefined);
  assert.deepEqual(calls, ['saved']);
  const accepted = fakeView('cloud', deps);
  accepted.note(statusNote('ok'));
  assert.equal(accepted.ids()['signin-url'], undefined);
  const rejected = fakeView('cloud', deps);
  rejected.note(statusNote('failed'));
  assert.ok(rejected.ids()['signin-url']);
  assert.deepEqual(calls, ['saved']);
});
