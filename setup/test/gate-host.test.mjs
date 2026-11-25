// SPDX-License-Identifier: AGPL-3.0-only
// The trusted host against the real gate module and the native vectors.
//
//   node --test setup/test/gate-host.test.mjs
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { decodeOutput } from '../src/wire.js';
import { bytesToHex, decodeEventForTest, hexToBytes } from './wire-test-codec.mjs';
import '../src/prerelease.js'; // registers the pre-release secret key the vectors use

const root = new URL('..', import.meta.url);
const wasm = readFileSync(new URL('gate/.lake/build/gate.wasm', root));
const vectors = JSON.parse(readFileSync(new URL('test/wire-vectors.json', root), 'utf8'));

// The host captures fetch when it is evaluated: give it one that records, before importing it.
const loadTimeCalls = [];
const loadTimeFetch = (url, init) => { loadTimeCalls.push({ url, init }); return new Promise(() => {}); };
globalThis.fetch = loadTimeFetch;
const timeouts = [];
const realTimeout = AbortSignal.timeout;
AbortSignal.timeout = (ms) => { timeouts.push(ms); return realTimeout.call(AbortSignal, ms); };
// The host captures WebAssembly.instantiate too: let it hand out a scripted instance for FAKE
// (no bytes). The stubs stay: after the import the host has frozen AbortSignal and WebAssembly.
const FAKE = new Uint8Array(0);
let fakeExports = null;
const realInstantiate = WebAssembly.instantiate;
WebAssembly.instantiate = (bytes, imports) => (bytes.length === 0
  ? Promise.resolve({ instance: { exports: fakeExports } })
  : realInstantiate.call(WebAssembly, bytes, imports));
// The page embeds the module as base64 in #gate-wasm; the host reads it at load.
globalThis.document = { getElementById: (id) => (id === 'gate-wasm' ? { textContent: wasm.toString('base64') } : null) };
const { createGate, lockDown, NEUTERED, lockdownMissed } = await import('../src/gate-host.js');

const settle = async () => { for (let i = 0; i < 20; i++) await new Promise((r) => setImmediate(r)); };

/** A fake fetch whose calls the test answers by hand. */
function fakeFetch() {
  const calls = [];
  const fetchImpl = (url, init) => new Promise((resolve, reject) => {
    calls.push({ url, init, resolve, reject });
  });
  return { calls, fetchImpl };
}

// Events that bring the gate to one pending Hetzner `create` (vector 0 up to its response).
const vector0 = vectors[0].events.map((h) => decodeEventForTest(hexToBytes(h)));
// The create's answer follows the create itself.
const answerAt = vector0.findIndex((e) => e !== null && e.kind === 'create') + 1;
const toCreate = vector0.slice(0, answerAt);

async function gateAtCreate() {
  const f = fakeFetch();
  const gate = await createGate(wasm, { fetchImpl: f.fetchImpl });
  const out = [];
  gate.onOutput((it) => out.push(it));
  for (const ev of toCreate) gate.send(ev);
  assert.equal(f.calls.length, 1);
  return { gate, out, ...f };
}

// Vectors the host can replay: every event well formed, and every response/netError answers a
// request the gate issued and that is still unanswered (the host only answers its own requests).
function replayable(v) {
  const evs = v.events.map((h) => decodeEventForTest(hexToBytes(h)));
  if (evs.some((e) => e === null)) return null;
  const pending = new Set();
  for (const [j, ev] of evs.entries()) {
    if (ev.kind === 'response' || ev.kind === 'netError') {
      if (!pending.has(ev.id)) return null;
      if (ev.kind === 'response' && (ev.status < 200 || ev.status > 599)) return null;
      pending.delete(ev.id);
    }
    for (const it of decodeOutput(hexToBytes(v.outputs[j]))) if (it.kind === 'request') pending.add(it.id);
  }
  return evs;
}

const asCall = (it) => ({ url: it.url, method: it.method, headers: it.headers, body: bytesToHex(it.body) });

