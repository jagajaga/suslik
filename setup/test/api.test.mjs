// SPDX-License-Identifier: AGPL-3.0-only
//   node --test setup/test/api.test.mjs
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createApi } from '../src/api.js';
import { encodeEvent } from '../src/wire.js';

function fakeGate() {
  const sent = [];
  const subs = [];
  return {
    sent,
    emit: (item) => { for (const cb of [...subs]) cb(item); },
    send: (ev) => { encodeEvent(ev); sent.push(ev); }, // every event must fit the wire
    onOutput: (cb) => { subs.push(cb); return () => subs.splice(subs.indexOf(cb), 1); },
  };
}

test('each action sends the one event the wire expects', () => {
  const gate = fakeGate();
  const api = createApi(gate);
  api.chooseCloud('hetzner');
  api.chooseLinux();
  api.setSecret('cloudToken', 'tok_A1');
  api.setAnswer('ownerName', 'Ada');
  api.setRelease({ version: 'v1.2.3', sha256: 'b'.repeat(64), url: 'https://example.org/s.sh', prerelease: false });
  api.checkToken();
  api.loadCatalog();
  api.create({ region: 'fsn1', size: 'cx32', name: 'suslik-ab12' });
  api.tick();
  api.deleteServer();
  api.setLinuxServer('203.0.113.7');
  api.resume('4711', 'suslik-ab12');
  api.sendLinuxAnswers();
  api.renderCloudInit();
  api.serverShown('203.0.113.7');
  api.retry();
  assert.deepEqual(gate.sent, [
    { kind: 'chooseCloud', provider: 'hetzner' },
    { kind: 'chooseLinux' },
    { kind: 'setSecret', key: 'cloudToken', value: 'tok_A1' },
    { kind: 'setAnswer', key: 'ownerName', value: 'Ada' },
    { kind: 'setRelease', version: 'v1.2.3', sha256: 'b'.repeat(64), url: 'https://example.org/s.sh', prerelease: false },
    { kind: 'checkToken' },
    { kind: 'loadCatalog' },
    { kind: 'create', region: 'fsn1', size: 'cx32', name: 'suslik-ab12' },
    { kind: 'tick' },
    { kind: 'delete' },
    { kind: 'setLinuxServer', text: '203.0.113.7' },
    { kind: 'resume', serverId: '4711', name: 'suslik-ab12' },
    { kind: 'sendLinuxAnswers' },
    { kind: 'renderCloudInit' },
    { kind: 'serverShown', ip: '203.0.113.7' },
    { kind: 'retry' },
  ]);
});

test('sendSigninCode stores the code as a secret, then sends it', () => {
  const gate = fakeGate();
  createApi(gate).sendSigninCode('abc#123');
  assert.deepEqual(gate.sent, [
    { kind: 'setSecret', key: 'signinCode', value: 'abc#123' },
    { kind: 'sendSigninCode' },
  ]);
});

test('only the fields the wire knows are passed on', () => {
  const gate = fakeGate();
  const api = createApi(gate);
  api.create({ region: 'fsn1', size: 'cx32', name: 'n', extra: 'x' });
  api.setRelease({ version: 'v1', sha256: 's', url: 'u', prerelease: true, more: 1 });
  assert.deepEqual(Object.keys(gate.sent[0]), ['kind', 'region', 'size', 'name']);
  assert.deepEqual(Object.keys(gate.sent[1]), ['kind', 'version', 'sha256', 'url', 'prerelease']);
});

test('on(kind) hears only that kind and stops when unsubscribed', () => {
  const gate = fakeGate();
  const api = createApi(gate);
  const heard = [];
  const off = api.on('tokenOk', (it) => heard.push(it));
  gate.emit({ kind: 'tokenOk' });
  gate.emit({ kind: 'tokenRejected', status: 401 });
  off();
  gate.emit({ kind: 'tokenOk' });
  assert.deepEqual(heard, [{ kind: 'tokenOk' }]);
});

test('page code cannot hand the gate a response through the api', () => {
  const api = createApi(fakeGate());
  assert.equal(api.response, undefined);
  assert.equal(api.netError, undefined);
  assert.ok(!/['"](?:response|netError)['"]/.test(readFileSync(new URL('../src/api.js', import.meta.url), 'utf8')));
});
