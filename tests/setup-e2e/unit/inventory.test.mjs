// SPDX-License-Identifier: AGPL-3.0-only
import test from 'node:test';
import assert from 'node:assert/strict';
import {main} from '../bin/inventory.mjs';
import {startFakeHetzner} from '../fixtures/fakes.mjs';

async function inventory(setup) {
  const h = await startFakeHetzner();
  await setup?.(h);
  const lines = [];
  const realFetch = globalThis.fetch;
  // the fake answers on its own base URL: point the API's host at it
  const fetch = (url, init) => realFetch(String(url).replace('https://api.hetzner.cloud/v1', h.url), init);
  try {
    const code = await main({env: {E2E_HCLOUD_TOKEN: 'inventory-test-token'}, fetch, stdout: (l) => lines.push(l), stderr: (l) => lines.push(l)});
    return {code, text: lines.join('\n')};
  } finally {
    await h.close();
  }
}

test('an empty test project (the marker key only) passes', async () => {
  const {code, text} = await inventory();
  assert.equal(code, 0, text);
  assert.match(text, /servers: 0\n/);
  assert.match(text, /ssh_keys: 0 \(and the marker key\)/);
  assert.match(text, /nothing but the marker key/);
  assert.ok(!text.includes('inventory-test-token'));
});

test('any leftover fails and is listed by id', async () => {
  const {code, text} = await inventory(async (h) => {
    h.state.servers.set(77, {id: 77, name: 'suslik-ab12', labels: {suslik: 'setup'}, created: 'now'});
  });
  assert.equal(code, 1);
  assert.match(text, /servers: 1/);
  assert.match(text, /servers 77 suslik-ab12/);
  assert.match(text, /1 leftover/);
});

test('a project without the marker key is refused', async () => {
  const {code, text} = await inventory(async (h) => { h.state.collections.ssh_keys.clear(); });
  assert.equal(code, 1);
  assert.match(text, /inventory: /);
});