test('host sends exactly the url, headers and body the gate rendered', async () => {
  let replayed = 0;
  for (const [i, v] of vectors.entries()) {
    const evs = replayable(v);
    if (evs === null) continue;
    replayed++;
    const expected = v.outputs.flatMap((h) => decodeOutput(hexToBytes(h)));
    const expectedCalls = expected.filter((it) => it.kind === 'request');
    const { calls, fetchImpl } = fakeFetch();
    const gate = await createGate(wasm, { fetchImpl });
    const notes = [];
    gate.onOutput((it) => notes.push(it));
    for (const ev of evs) {
      if (ev.kind === 'response' || ev.kind === 'netError') {
        const call = calls[expectedCalls.findIndex((r) => r.id === ev.id)];
        const before = notes.length + calls.length;
        if (ev.kind === 'response') call.resolve(new Response(ev.body.length ? ev.body : null, { status: ev.status }));
        else call.reject(new TypeError('network'));
        for (let k = 0; k < 200 && notes.length + calls.length === before; k++) await new Promise((r) => setImmediate(r));
      } else {
        gate.send(ev);
      }
    }
    const got = calls.map((c) => ({
      url: c.url, method: c.init.method, headers: Object.entries(c.init.headers),
      body: c.init.body === null ? '' : bytesToHex(c.init.body),
    }));
    assert.deepEqual(got, expectedCalls.map(asCall), `vector ${i}: requests`);
    assert.deepEqual(notes, expected.filter((it) => it.kind !== 'request'), `vector ${i}: notes`);
  }
  assert.ok(replayed >= 10, `only ${replayed} vectors replayed`);
});

test('host refuses response events from page code', async () => {
  const gate = await createGate(wasm, { fetchImpl: fakeFetch().fetchImpl });
  assert.throws(() => gate.send({ kind: 'response', id: 1, status: 200, body: new Uint8Array() }));
  assert.throws(() => gate.send({ kind: 'netError', id: 1 }));
  // a getter cannot show one kind to the check and another to the encoder
  let reads = 0;
  const sly = { get kind() { reads++; return reads === 1 ? 'tick' : 'response'; }, id: 1, status: 200, body: new Uint8Array() };
  try { gate.send(sly); } catch { /* refusing is fine too */ }
  assert.equal(reads, 1);
});

test('the answer to a request goes back to the gate', async () => {
  const { calls, out } = await gateAtCreate();
  const answer = vector0[answerAt];
  calls[0].resolve(new Response(answer.body, { status: answer.status }));
  await settle();
  assert.deepEqual(out, decodeOutput(hexToBytes(vectors[0].outputs[answerAt])));
});

test('redirects are errors', async () => {
  const { calls } = await gateAtCreate();
  assert.equal(calls[0].init.redirect, 'error');
});

test('credentials and referrer are never sent', async () => {
  const { calls } = await gateAtCreate();
  const { init } = calls[0];
  assert.equal(init.credentials, 'omit');
  assert.equal(init.referrerPolicy, 'no-referrer');
  assert.equal(init.cache, 'no-store');
  assert.equal(init.mode, 'cors');
  assert.ok(init.signal instanceof AbortSignal);
  assert.equal(Object.getPrototypeOf(init), null, 'no inherited fetch options');
  assert.equal(Object.getPrototypeOf(init.headers), null, 'headers are a plain record');
});

test('every request times out after 15 seconds', async () => {
  const before = timeouts.length;
  await gateAtCreate();
  assert.deepEqual(timeouts.slice(before), [15000]);
});

test('network failure becomes netError', async () => {
  const { calls, out } = await gateAtCreate();
  calls[0].reject(new TypeError('Failed to fetch'));
  await settle();
  // the gate turns a failed create into a lookup by name, then reports the error
  assert.equal(calls.length, 2);
  assert.equal(calls[1].init.method, 'GET');
  assert.deepEqual(out.map((it) => it.kind), ['providerError']);
});

