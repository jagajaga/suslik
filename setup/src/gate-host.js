// SPDX-License-Identifier: AGPL-3.0-only
// The trusted host: the only page code that reaches the network. It runs the gate (the Lean
// state machine compiled to WebAssembly), performs exactly the requests the gate renders and
// feeds back what came of each. Part of the trusted base (setup/gate/README.md).
//
// The bundler evaluates this module before every other page module (only wire.js, which it
// imports, runs earlier), each in its own scope. At load it captures what it needs and the
// gate module's bytes, then locks the page down: the network APIs are replaced by functions
// that throw, and the built-ins the host and wire.js work with are frozen, with their global
// names fixed. What this cannot remove: navigation through `location`. The policy's
// connect-src stays the browser's enforcement; see "The host" in setup/gate/README.md for
// what this defends against and what it does not.
import { decodeOutput, encodeEvent } from './wire.js';

const HOST_TIMEOUT_MS = 15000;
// gate_alloc (wasm/glue.c) traps on an event over 8 MiB; a response event is the body plus a
// few header bytes. A bigger body is treated as no answer.
const HOST_MAX_BODY = (8 << 20) - 64;
const hostUncurry = (f) => f.call.bind(f);
const hostFetch = typeof globalThis.fetch === 'function' ? globalThis.fetch.bind(globalThis) : null;
const hostArrayBuffer = hostUncurry(Response.prototype.arrayBuffer);
const hostStatus = hostUncurry(Object.getOwnPropertyDescriptor(Response.prototype, 'status').get);
const hostThen = hostUncurry(Promise.prototype.then);
const hostLater = Promise.resolve();
const hostTimeout = AbortSignal.timeout.bind(AbortSignal);
const hostInstantiate = WebAssembly.instantiate.bind(WebAssembly);
const hostBuffer = hostUncurry(Object.getOwnPropertyDescriptor(WebAssembly.Memory.prototype, 'buffer').get);
const hostGetU32 = hostUncurry(DataView.prototype.getUint32);
const hostDefine = Object.defineProperty;
const hostFreeze = Object.freeze;
const hostIsFrozen = Object.isFrozen;
const hostProtoOf = Object.getPrototypeOf;
const hostPinned = hostReadWasm();

// The gate module as the page embeds it (the #gate-wasm base64 block), read before page code
// runs; null where there is no such block (tests).
function hostReadWasm() {
  const el = typeof document === 'object' && document !== null ? document.getElementById('gate-wasm') : null;
  if (!el) return null;
  const digits = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/';
  const text = el.textContent;
  const out = [];
  let acc = 0;
  let bits = 0;
  for (let i = 0; i < text.length; i++) {
    const v = digits.indexOf(text[i]);
    if (v < 0) continue; // padding and whitespace
    acc = ((acc << 6) | v) & 0x3fff;
    bits += 6;
    if (bits >= 8) { bits -= 8; out.push((acc >> bits) & 0xff); }
  }
  return new Uint8Array(out);
}

// Every network API page code could reach: a global name, or `Class.name` on Class's prototype.
export const NEUTERED = Object.freeze([
  'fetch', 'fetchLater', 'XMLHttpRequest', 'WebSocket', 'WebSocketStream', 'WebTransport',
  'EventSource', 'RTCPeerConnection', 'webkitRTCPeerConnection', 'Worker', 'SharedWorker', 'open',
  'Navigator.sendBeacon', 'ServiceWorkerContainer.register', 'Cache.add', 'Cache.addAll',
]);
// The built-ins on the host's and wire.js's path: frozen with their prototypes, names fixed.
export const FROZEN = Object.freeze([
  'Object', 'Function', 'Array', 'Promise', 'ArrayBuffer', 'DataView', 'TextDecoder', 'TextEncoder',
  'Response', 'Headers', 'Request', 'AbortSignal', 'JSON', 'Reflect', 'Symbol', 'String', 'Number',
  'Map', 'Set', 'Error', 'TypeError', 'RangeError', 'RegExp', 'Math', 'Iterator', 'WebAssembly',
  'Int8Array', 'Uint8Array', 'Uint8ClampedArray', 'Int16Array', 'Uint16Array', 'Int32Array',
  'Uint32Array', 'Float16Array', 'Float32Array', 'Float64Array', 'BigInt64Array', 'BigUint64Array',
]);

