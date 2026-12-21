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

test('backups: the Storage Box and Spaces key actions, and their notes', () => {
  const gate = fakeGate();
  const api = createApi(gate);
  api.setSecret('boxPassword', 'Abcdefghij1-Abcdefghij1-');
  api.setAnswer('backupSshKey', 'ssh-ed25519 AAAA root@x');
  api.setSecret('BACKUP_KIND', 'storagebox');
  api.setSecret('BACKUP_SFTP_HOST', 'u123456.your-storagebox.de');
  api.setSecret('BACKUP_SFTP_USER', 'u123456');
  api.createStorageBox({ name: 'suslik-ab12-backups', place: 'fsn1', extra: 1 });
  api.getStorageBox(4242);
  api.getStorageBox();
  api.deleteStorageBox(4242);
  api.createSpacesKey('suslik-ab12-backups');
  api.deleteSpacesKey();
  assert.deepEqual(gate.sent.slice(5), [
    { kind: 'createStorageBox', name: 'suslik-ab12-backups', place: 'fsn1' },
    { kind: 'getStorageBox', id: '4242' },
    { kind: 'getStorageBox', id: '' },
    { kind: 'deleteStorageBox', id: '4242' },
    { kind: 'createSpacesKey', name: 'suslik-ab12-backups' },
    { kind: 'deleteSpacesKey' },
  ]);
  const heard = [];
  api.on('storageBox', (n) => heard.push(n));
  gate.emit({ kind: 'storageBox', op: 'get', status: 200, body: '{}' });
  gate.emit({ kind: 'spacesKey', op: 'create', status: 201, body: '{}' });
  assert.deepEqual(heard, [{ kind: 'storageBox', op: 'get', status: 200, body: '{}' }]);
});

test('key checks, the relay poll and the late keys round, and their notes', () => {
  const gate = fakeGate();
  const api = createApi(gate);
  api.checkKey('anthropicKey');
  api.checkKey('FIREFLIES_API_KEY');
  api.pollRelay('0123456789abcdef0123456789abcdef');
  api.sendKeysLate();
  assert.deepEqual(gate.sent, [
    { kind: 'checkKey', key: 'anthropicKey' },
    { kind: 'checkKey', key: 'FIREFLIES_API_KEY' },
    { kind: 'pollRelay', topic: '0123456789abcdef0123456789abcdef' },
    { kind: 'sendKeysLate' },
  ]);
  assert.throws(() => api.checkKey('noSuchKey'));
  const heard = [];
  api.on('keyChecked', (n) => heard.push(n));
  api.on('relay', (n) => heard.push(n));
  gate.emit({ kind: 'keyChecked', key: 'anthropicKey', status: 401 });
  gate.emit({ kind: 'relay', status: 200, body: '{}' });
  assert.deepEqual(heard, [{ kind: 'keyChecked', key: 'anthropicKey', status: 401 }, { kind: 'relay', status: 200, body: '{}' }]);
});
