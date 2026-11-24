// SPDX-License-Identifier: AGPL-3.0-only
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { cloudHowTo, cloudNext, errorCopy, newServerName, TOKEN_ADVICE } from '../src/cloud.js';
import { viewCanGo, viewGo, viewHoldsServer, viewStart } from '../src/state.js';

const body = (o) => new TextEncoder().encode(JSON.stringify(o));

test('error copy for each provider status', () => {
  assert.equal(errorCopy('check', 401, body({})), 'The provider did not accept this token.');
  assert.equal(errorCopy('create', 403, body({})), 'This token can only read. Create a Read & Write token.');
  assert.equal(errorCopy('create', 412, body({})), 'This size is not available in this region right now. Pick another region or size.');
  assert.equal(errorCopy('create', 422, body({})), 'This size is not available in this region right now. Pick another region or size.');
  assert.equal(errorCopy('create', 429, body({})), 'The provider is rate limiting; wait a minute and try again.');
  assert.equal(errorCopy('check', 429, body({})), 'The provider is rate limiting; wait a minute and try again.');
});

test('other statuses show the status and the provider message', () => {
  assert.equal(errorCopy('create', 500, body({ error: { message: 'boom' } })), 'The provider answered 500: boom');
  assert.equal(errorCopy('create', 400, body({ message: 'bad name' })), 'The provider answered 400: bad name');
  assert.equal(errorCopy('getServer', 403, body({ error: { message: 'nope' } })), 'The provider answered 403: nope');
  assert.equal(errorCopy('create', 502, new TextEncoder().encode('<html>')), 'The provider answered 502.');
});

test('server name is suslik- and four of a-z0-9', () => {
  const pattern = new RegExp('^suslik-[a-z0-9]{4}$');
  for (let i = 0; i < 200; i++) assert.match(newServerName(), pattern);
});

test('server name skips biased bytes and maps the rest evenly', () => {
  const feed = [255, 253, 0, 1, 35, 36];
  const name = newServerName((a) => { a.set(feed); return a; });
  assert.equal(name, 'suslik-ab9a');
});

test('token advice and per-provider how-to', () => {
  assert.equal(TOKEN_ADVICE, 'Create the token in a fresh project, and revoke it after setup.');
  assert.match(cloudHowTo('hetzner'), new RegExp('Hetzner'));
  assert.match(cloudHowTo('digitalocean'), new RegExp('DigitalOcean'));
});

test('cloud phases follow the happy path and recover from errors', () => {
  let p = 'provider';
  for (const [event, want] of [['pickProvider', 'token'], ['check', 'checking'], ['tokenOk', 'catalog'], ['catalogReady', 'ready'], ['create', 'creating'], ['serverKnown', 'known']]) {
    p = cloudNext(p, event);
    assert.equal(p, want);
  }
  assert.equal(cloudNext('checking', 'tokenRejected'), 'token');
  assert.equal(cloudNext('creating', 'createFailed'), 'ready');
  assert.equal(cloudNext('provider', 'pickOther'), 'other');
  assert.equal(cloudNext('known', 'deleted'), 'provider');
  assert.equal(cloudNext('token', 'create'), 'token');
});

test('view moves hero -> path -> ai -> progress -> done or failed', () => {
  let v = viewStart();
  v = viewGo(v, 'choose', 'cloud');
  assert.deepEqual(v, { name: 'path', path: 'cloud' });
  v = viewGo(viewGo(v, 'next'), 'next');
  assert.equal(v.name, 'progress');
  assert.equal(viewHoldsServer(v), true);
  assert.equal(viewGo(v, 'done').name, 'done');
  const failed = viewGo(v, 'fail');
  assert.equal(viewHoldsServer(failed), true);
  assert.equal(viewGo(failed, 'retry').name, 'progress');
  assert.equal(viewHoldsServer(viewGo(v, 'done')), false);
});

test('view refuses jumps and unknown paths', () => {
  assert.throws(() => viewGo(viewStart(), 'next'));
  assert.throws(() => viewGo(viewStart(), 'choose', 'moon'));
  assert.equal(viewCanGo(viewGo(viewStart(), 'choose', 'mac'), 'back'), true);
  assert.equal(viewGo(viewGo(viewStart(), 'choose', 'mac'), 'back').path, null);
});
