// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import Fastify from 'fastify';
import { registerProtonVault } from '../src/proton-vault.js';

test('Proton vault page transmits only a well-formed selection and ticket', async t => {
  const app = Fastify();
  t.after(() => app.close());
  const url = '/api/v1/connect/proton/vault';
  const calls = [];
  const ticket = 'a'.repeat(43);
  const choice = '1'.repeat(16);
  registerProtonVault(app, {
    enabled: true, limiter: { take: () => false },
    client: { call: async (method, path, data) => {
      calls.push({ method, path, data });
      return { state: 'choose', vaults: [{ key: choice, name: 'Test vault', internal: 'private' }] };
    } }
  });
  const shell = await app.inject({ url });
  assert.equal(shell.statusCode, 200);
  assert.match(shell.headers['content-security-policy'], /frame-ancestors 'none'/);
  assert.equal(shell.headers['referrer-policy'], 'no-referrer');
  assert.ok(!shell.body.includes('Test vault'));
  for (const payload of [{}, { ticket: 'bad' }, { ticket, choice: 'not-an-option' }, { ticket, choice: [choice] }]) {
    assert.equal((await app.inject({ method: 'POST', url, payload })).json().state, 'expired');
  }
  assert.equal(calls.length, 0);
  const result = await app.inject({ method: 'POST', url, payload: { ticket, choice, action: 'start' } });
  assert.deepEqual(calls, [{ method: 'POST', path: '/v1/connectors/proton-pass/vault', data: { ticket, choice } }]);
  assert.equal(result.headers['cache-control'], 'no-store');
  assert.deepEqual(result.json(), { state: 'choose', vaults: [{ key: choice, name: 'Test vault' }] });
});