function hostBlocked() {
  throw new TypeError('only the gate host may use the network');
}

// Freezing a prototype makes `obj.name = …` throw where `name` is a data property it inherits
// (the "override mistake"); these keep assignment working by defining the property on `obj`.
const HOST_TAME = Object.freeze({
  Object: ['constructor', 'toString', 'toLocaleString', 'valueOf', 'hasOwnProperty', 'isPrototypeOf', 'propertyIsEnumerable'],
  Function: ['constructor', 'toString'],
  Error: ['constructor', 'name', 'message', 'toString'],
  TypeError: ['constructor', 'name', 'message'],
  RangeError: ['constructor', 'name', 'message'],
});

function hostTame(proto, names) {
  for (let i = 0; i < names.length; i++) {
    const key = names[i];
    const d = Object.getOwnPropertyDescriptor(proto, key);
    if (!d || !('value' in d) || !d.configurable) continue;
    const value = d.value;
    hostDefine(proto, key, {
      get() { return value; },
      set(v) {
        if (this === proto) throw new TypeError('frozen: ' + key);
        hostDefine(this, key, { value: v, writable: true, enumerable: true, configurable: true });
      },
      enumerable: d.enumerable,
      configurable: false,
    });
  }
}

function hostFreezeAll(things, label, missed) {
  for (let i = 0; i < things.length; i++) {
    const t = things[i];
    if (t === null || t === undefined) continue;
    try { hostFreeze(t); } catch { /* reported below */ }
    if (!hostIsFrozen(t)) missed.push(label);
  }
}

/** Neuter NEUTERED and freeze FROZEN on `scope`, for good where the platform allows; returns
 * the names it could not lock. Never throws, never logs. */
export function lockDown(scope) {
  const missed = [];
  for (const path of NEUTERED) {
    const dot = path.indexOf('.');
    let owner = scope;
    let name = path;
    if (dot > 0) {
      const cls = path.slice(0, dot);
      owner = typeof scope[cls] === 'function' ? scope[cls].prototype : null;
      name = path.slice(dot + 1);
      if (!owner) continue; // the platform has no such class: nothing to reach
    }
    try {
      hostDefine(owner, name, { value: hostBlocked, writable: false, configurable: false, enumerable: false });
    } catch {
      try { owner[name] = hostBlocked; } catch { /* reported below */ }
    }
    let now = null;
    try { now = owner[name]; } catch { /* a throwing getter is not ours either */ }
    if (now !== hostBlocked) missed.push(path);
  }
  for (const name of FROZEN) {
    const v = scope[name];
    if (v === undefined) continue; // this platform lacks it, so nothing here uses it
    const extra = [];
    if (typeof v === 'function' && name in HOST_TAME) {
      try { hostTame(v.prototype, HOST_TAME[name]); } catch { missed.push(name); }
    }
    if (name === 'WebAssembly') extra.push(v.Module, v.Instance, v.Memory, v.Module.prototype, v.Instance.prototype, v.Memory.prototype);
    if (name === 'Uint8Array') extra.push(hostProtoOf(v), hostProtoOf(v).prototype);
    if (name === 'Array') {
      const iter = hostProtoOf(v.prototype.values()); // %ArrayIteratorPrototype%, for-of's next
      extra.push(iter, hostProtoOf(iter));
    }
    hostFreezeAll([v, typeof v === 'function' ? v.prototype : null, ...extra], name, missed);
    try { hostDefine(scope, name, { value: v, writable: false, configurable: false }); } catch { /* below */ }
    const d = Object.getOwnPropertyDescriptor(scope, name);
    if (!d || d.writable || d.configurable || d.value !== v) missed.push(name);
  }
  return [...new Set(missed)];
}

export const lockdownMissed = Object.freeze(lockDown(globalThis));

function hostFailure(reason) {
  const e = new Error('gate host: ' + reason);
  e.kind = 'gateFailed';
  e.reason = reason;
  return e;
}

const hostSame = (a, b) => {
  if (a === null || a.length !== b.length) return false;
  for (let i = 0; i < a.length; i++) if (a[i] !== b[i]) return false;
  return true;
};

