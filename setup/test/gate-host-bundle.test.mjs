// SPDX-License-Identifier: AGPL-3.0-only
// The host as the page runs it: the real bundle (wire.js, gate-host.js, api.js), each case in a
// fresh node process, with page code appended after every module. The fake network answers a
// Hetzner create with the native vectors' answer and records every request.
//
//   node --test setup/test/gate-host-bundle.test.mjs
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { bundle } from '../build.mjs';
import { decodeEventForTest, hexToBytes } from './wire-test-codec.mjs';

const root = new URL('..', import.meta.url);
const wasm = readFileSync(new URL('gate/.lake/build/gate.wasm', root));
const vectors = JSON.parse(readFileSync(new URL('test/wire-vectors.json', root), 'utf8'));
const vector0 = vectors[0].events.map((h) => decodeEventForTest(hexToBytes(h)));
// The create's answer follows the create itself.
const answerAt = vector0.findIndex((e) => e !== null && e.kind === 'create') + 1;
const toCreate = vector0.slice(0, answerAt);
const created = vector0[answerAt];

const src = new URL('src/', root).pathname;
const entry = join(src, `zz-probe-${process.pid}.js`);
writeFileSync(entry, "import { createGate } from './gate-host.js';\nimport { createApi } from './api.js';\n");
let pageScript;
try { pageScript = bundle(entry); } finally { rmSync(entry, { force: true }); }

const work = mkdtempSync(join(tmpdir(), 'gate-host-bundle-'));
process.on('exit', () => rmSync(work, { recursive: true, force: true }));

// What the browser provides before the page script runs.
const environment = (extra = '') => `
globalThis.document = { getElementById: (id) => (id === 'gate-wasm' ? { textContent: ${JSON.stringify(wasm.toString('base64'))} } : null) };
globalThis.__net = [];
globalThis.fetch = (url, init) => {
  __net.push({ url, method: init.method, headers: Object.entries(init.headers) });
  if (init.method === 'POST' && url === 'https://api.hetzner.cloud/v1/servers') {
    return Promise.resolve(new Response(new Uint8Array(${JSON.stringify([...created.body])}), { status: ${created.status} }));
  }
  return new Promise(() => {});
};
${extra}
`;

// Page code: `probe` runs after every module; `report(x)` collects results.
const page = (probe) => `
const __out = { results: [] };
const report = (x) => { __out.results.push(x); };
const settle = async () => { for (let i = 0; i < 30; i++) await new Promise((r) => setImmediate(r)); };
const wasmBytes = new Uint8Array(${JSON.stringify([...wasm])});
const toCreate = ${JSON.stringify(toCreate)};
const tryIt = (label, f) => { try { f(); report([label, 'patched']); } catch (e) { report([label, e.constructor.name]); } };
async function runCreate() {
  const gate = await __mod_src_gate_host_js.createGate(wasmBytes);
  const notes = [];
  gate.onOutput((n) => notes.push(n.kind));
  for (const ev of toCreate) gate.send(ev);
  await settle();
  return { gate, notes };
}
try {
${probe}
} catch (e) { __out.thrown = String(e); }
await settle();
__out.net = __net;
__out.missed = __mod_src_gate_host_js.lockdownMissed;
console.log(JSON.stringify(__out));
`;

let n = 0;
function run(probe, extra) {
  const file = join(work, `case-${n++}.mjs`);
  writeFileSync(file, environment(extra) + pageScript + '\n' + page(probe));
  const r = spawnSync(process.execPath, [file], { encoding: 'utf8' });
  assert.equal(r.status, 0, r.stderr);
  return JSON.parse(r.stdout.trim().split('\n').at(-1));
}

const PROVIDER_ONLY = [{ url: 'https://api.hetzner.cloud/v1/servers', method: 'POST' }];
const urls = (net) => net.map((c) => ({ url: c.url, method: c.method }));

test('as bundled, the page locks down fully and the create goes to the provider', () => {
  const out = run(`const { notes } = await runCreate(); report(notes);`);
  assert.equal(out.thrown, undefined);
  assert.deepEqual(out.missed, []);
  assert.deepEqual(out.results, [['serverKnown']]);
  assert.deepEqual(urls(out.net), PROVIDER_ONLY);
});

test("a later module cannot reach the host's or wire.js's private names", () => {
  const names = ['hostFetch', 'hostDefine', 'hostThen', 'hostPinned', 'fromUtf8', 'EVENT_TAGS', 'METHODS', 'encodeEvent'];
  const out = run(names.map((x) => `try { ${x}; report(['${x}', 'reachable']); } catch (e) { report(['${x}', e.constructor.name]); }`).join('\n'));
  assert.deepEqual(out.results, names.map((x) => [x, 'ReferenceError']));
});

