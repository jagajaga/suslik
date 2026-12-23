// SPDX-License-Identifier: AGPL-3.0-only
import test from 'node:test';
import assert from 'node:assert/strict';
import { pair } from '../openclaw/bin/connect-codex.mjs';

const key = 'openai:key';
const codex = 'openai:suslik-codex';
const config = { auth: { order: { openai: [key] } } };

function fixture(prior) {
  const store = { order: { anthropic: ['claude'], ...prior } };
  const api = {
    ensureAuthProfileStoreForLocalUpdateAsync: async () => store,
    updateAuthProfileStoreWithLock: async ({ agentDir, updater }) => {
      assert.equal(agentDir, 'main');
      updater(store);
      return store;
    },
  };
  async function login(opts) {
    assert.equal(opts.profileId, codex);
    assert.equal(opts.credentialOnly, true);
    await opts.beforePersistentEffect();
    store.order.openai = [codex, key];
    return 'connected';
  }
  return { store, login, api };
}

for (const prior of [{ openai: [key] }, {}, { openai: [key, codex] }]) {
  test('restore original order ' + JSON.stringify(prior), async () => {
    const { store, login, api } = fixture(prior);
    assert.equal(await pair(config, 'main', login, api), 'connected');
    assert.deepEqual(store.order, { anthropic: ['claude'], ...prior });
  });
}

test('restore priority if login fails after writing', async () => {
  const { store, login, api } = fixture({ openai: [key] });
  await assert.rejects(pair(config, 'main', async opts => {
    await login(opts);
    throw Error('refresh failed');
  }, api), /refresh failed/);
  assert.deepEqual(store.order.openai, [key]);
});

test('preserve another selection during pairing', async () => {
  const { store, login, api } = fixture({ openai: [key] });
  await pair(config, 'main', async opts => {
    await login(opts);
    store.order.openai = [codex];
  }, api);
  assert.deepEqual(store.order.openai, [codex]);
});

test('cancel before persistence does not touch the store', async () => {
  await assert.rejects(pair(config, 'main', async () => { throw Error('cancel'); }, {}), /cancel/);
});

test('store lock failure cannot report success', async () => {
  const { login, api } = fixture({ openai: [key] });
  api.updateAuthProfileStoreWithLock = async () => null;
  await assert.rejects(pair(config, 'main', login, api), /restore account order/);
});
