// SPDX-License-Identifier: AGPL-3.0-only
// The gate's WebAssembly module against the native gate, and setup/src/wire.js against both.
//
// Needs setup/gate/.lake/build/gate.wasm (setup/gate/wasm/build.sh) and
// setup/test/wire-vectors.json (`lake exe gate-vectors`, committed).
//
//   node --test setup/test/wasm.test.mjs
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { decodeOutput, encodeEvent } from '../src/wire.js';
import { SECRET_NAMES_FOR_TEST, bytesToHex, decodeEventForTest, hexToBytes } from './wire-test-codec.mjs';
import '../src/prerelease.js'; // registers the pre-release secret key the vectors use

const root = new URL('..', import.meta.url);
const wasmPath = new URL('gate/.lake/build/gate.wasm', root);
const mod = new WebAssembly.Module(readFileSync(wasmPath));
const vectors = JSON.parse(readFileSync(new URL('test/wire-vectors.json', root), 'utf8'));


function newGate() {
  const { exports: x } = new WebAssembly.Instance(mod, {});
  x.gate_init();
  return {
    x,
    step(bytes) {
      const p = x.gate_alloc(bytes.length);
      new Uint8Array(x.memory.buffer, p, bytes.length).set(bytes);
      const o = x.gate_step(p, bytes.length);
      const n = new DataView(x.memory.buffer).getUint32(o, true);
      return new Uint8Array(x.memory.buffer, o + 4, n).slice();
    },
  };
}

function runWasm(events, gate = newGate()) {
  return events.map((h) => gate.step(hexToBytes(h)));
}

// ---- A test-only encoder for outputs, from the tables in Wire.lean ----

const utf8 = new TextEncoder();
const OPS = ['checkToken', 'catalogA', 'catalogB', 'create', 'getServer', 'findServer', 'delete',
  'status', 'linuxAnswers', 'signinCode', 'retry', 'keys', 'createBox', 'getBox', 'findBox', 'deleteBox',
  'createSpacesKey', 'deleteSpacesKey', 'keyCheckAnthropic', 'keyCheckOpenai', 'keyCheckElevenlabs', 'keyCheckDeepseek',
  'keyCheckFireflies', 'relay', 'keysLate'];
const BOX_OPS = { create: 13, get: 14, find: 15, delete: 16 };
const SPACES_OPS = { create: 17, delete: 18 };
const METHODS = ['GET', 'POST', 'DELETE'];

function out() {
  const b = [];
  const w = {
    u8: (n) => b.push(n),
    u16: (n) => b.push(n & 0xff, n >> 8),
    u32: (n) => b.push(n & 0xff, (n >>> 8) & 0xff, (n >>> 16) & 0xff, n >>> 24),
    bytes: (v) => { w.u32(v.length); b.push(...v); },
    text: (s) => w.bytes(utf8.encode(s)),
    done: () => Uint8Array.from(b),
  };
  return w;
}

function encodeOutputForTest(items) {
  const w = out();
  w.u32(items.length);
  for (const it of items) {
    switch (it.kind) {
      case 'request':
        w.u8(1); w.u32(it.id); w.u8(METHODS.indexOf(it.method) + 1); w.text(it.url);
        w.u32(it.headers.length);
        for (const [n, v] of it.headers) { w.text(n); w.text(v); }
        w.bytes(it.body);
        break;
      case 'tokenOk': w.u8(2); break;
      case 'tokenRejected': w.u8(3); w.u16(it.status); break;
      case 'catalog': w.u8(4); w.u8(it.part); w.bytes(it.body); break;
      case 'serverKnown': w.u8(5); w.text(it.id); w.text(it.name); w.text(it.host); break;
      case 'providerError':
        w.u8(6); w.u8(OPS.indexOf(it.op) + 1); w.u16(it.status); w.bytes(it.body);
        break;
      case 'status': w.u8(7); w.u16(it.status); w.bytes(it.body); break;
      case 'deleted': w.u8(8); break;
      case 'invalid': w.u8(9); w.text(it.what); break;
      case 'ignored': w.u8(10); w.text(it.why); break;
      case 'answersAccepted': w.u8(11); break;
      case 'cloudInit': w.u8(12); w.text(it.text); break;
      case 'posted': w.u8(13); w.u8(OPS.indexOf(it.op) + 1); w.u16(it.status); break;
      case 'serverStopped': w.u8(14); break;
      case 'storageBox': w.u8(15); w.u8(BOX_OPS[it.op]); w.u16(it.status); w.text(it.body); break;
      case 'spacesKey': w.u8(16); w.u8(SPACES_OPS[it.op]); w.u16(it.status); w.text(it.body); break;
      case 'keyChecked': w.u8(17); w.u8(SECRET_NAMES_FOR_TEST.indexOf(it.key) + 1); w.u16(it.status); break;
      case 'relay': w.u8(18); w.u16(it.status); w.text(it.body); break;
      default: throw new Error(`unknown item ${it.kind}`);
    }
  }
  return w.done();
}

// ---- Tests ------------------------------------------------------------------------------------

test('wasm module has no imports', () => {
  assert.deepEqual(WebAssembly.Module.imports(mod), []);
});

test('wasm module exports exactly memory and the four gate functions', () => {
  const names = WebAssembly.Module.exports(mod).map((e) => `${e.kind}:${e.name}`).sort();
  assert.deepEqual(names, ['function:gate_alloc', 'function:gate_init', 'function:gate_reset',
    'function:gate_step', 'memory:memory']);
});

