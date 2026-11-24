// SPDX-License-Identifier: AGPL-3.0-only
import test from 'node:test';
import assert from 'node:assert/strict';
import {createClient, HcloudError, MARKER_KEY_NAME, assertTestProject, NotTestProject} from '../lib/hcloud.mjs';

// A fake fetch: routes maps "<path>?<query>" to a JSON body (or {status, body}); records calls.
function fakeFetch(routes, calls = []) {
  const f = async (url, init = {}) => {
    const u = new URL(url);
    calls.push({url: String(url), init});
    const key = u.pathname.replace(/^\/v1/, '') + u.search;
    const hit = routes[key];
    if (hit === undefined) return new Response(JSON.stringify({error: {code: 'not_found', message: `no route ${key}`}}), {status: 404});
    const {status = 200, body} = hit.body !== undefined ? hit : {body: hit};
    return new Response(JSON.stringify(body), {status, headers: {'content-type': 'application/json'}});
  };
  f.calls = calls;
  return f;
}

test('refuses a project without the marker key', async () => {
  const c = createClient({token: 't', fetch: fakeFetch({[`/ssh_keys?name=${MARKER_KEY_NAME}`]: {ssh_keys: []}})});
  await assert.rejects(assertTestProject(c), NotTestProject);
});

test('accepts a project with exactly one marker key', async () => {
  const c = createClient({token: 't', fetch: fakeFetch({[`/ssh_keys?name=${MARKER_KEY_NAME}`]: {ssh_keys: [{id: 1}]}})});
  await assertTestProject(c);
});

test('refuses a project with two marker keys', async () => {
  const c = createClient({token: 't', fetch: fakeFetch({[`/ssh_keys?name=${MARKER_KEY_NAME}`]: {ssh_keys: [{id: 1}, {id: 2}]}})});
  await assert.rejects(assertTestProject(c), NotTestProject);
});

test('listAll follows next_page', async () => {
  const f = fakeFetch({
    '/servers?page=1': {servers: [{id: 1}, {id: 2}], meta: {pagination: {page: 1, next_page: 2}}},
    '/servers?page=2': {servers: [{id: 3}], meta: {pagination: {page: 2, next_page: null}}},
  });
  const c = createClient({token: 't', fetch: f});
  const all = await c.listAll('/servers', 'servers');
  assert.deepEqual(all.map((s) => s.id), [1, 2, 3]);
  assert.equal(f.calls.length, 2);
});

test('sends the bearer token to the Hetzner base', async () => {
  const f = fakeFetch({'/servers': {servers: []}});
  await createClient({token: 'abc', fetch: f}).get('/servers');
  assert.equal(f.calls[0].url, 'https://api.hetzner.cloud/v1/servers');
  assert.equal(f.calls[0].init.headers.Authorization, 'Bearer abc');
});

test('a 401 becomes HcloudError with status 401', async () => {
  const f = fakeFetch({'/servers': {status: 401, body: {error: {code: 'unauthorized', message: 'nope'}}}});
  const c = createClient({token: 't', fetch: f});
  await assert.rejects(c.get('/servers'), (e) => e instanceof HcloudError && e.status === 401 && e.code === 'unauthorized' && e.message === 'nope');
});

test('a request that hangs fails after the timeout instead of holding the cleanup', async () => {
  const hang = (url, init) => new Promise((_, reject) => init.signal.addEventListener('abort', () => reject(init.signal.reason)));
  const c = createClient({token: 't', fetch: hang, timeoutMs: 50});
  const t = Date.now();
  await assert.rejects(c.get('/servers/1'), (e) => e.name === 'TimeoutError');
  assert.ok(Date.now() - t < 5000);
});
