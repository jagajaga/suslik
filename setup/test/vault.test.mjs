// SPDX-License-Identifier: AGPL-3.0-only
// What a tab keeps of its secrets (vault.js): sessionStorage only, checked when read back.
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { readFileSync } from 'node:fs';
import { VAULT_NOTE, cleanVault, tabVault } from '../src/vault.js';

function memoryStore() {
  const m = new Map();
  return { getItem: (k) => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, String(v)), removeItem: (k) => m.delete(k), m };
}

test('a reload gets back the token, the keys and the sign-in; clear forgets them', () => {
  const store = memoryStore();
  const v = tabVault(store);
  v.set('cloudToken', 'hz-token-0001');
  v.set('anthropicKey', 'sk-ant-api03-xyz');
  v.setKey('ELEVENLABS_API_KEY', 'el-1');
  v.setSignin({ verifier: 'v', state: 's', url: 'u' });
  const again = tabVault(store);
  assert.equal(again.get('cloudToken'), 'hz-token-0001');
  assert.equal(again.get('anthropicKey'), 'sk-ant-api03-xyz');
  assert.deepEqual(again.keys(), { ELEVENLABS_API_KEY: 'el-1' });
  assert.deepEqual(again.signin(), { verifier: 'v', state: 's', url: 'u' });
  again.clear();
  assert.equal(store.m.size, 0);
  assert.throws(() => v.set('somethingElse', 'x'));
});

test('what is read back is checked: odd values and names are dropped', () => {
  const v = cleanVault({ cloudToken: 'a b', anthropicKey: 'ok', keys: { 'bad name': 'x', GOOD_KEY: 'y', EMPTY: '' } });
  assert.equal(v.cloudToken, '');
  assert.equal(v.anthropicKey, 'ok');
  assert.deepEqual(v.keys, { GOOD_KEY: 'y' });
  assert.deepEqual(cleanVault('nonsense').keys, {});
});

test('only sessionStorage, never localStorage; and the page says where they stay', () => {
  const src = readFileSync(new URL('../src/vault.js', import.meta.url), 'utf8');
  assert.ok(src.includes('globalThis.sessionStorage') && !src.includes('localStorage'));
  assert.match(VAULT_NOTE, /this browser tab only/);
});