test('there are 47 vectors and every one has an output per event', () => {
  assert.equal(vectors.length, 47);
  for (const v of vectors) assert.equal(v.outputs.length, v.events.length);
});

test('wasm output equals native output for every vector', () => {
  for (const [i, v] of vectors.entries()) {
    assert.deepEqual(runWasm(v.events).map(bytesToHex), v.outputs, `vector ${i}`);
  }
});

test('gate_reset starts over: no state and no secrets survive', () => {
  const gate = newGate();
  for (const [i, v] of vectors.entries()) {
    gate.x.gate_reset();
    assert.deepEqual(runWasm(v.events, gate).map(bytesToHex), v.outputs, `vector ${i}`);
  }
});

test('wire.js decodes what the gate encodes', () => {
  const kinds = new Set();
  for (const v of vectors) {
    for (const h of v.outputs) {
      const items = decodeOutput(hexToBytes(h));
      for (const it of items) kinds.add(it.kind);
      assert.equal(bytesToHex(encodeOutputForTest(items)), h);
    }
  }
  // every item kind the gate has shows up
  assert.deepEqual([...kinds].sort(), ['answersAccepted', 'catalog', 'cloudInit', 'deleted', 'ignored',
    'invalid', 'keyChecked', 'posted', 'providerError', 'relay', 'request', 'serverKnown', 'serverStopped', 'spacesKey',
    'status', 'storageBox', 'tokenOk', 'tokenRejected']);
});

test('wire.js decodes a request as the plan describes it', () => {
  const items = vectors.flatMap((v) => v.outputs.flatMap((h) => decodeOutput(hexToBytes(h))));
  const req = items.find((it) => it.kind === 'request' && it.method === 'POST');
  assert.equal(req.url, 'https://api.hetzner.cloud/v1/servers');
  assert.deepEqual(req.headers[0], ['Authorization', 'Bearer hcloud-tok_A1.b2:c3']);
  assert.ok(req.body instanceof Uint8Array);
});

test('wire.js decodes the cloud-init as text, and it comes with no request', () => {
  let seen = 0;
  for (const v of vectors) {
    for (const h of v.outputs) {
      const items = decodeOutput(hexToBytes(h));
      if (!items.some((it) => it.kind === 'cloudInit')) continue;
      seen += 1;
      assert.deepEqual(items.map((it) => it.kind), ['cloudInit']);
      assert.equal(typeof items[0].text, 'string');
      assert.ok(items[0].text.startsWith('#cloud-config\nwrite_files:\n'), items[0].text);
    }
  }
  assert.ok(seen >= 2, `cloud-init items: ${seen}`);
});

test('wire.js encodes every well-formed event exactly as the gate does', () => {
  const tags = new Set();
  for (const v of vectors) {
    for (const h of v.events) {
      const ev = decodeEventForTest(hexToBytes(h));
      if (ev === null) continue;
      tags.add(ev.kind);
      assert.equal(bytesToHex(encodeEvent(ev)), h, JSON.stringify(ev, (k, x) =>
        x instanceof Uint8Array ? bytesToHex(x) : x));
    }
  }
  assert.equal(tags.size, 28, [...tags].join(' '));
});

test('wire.js refuses what does not fit the tables', () => {
  assert.throws(() => encodeEvent({ kind: 'renderCloudPreview' }));
  assert.throws(() => encodeEvent({ kind: 'chooseCloud', provider: 'aws' }));
  assert.throws(() => encodeEvent({ kind: 'serverShown', ip: '203.0.113.256' }));
  assert.throws(() => encodeEvent({ kind: 'response', id: 1, status: 200, body: 'text' }));
  assert.throws(() => decodeOutput(Uint8Array.of(1, 0, 0, 0, 12)));
  assert.throws(() => decodeOutput(Uint8Array.of(1, 0, 0, 0, 15)));
  assert.deepEqual(decodeOutput(Uint8Array.of(1, 0, 0, 0, 14)), [{ kind: 'serverStopped' }]);
  assert.throws(() => decodeOutput(Uint8Array.of(1, 0, 0, 0, 12, 1, 0, 0, 0, 0xff)));
  assert.throws(() => decodeOutput(Uint8Array.of(0, 0, 0, 0, 0)));
  assert.throws(() => decodeOutput(Uint8Array.of(1, 0, 0, 0)));
});

test('after any trap every export traps: a half-run step is never resumed', () => {
  const traps = (f) => assert.throws(f, WebAssembly.RuntimeError);
  const poisoned = (x) => {
    traps(() => x.gate_init());
    traps(() => x.gate_reset());
    traps(() => x.gate_alloc(1));
    traps(() => x.gate_step(0, 0));
  };
  // a step called with a buffer gate_alloc did not hand out
  const a = newGate();
  a.step(Uint8Array.of(9));
  const p = a.x.gate_alloc(1);
  traps(() => a.x.gate_step(p + 1, 1));
  poisoned(a.x);
  // an event too large to take (the limit is 8 MiB)
  const b = newGate();
  b.x.gate_alloc(8 << 20);
  traps(() => b.x.gate_alloc((8 << 20) + 1));
  poisoned(b.x);
  const b2 = newGate();
  traps(() => b2.x.gate_alloc(0xfffffff0));
  poisoned(b2.x);
  // a step before gate_init
  const { exports: c } = new WebAssembly.Instance(mod, {});
  traps(() => c.gate_step(0, 0));
  poisoned(c);
  // a fresh instance is unaffected
  assert.deepEqual(runWasm(vectors[0].events).map(bytesToHex), vectors[0].outputs);
});