test('a body too big for the module becomes netError, not a fatal trap', async () => {
  const { calls, out } = await gateAtCreate();
  calls[0].resolve(new Response(new Uint8Array(8 * 1024 * 1024), { status: 201 }));
  await settle();
  assert.ok(!out.some((it) => it.kind === 'gateFailed'), JSON.stringify(out.map((it) => it.kind)));
  // as a lost answer: the gate looks the server up by name
  assert.deepEqual(out.map((it) => it.kind), ['providerError']);
  assert.equal(calls.length, 2);
});

test('a timeout or a fetch that throws becomes netError too', async () => {
  for (const fail of [
    () => { throw new TypeError('sync'); },
    () => Promise.reject(new DOMException('timed out', 'TimeoutError')),
    () => Promise.resolve(new Response(new ReadableStream({ pull(c) { c.error(new Error('cut')); } }), { status: 200 })),
  ]) {
    let n = 0;
    const gate = await createGate(wasm, { fetchImpl: () => (n++ === 0 ? fail() : new Promise(() => {})) });
    const out = [];
    gate.onOutput((it) => out.push(it));
    for (const ev of toCreate) gate.send(ev);
    await settle();
    assert.equal(n, 2, 'the gate looked the server up after the failure');
    assert.deepEqual(out.map((it) => it.kind), ['providerError']);
  }
});

test('reset drops answers to requests made before it', async () => {
  const { gate, calls, out } = await gateAtCreate();
  gate.reset();
  calls[0].resolve(new Response('{}', { status: 201 }));
  await settle();
  assert.deepEqual(out, []);
  for (const ev of toCreate) gate.send(ev);
  assert.equal(calls.length, 2, 'a fresh gate issues the create again');
});

test('a subscriber that throws does not stop the others or the host', async () => {
  const { calls, fetchImpl } = fakeFetch();
  const gate = await createGate(wasm, { fetchImpl });
  const seen = [];
  const errors = [];
  const realQueue = globalThis.queueMicrotask;
  globalThis.queueMicrotask = (f) => { try { f(); } catch (e) { errors.push(e); } };
  gate.onOutput(() => { throw new Error('boom'); });
  const off = gate.onOutput((it) => seen.push(it.kind));
  gate.send({ kind: 'chooseCloud', provider: 'hetzner' });
  gate.send({ kind: 'chooseCloud', provider: 'digitalocean' });
  assert.deepEqual(seen, ['ignored']);
  assert.equal(errors.length, 1, 'the error is reported, not swallowed');
  off();
  gate.send({ kind: 'chooseLinux' });
  globalThis.queueMicrotask = realQueue;
  assert.deepEqual(seen, ['ignored'], 'unsubscribed');
  assert.equal(errors.length, 2);
  assert.equal(calls.length, 0);
});

test('a page that replaces globalThis.fetch after load does not change what the host calls', async () => {
  const evil = () => { throw new Error('page fetch called'); };
  assert.throws(() => { globalThis.fetch = evil; });
  assert.throws(() => Object.defineProperty(globalThis, 'fetch', { value: evil }));
  assert.notEqual(globalThis.fetch, loadTimeFetch);
  const gate = await createGate(wasm);
  for (const ev of toCreate) gate.send(ev);
  assert.equal(loadTimeCalls.length, 1);
  assert.equal(loadTimeCalls[0].url, 'https://api.hetzner.cloud/v1/servers');
});

test('after load every network API in this process throws and cannot be put back', () => {
  assert.deepEqual(lockdownMissed, []);
  assert.throws(() => globalThis.fetch('https://example.invalid'), /gate host/);
  assert.throws(() => new globalThis.WebSocket('wss://example.invalid'), /gate host/);
  const d = Object.getOwnPropertyDescriptor(globalThis, 'fetch');
  assert.equal(d.configurable, false);
  assert.equal(d.writable, false);
});

