// SPDX-License-Identifier: AGPL-3.0-only
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { clearResume, loadResume, saveResume } from '../src/resume.js';

function memoryStore() {
  const m = new Map();
  return { setItem: (k, v) => m.set(k, v), getItem: (k) => (m.has(k) ? m.get(k) : null), removeItem: (k) => m.delete(k), keys: () => [...m.keys()] };
}
const record = { provider: 'hetzner', serverId: '4242', serverName: 'suslik-ab12', setupCode: 'A'.repeat(52), namePrefix: 'k7m2qx', createdAt: '2026-11-24T10:00:00.000Z' };

test('resume record survives a reload and holds no token or AI key', () => {
  const store = memoryStore();
  saveResume({ ...record, cloudToken: 'tok', anthropicKey: 'k' }, store);
  assert.deepEqual(store.keys(), ['suslik-setup']);
  const raw = JSON.parse(store.getItem('suslik-setup'));
  assert.deepEqual(Object.keys(raw).sort(), ['createdAt', 'namePrefix', 'provider', 'serverId', 'serverName', 'setupCode']);
  assert.deepEqual(loadResume(store), record);
});

test('a missing, damaged or foreign record loads as null', () => {
  const store = memoryStore();
  assert.equal(loadResume(store), null);
  store.setItem('suslik-setup', 'not json');
  assert.equal(loadResume(store), null);
  store.setItem('suslik-setup', '{"x":1}');
  assert.equal(loadResume(store), null);
});

test('clearResume removes the record', () => {
  const store = memoryStore();
  saveResume(record, store);
  clearResume(store);
  assert.equal(loadResume(store), null);
});

test('a record saved before the server id is known keeps a null id', () => {
  const store = memoryStore();
  saveResume({ ...record, serverId: null }, store);
  assert.equal(loadResume(store).serverId, null);
});

test('the record outlives the tab: it is kept in localStorage', () => {
  const store = memoryStore();
  const before = Object.getOwnPropertyDescriptor(globalThis, 'localStorage');
  Object.defineProperty(globalThis, 'localStorage', { value: store, configurable: true });
  try {
    saveResume(record);
    assert.deepEqual(store.keys(), ['suslik-setup']);
    assert.deepEqual(loadResume(), record);
    clearResume();
    assert.deepEqual(store.keys(), []);
  } finally {
    if (before) Object.defineProperty(globalThis, 'localStorage', before);
    else delete globalThis.localStorage;
  }
});

test('a record saved before name prefixes loads with namePrefix null', () => {
  const store = memoryStore();
  const { namePrefix, ...old } = record;
  store.setItem('suslik-setup', JSON.stringify(old));
  assert.equal(loadResume(store).namePrefix, null);
});