/** Run the gate module `wasmBytes`. `send(event)` steps it with a page event; `onOutput(cb)`
 * subscribes to its notes (everything but requests) and returns an unsubscribe function;
 * `reset()` starts over, dropping the answers of requests still in flight.
 *
 * Rejects with a `gateFailed` error (reason 'lockdown') when the page could not be locked down,
 * or (reason 'module') when, on the real network, `wasmBytes` is not the module the page
 * embeds. An exception from the module (a trap; after one the module refuses every later call)
 * or an output that does not decode is fatal: subscribers get one `{kind: 'gateFailed', reason:
 * 'module'}`, nothing more is issued or answered, and the module is never called again. A
 * malformed page event is not fatal: `send` throws. */
export async function createGate(wasmBytes, { fetchImpl = hostFetch } = {}) {
  if (lockdownMissed.length > 0) throw hostFailure('lockdown');
  let bytes = new Uint8Array(wasmBytes);
  if (fetchImpl === hostFetch) {
    if (!hostSame(hostPinned, bytes)) throw hostFailure('module');
    bytes = hostPinned;
  }
  const { instance } = await hostInstantiate(bytes, {});
  const x = instance.exports;
  x.gate_init();
  let listeners = [];
  let generation = 0;
  let failed = false;

  function fatal() {
    failed = true;
    deliver({ kind: 'gateFailed', reason: 'module' });
  }

  function step(ev, fromHost) {
    if (failed) return;
    const gen = generation;
    const evBytes = encodeEvent(ev); // a malformed event throws to the caller, before the module
    if (!fromHost && (evBytes[0] === 200 || evBytes[0] === 201)) {
      throw new TypeError('gate: only the host answers requests');
    }
    let items;
    try {
      const at = x.gate_alloc(evBytes.length);
      const into = new Uint8Array(hostBuffer(x.memory), at, evBytes.length);
      for (let i = 0; i < evBytes.length; i++) into[i] = evBytes[i];
      const o = x.gate_step(at, evBytes.length);
      const n = hostGetU32(new DataView(hostBuffer(x.memory)), o, true);
      items = decodeOutput(new Uint8Array(new Uint8Array(hostBuffer(x.memory), o + 4, n)));
    } catch {
      fatal();
      return;
    }
    for (let i = 0; i < items.length; i++) {
      if (failed || gen !== generation) return; // a subscriber reset the gate: the rest is stale
      const item = items[i];
      if (item.kind === 'request') perform(item, gen);
      else deliver(item);
    }
  }

  function perform(req, gen) {
    const answer = (ev) => { if (gen === generation) step(ev, true); };
    const lost = () => answer({ __proto__: null, kind: 'netError', id: req.id });
    try {
      const headers = { __proto__: null };
      for (let i = 0; i < req.headers.length; i++) {
        const pair = req.headers[i];
        const name = pair[0];
        if (name in headers) throw new TypeError('gate: a header twice'); // a record would merge them
        headers[name] = pair[1];
      }
      const pending = fetchImpl(req.url, {
        __proto__: null,
        method: req.method,
        headers,
        body: req.body.length === 0 ? null : req.body, // fetch refuses a body on GET, even empty
        credentials: 'omit',
        referrerPolicy: 'no-referrer',
        cache: 'no-store',
        redirect: 'error',
        mode: 'cors',
        signal: hostTimeout(HOST_TIMEOUT_MS),
      });
      hostThen(pending, (res) => {
        try {
          const status = hostStatus(res);
          hostThen(hostArrayBuffer(res), (buf) => {
            if (buf.byteLength > HOST_MAX_BODY) { lost(); return; }
            answer({ __proto__: null, kind: 'response', id: req.id, status, body: new Uint8Array(buf) });
          }, lost);
        } catch { lost(); }
      }, lost);
    } catch {
      hostThen(hostLater, lost); // failure or timeout; the gate decides what next
    }
  }

  function deliver(item) {
    const now = listeners;
    for (let i = 0; i < now.length; i++) {
      const cb = now[i];
      try { cb(item); } catch (e) { queueMicrotask(() => { throw e; }); }
    }
  }

  return {
    send(event) {
      step({ __proto__: null, ...event }, false); // own data fields, each read once
    },
    onOutput(cb) {
      listeners = [...listeners, cb];
      return () => { listeners = listeners.filter((l) => l !== cb); };
    },
    reset() {
      if (failed) return;
      generation++;
      try { x.gate_reset(); } catch { fatal(); }
    },
  };
}