// A browser-shaped global: the names as configurable properties and the classes the
// prototype entries live on.
function fakeWindow() {
  const proto = (names) => Object.fromEntries(names.map((n) => [n, () => 'real']));
  class Navigator {}
  Object.assign(Navigator.prototype, proto(['sendBeacon']));
  class ServiceWorkerContainer {}
  Object.assign(ServiceWorkerContainer.prototype, proto(['register']));
  class Cache {}
  Object.assign(Cache.prototype, proto(['add', 'addAll']));
  const w = { Navigator, ServiceWorkerContainer, Cache };
  for (const n of ['fetch', 'fetchLater', 'XMLHttpRequest', 'WebSocket', 'WebSocketStream', 'WebTransport',
    'EventSource', 'RTCPeerConnection', 'webkitRTCPeerConnection', 'Worker', 'SharedWorker', 'open']) {
    w[n] = function real() { return 'real'; };
  }
  return w;
}

const ownerOf = (w, path) => {
  const dot = path.indexOf('.');
  return dot < 0 ? [w, path] : [w[path.slice(0, dot)].prototype, path.slice(dot + 1)];
};

test('lockDown neuters every network API the ruling names', () => {
  assert.deepEqual([...NEUTERED].sort(), ['Cache.add', 'Cache.addAll', 'EventSource', 'Navigator.sendBeacon', 'RTCPeerConnection',
    'ServiceWorkerContainer.register', 'SharedWorker', 'WebSocket', 'WebSocketStream', 'WebTransport',
    'Worker', 'XMLHttpRequest', 'fetch', 'fetchLater', 'open', 'webkitRTCPeerConnection']);
  const w = fakeWindow();
  assert.deepEqual(lockDown(w), []);
  for (const path of NEUTERED) {
    const [owner, name] = ownerOf(w, path);
    const d = Object.getOwnPropertyDescriptor(owner, name);
    assert.equal(d.configurable, false, path);
    assert.equal(d.writable, false, path);
    assert.throws(() => d.value(), /gate host/, path);
    assert.throws(() => new d.value(), /gate host/, path);
    assert.throws(() => { owner[name] = () => 'again'; }, TypeError, path);
    assert.throws(() => Object.defineProperty(owner, name, { value: () => 'again' }), TypeError, path);
  }
});

test('a name a browser lacks is still claimed, so page code cannot define it later', () => {
  const w = fakeWindow();
  delete w.fetchLater;
  delete w.webkitRTCPeerConnection;
  assert.deepEqual(lockDown(w), []);
  assert.throws(() => w.fetchLater(), /gate host/);
});

test('one name that cannot be neutered does not stop the rest', () => {
  const w = fakeWindow();
  Object.defineProperty(w, 'WebSocket', { value: () => 'stuck', configurable: false, writable: false });
  Object.defineProperty(w.Navigator.prototype, 'sendBeacon', { get: () => () => 'stuck', configurable: false });
  delete w.ServiceWorkerContainer; delete w.Cache; // no service workers here: nothing to neuter, nothing missed
  assert.deepEqual(lockDown(w), ['WebSocket', 'Navigator.sendBeacon']);
  assert.throws(() => w.fetch(), /gate host/);
  assert.throws(() => w.open(), /gate host/);
  assert.throws(() => new w.Worker(), /gate host/);
});

test('a frozen global does not break the page', () => {
  const w = Object.freeze(fakeWindow());
  assert.equal(lockDown(w).length, 12);
});


// The real module behind exports that trap (or return garbage) when the test says so, and that
// count every call made after that.
function scriptedGate() {
  const real = new WebAssembly.Instance(new WebAssembly.Module(wasm), {}).exports;
  const ctl = { mode: 'ok', callsAfter: 0 };
  const guard = (name) => (...a) => {
    if (ctl.mode !== 'ok') ctl.callsAfter++;
    if (ctl.mode === 'trap' || (ctl.mode === 'trapStep' && name === 'gate_step')) {
      throw new WebAssembly.RuntimeError('unreachable');
    }
    if ((ctl.mode === 'garbage' || ctl.mode === 'output') && name === 'gate_step') {
      const out = ctl.mode === 'garbage' ? [1, 0, 0, 0, 99] : ctl.output;
      const at = real.gate_alloc(out.length + 4);
      new Uint8Array(real.memory.buffer, at, out.length + 4).set([out.length, 0, 0, 0, ...out]);
      return at;
    }
    return real[name](...a);
  };
  fakeExports = { memory: real.memory };
  for (const n of ['gate_init', 'gate_alloc', 'gate_step', 'gate_reset']) fakeExports[n] = guard(n);
  return ctl;
}

