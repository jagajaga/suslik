// SPDX-License-Identifier: AGPL-3.0-only
// Whether a service lets Suslik sign in, asked before the owner is (src/mcp-check.js).
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { McpCheck, publicHttps } from '../src/mcp-check.js';

const resolve = async () => [{ address: '93.184.216.34', family: 4 }];
const json = (status, body, headers = {}) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json', ...headers } });
function service (register, meta = {}) {
  return new McpCheck({ resolve, fetch: async (u) => {
    if (u.pathname === '/mcp') return json(401, {}, { 'www-authenticate': 'Bearer resource_metadata="https://mcp.example.com/about"' });
    if (u.pathname === '/about') return json(200, { authorization_servers: ['https://login.example.com'] });
    if (u.pathname === '/.well-known/oauth-authorization-server') return json(200, { registration_endpoint: 'https://login.example.com/register', ...meta });
    return register();
  } });
}
const URL_ = 'https://mcp.example.com/mcp';

test('a service that registers Suslik is fine; one that turns it away is not', async () => {
  assert.deepEqual(await service(() => json(201, { client_id: 'x' })).check(URL_), { ok: true });
  assert.deepEqual(await service(() => json(403, { error: 'registration_not_supported', error_description: 'partners only' })).check(URL_),
    { ok: false, refused: true, why: 'partners only' });
});

test('no way for a new app to sign in is told apart: a token of his own may still work', async () => {
  const r = await service(null, { registration_endpoint: undefined }).check(URL_);
  assert.equal(r.ok, false);
  assert.equal(r.refused, undefined);
});

test('too many requests, a wall page or no answer is not a refusal: he is asked as before', async () => {
  assert.equal(await service(() => json(429, { error: 'slow_down' })).check(URL_), null);
  assert.equal(await service(() => new Response('<html>', { status: 403 })).check(URL_), null);
  assert.equal(await service(() => { throw new Error('down'); }).check(URL_), null);
});

test('only public https addresses are asked', async () => {
  const at = (address, family = 4) => async () => [{ address, family }];
  for (const [a, f] of [['127.0.0.1'], ['10.1.2.3'], ['172.20.0.5'], ['169.254.169.254'], ['100.64.0.1'], ['::1', 6], ['fd00::1', 6], ['::ffff:10.0.0.1', 6]]) {
    assert.equal(await publicHttps('https://a.example/', at(a, f)), null, a);
  }
  assert.equal(await publicHttps('http://a.example/', resolve), null);
  assert.ok(await publicHttps('https://a.example/', resolve));
});