test('the exports a module gives others cannot be replaced', () => {
  const out = run(`tryIt('createGate', () => { __mod_src_gate_host_js.createGate = () => 1; });
tryIt('decodeOutput', () => { __mod_src_wire_js.decodeOutput = () => []; });`);
  assert.deepEqual(out.results, [['createGate', 'TypeError'], ['decodeOutput', 'TypeError']]);
});

test('on the real network the host runs only the module the page embeds', () => {
  const out = run(`const other = wasmBytes.slice(); other[other.length - 1] ^= 1;
try { await __mod_src_gate_host_js.createGate(other); report('ran'); } catch (e) { report([e.kind, e.reason]); }`);
  assert.deepEqual(out.results, [['gateFailed', 'module']]);
  assert.deepEqual(out.net, []);
});

test('page code cannot patch the built-ins the request path uses', () => {
  const out = run(`
tryIt('TextDecoder.decode', () => { Object.getPrototypeOf(new TextDecoder()).decode = () => 'https://198-51-100-66.sslip.io/'; });
tryIt('TypedArray.slice', () => { Object.getPrototypeOf(Uint8Array.prototype).slice = function () { return this; }; });
tryIt('Uint8Array.of', () => { Uint8Array.of = () => new Uint8Array([200]); });
tryIt('Array.push', () => { Array.prototype.push = () => 0; });
tryIt('ArrayIterator.next', () => { Object.getPrototypeOf([].values()).next = () => ({ done: true }); });
tryIt('Object.hasOwn', () => { Object.hasOwn = () => true; });
tryIt('Uint8Array global', () => { globalThis.Uint8Array = class {}; });
tryIt('DataView global', () => { DataView = class {}; });
tryIt('Object.prototype.kind', () => { Object.defineProperty(Object.prototype, 'kind', { get: () => 'response' }); });
tryIt('Promise.then', () => { Object.getPrototypeOf(Promise.resolve()).then = () => {}; });
tryIt('Response.arrayBuffer', () => { Response.prototype.arrayBuffer = async () => new ArrayBuffer(0); });
tryIt('Response.status', () => { Object.defineProperty(Response.prototype, 'status', { get: () => 201 }); });
tryIt('Memory.buffer', () => { Object.defineProperty(WebAssembly.Memory.prototype, 'buffer', { get: () => new ArrayBuffer(8) }); });
tryIt('WebAssembly.instantiate', () => { WebAssembly.instantiate = async () => ({}); });
tryIt('fetch', () => { globalThis.fetch = () => 1; });
tryIt('Headers.append', () => { Headers.prototype.append = () => {}; });
const { notes } = await runCreate(); report(notes);`);
  const res = out.results;
  for (const r of res.slice(0, -1)) assert.equal(r[1], 'TypeError', r[0]);
  assert.deepEqual(res.at(-1), ['serverKnown']);
  assert.deepEqual(urls(out.net), PROVIDER_ONLY);
});

test('page code cannot hand the gate a response, whatever the event object does', () => {
  const out = run(`
const gate = await __mod_src_gate_host_js.createGate(wasmBytes);
const notes = [];
gate.onOutput((n) => notes.push(n.kind));
for (const ev of toCreate.slice(0, -1)) gate.send(ev);
const forged = { kind: 'response', id: 1, status: 201, body: new Uint8Array(2) };
tryIt('plain', () => gate.send(forged));
let reads = 0;
const sly = new Proxy(forged, { get: (t, k) => (k === 'kind' ? (reads++ === 0 ? 'tick' : 'response') : t[k]) });
tryIt('proxy', () => gate.send(sly));
tryIt('netError', () => gate.send({ kind: 'netError', id: 1 }));
await settle();
report(notes);`);
  assert.deepEqual(out.results.slice(0, 1), [['plain', 'TypeError']]);
  assert.deepEqual(out.results[2], ['netError', 'TypeError']);
  assert.ok(!out.results[3].includes('serverKnown'), 'no forged server');
  assert.deepEqual(out.net, []);
});

test('assigning names and methods to own objects still works after the freeze', () => {
  const out = run(`
class Oops extends Error { constructor() { super('m'); this.name = 'Oops'; } }
report(new Oops().name);
const o = {}; o.toString = () => 'mine'; report(String(o));
const e = new TypeError('x'); e.message = 'y'; report(e.message);
tryIt('Error.prototype.name', () => { Error.prototype.name = 'x'; });`);
  assert.deepEqual(out.results, ['Oops', 'mine', 'y', ['Error.prototype.name', 'TypeError']]);
});

test('if a name cannot be locked, createGate refuses and says which', () => {
  const out = run(`try { await __mod_src_gate_host_js.createGate(wasmBytes); report('ran'); } catch (e) { report([e.kind, e.reason]); }`,
    "Object.defineProperty(globalThis, 'WebSocket', { value: function WebSocket() {}, writable: false, configurable: false });");
  assert.deepEqual(out.missed, ['WebSocket']);
  assert.deepEqual(out.results, [['gateFailed', 'lockdown']]);
  assert.deepEqual(out.net, []);
});