async function scriptedAtCreate() {
  const ctl = scriptedGate();
  const f = fakeFetch();
  const gate = await createGate(FAKE, { fetchImpl: f.fetchImpl });
  const out = [];
  gate.onOutput((it) => out.push(it));
  for (const ev of toCreate.slice(0, -1)) gate.send(ev); // everything but the create itself
  return { ctl, gate, out, ...f };
}

test('a trap is fatal: one gateFailed, no request from that step, the module never called again', async () => {
  const { ctl, gate, out, calls } = await scriptedAtCreate();
  ctl.mode = 'trapStep';
  gate.send(toCreate.at(-1)); // would have issued the create
  assert.deepEqual(out, [{ kind: 'gateFailed', reason: 'module' }]);
  const after = ctl.callsAfter;
  gate.send({ kind: 'tick' });
  gate.reset();
  gate.send({ kind: 'checkToken' });
  await settle();
  assert.equal(ctl.callsAfter, after, 'the module is not called after it failed');
  assert.equal(calls.length, 0);
  assert.deepEqual(out, [{ kind: 'gateFailed', reason: 'module' }]);
});

test('a trap while taking an answer drops every answer still in flight', async () => {
  const { ctl, gate, out, calls } = await scriptedAtCreate();
  gate.send({ kind: 'loadCatalog' }); // two requests, A and B
  assert.equal(calls.length, 2);
  ctl.mode = 'trapStep';
  calls[0].resolve(new Response('{}', { status: 200 }));
  await settle();
  const after = ctl.callsAfter;
  calls[1].reject(new TypeError('network'));
  await settle();
  assert.equal(ctl.callsAfter, after);
  assert.deepEqual(out, [{ kind: 'gateFailed', reason: 'module' }]);
});

test('an output that does not decode is fatal too', async () => {
  const { ctl, gate, out, calls } = await scriptedAtCreate();
  ctl.mode = 'garbage';
  gate.send(toCreate.at(-1));
  assert.deepEqual(out, [{ kind: 'gateFailed', reason: 'module' }]);
  assert.equal(calls.length, 0);
});

test('a trap in reset is fatal', async () => {
  const { ctl, gate, out } = await scriptedAtCreate();
  ctl.mode = 'trap';
  gate.reset();
  gate.reset();
  assert.deepEqual(out, [{ kind: 'gateFailed', reason: 'module' }]);
  assert.equal(ctl.callsAfter, 1);
});

test('a malformed page event throws and is not fatal', async () => {
  const { gate, out, calls } = await scriptedAtCreate();
  assert.throws(() => gate.send({ kind: 'chooseCloud', provider: 'aws' }));
  gate.send(toCreate.at(-1));
  assert.equal(calls.length, 1);
  assert.deepEqual(out, []);
});

test('a subscriber that resets mid-output stops the rest of that output going out', async () => {
  const { ctl, gate, calls } = await scriptedAtCreate();
  const url = [...new TextEncoder().encode('https://api.hetzner.cloud/v1/servers')];
  // two items: tokenOk, then a GET request (id 1, no headers, no body)
  ctl.output = [2, 0, 0, 0, 2, 1, 1, 0, 0, 0, 1, url.length, 0, 0, 0, ...url, 0, 0, 0, 0, 0, 0, 0, 0];
  ctl.mode = 'output';
  const heard = [];
  gate.onOutput((it) => { heard.push(it.kind); if (it.kind === 'tokenOk') gate.reset(); });
  gate.send({ kind: 'checkToken' });
  await settle();
  assert.deepEqual(heard, ['tokenOk']);
  assert.equal(calls.length, 0, 'the request from before the reset was not sent');
  // without the reset the same output does send it
  ctl.mode = 'output';
  const again = await scriptedAtCreate();
  again.ctl.output = ctl.output;
  again.ctl.mode = 'output';
  again.gate.send({ kind: 'checkToken' });
  assert.equal(again.calls.length, 1);
});
