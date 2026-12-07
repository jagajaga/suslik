// SPDX-License-Identifier: AGPL-3.0-only
// Where backups go, made for the person (src/backup-auto.js): a Hetzner Storage Box once the server shows its key, or a
// DigitalOcean Spaces key at Create; the server's keys wait for it; what was made is deleted with the server. Invented.
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { AUTO_TEXT, BOX_WAIT_MS, backupAutomation, boxState, newBoxPassword, spacesKeyOf } from '../src/backup-auto.js';

const PUB = 'ssh-ed25519 ' + 'A'.repeat(68) + ' suslik-backup';

function world(provider, region = 'nbg1') {
  const calls = [];
  const handlers = {};
  const timers = [];
  let t = 0;
  const api = new Proxy({}, {
    get: (_, name) => (name === 'on' ? (kind, cb) => { handlers[kind] = cb; return () => { delete handlers[kind]; }; }
      : (...a) => calls.push([name, ...a])),
  });
  const a = backupAutomation({ api, provider, region, serverName: 'suslik-ab12', now: () => t,
    later: (f, ms) => { const x = { f, ms }; timers.push(x); return () => {}; } });
  return { a, calls, note: (kind, n) => handlers[kind](n), timers, tick: (ms) => { t += ms; const x = timers.shift(); if (x) x.f(); } };
}

test('the box password keeps Hetzner\'s policy: long, upper, lower, digit and a special character', () => {
  for (let i = 0; i < 50; i++) {
    const pw = newBoxPassword();
    assert.ok(pw.length >= 12 && pw.length <= 128, pw.length);
    assert.match(pw, /[A-Z]/); assert.match(pw, /[a-z]/); assert.match(pw, /[0-9]/); assert.match(pw, /[-]/);
    assert.match(pw, /^[A-Za-z0-9-]+$/);
  }
  assert.notEqual(newBoxPassword(), newBoxPassword());
});

test('hetzner: Create sends the kind and the box password only; the box is made once the server shows its key', () => {
  const w = world('hetzner', 'hel1');
  w.a.atCreate();
  assert.deepEqual(w.calls.map((c) => c.slice(0, 2)), [['setSecret', 'BACKUP_KIND'], ['setSecret', 'boxPassword']]);
  w.a.onStatus({ steps: [] });
  assert.equal(w.calls.length, 2, 'no key yet: nothing made');
  w.a.onStatus({ backup_ssh_key: PUB });
  w.a.onStatus({ backup_ssh_key: PUB });
  assert.deepEqual(w.calls.slice(2), [['setAnswer', 'backupSshKey', PUB], ['createStorageBox', { name: 'suslik-ab12-backups', place: 'hel1' }]]);
  assert.equal(w.a.text(), AUTO_TEXT.boxMaking);
});

test('hetzner: the keys wait for the box, which is polled until it is active, then carry its address and user', () => {
  const w = world('hetzner');
  w.a.atCreate();
  w.a.onStatus({ backup_ssh_key: PUB });
  let sent = 0;
  w.a.sendKeys(() => { sent++; });
  assert.equal(sent, 0);
  w.note('storageBox', { op: 'create', status: 201, body: JSON.stringify({ storage_box: { id: 42, status: 'initializing', server: null, username: null } }) });
  assert.equal(w.a.boxId(), 42);
  w.tick(5000);
  assert.deepEqual(w.calls.at(-1), ['getStorageBox', 42]);
  w.note('storageBox', { op: 'get', status: 200, body: JSON.stringify({ storage_box: { id: 42, status: 'initializing', server: null, username: null } }) });
  assert.equal(sent, 0);
  w.tick(5000);
  w.note('storageBox', { op: 'get', status: 200, body: JSON.stringify({ storage_box: { id: 42, status: 'active', server: 'u123456.your-storagebox.de', username: 'u123456' } }) });
  assert.deepEqual(w.calls.slice(-2), [['setSecret', 'BACKUP_SFTP_HOST', 'u123456.your-storagebox.de'], ['setSecret', 'BACKUP_SFTP_USER', 'u123456']]);
  assert.equal(sent, 1);
  assert.equal(w.a.text(), AUTO_TEXT.boxReady);
  w.a.deleteMade();
  assert.deepEqual(w.calls.at(-1), ['deleteStorageBox', 42]);
});

test('hetzner: a refused create, or a box that never becomes active, sends the keys without it and says so', () => {
  const w = world('hetzner');
  w.a.atCreate();
  w.a.onStatus({ backup_ssh_key: PUB });
  let sent = 0;
  w.a.sendKeys(() => { sent++; });
  w.note('storageBox', { op: 'create', status: 403, body: '{"error":{"code":"forbidden"}}' });
  assert.equal(sent, 1);
  assert.equal(w.a.text(), AUTO_TEXT.boxFailed);
  assert.ok(!w.calls.some((c) => c[1] === 'BACKUP_SFTP_HOST'));
  const v = world('hetzner');
  v.a.atCreate();
  v.a.onStatus({ backup_ssh_key: PUB });
  v.note('storageBox', { op: 'create', status: 201, body: JSON.stringify({ storage_box: { id: 7, status: 'initializing' } }) });
  for (let i = 0; i < BOX_WAIT_MS / 5000 + 3; i++) { v.tick(5000); if (v.a.text() === AUTO_TEXT.boxFailed) break; v.note('storageBox', { op: 'get', status: 200, body: JSON.stringify({ storage_box: { id: 7, status: 'initializing' } }) }); }
  assert.equal(v.a.text(), AUTO_TEXT.boxFailed);
});

test('digitalocean: the Spaces key is made at Create and its halves go to the server as the bucket\'s keys', () => {
  const w = world('digitalocean', 'nyc1');
  w.a.atCreate();
  assert.deepEqual(w.calls, [['setSecret', 'BACKUP_KIND', 's3'], ['createSpacesKey', 'suslik-backups-suslik-ab12']]);
  let sent = 0;
  w.a.sendKeys(() => { sent++; });
  w.note('spacesKey', { op: 'create', status: 201, body: JSON.stringify({ key: { name: 'k', access_key: 'DO00INVENTED', secret_key: 'invented/secret+0123456789', grants: [] } }) });
  assert.deepEqual(w.calls.slice(2), [['setSecret', 'BACKUP_S3_ENDPOINT', 'nyc3.digitaloceanspaces.com'],
    ['setSecret', 'BACKUP_S3_ACCESS_KEY', 'DO00INVENTED'], ['setSecret', 'BACKUP_S3_SECRET_KEY', 'invented/secret+0123456789']]);
  assert.equal(sent, 1);
  w.a.deleteMade();
  assert.deepEqual(w.calls.at(-1), ['deleteSpacesKey']);
});

test('the answers are read strictly', () => {
  assert.deepEqual(boxState('not json'), { ready: false, host: null, user: null, id: null });
  assert.equal(boxState(JSON.stringify({ storage_box: { id: 1, status: 'active', server: 'h', username: null } })).ready, false);
  assert.equal(spacesKeyOf(JSON.stringify({ key: { access_key: 'a' } })), null);
});

test('hetzner: a create with no answer is looked up by its name, and the box found is polled', () => {
  const w = world('hetzner');
  w.a.atCreate();
  w.a.onStatus({ backup_ssh_key: PUB });
  w.note('storageBox', { op: 'create', status: 0, body: '' });
  assert.deepEqual(w.calls.at(-1), ['getStorageBox']);
  w.note('storageBox', { op: 'find', status: 200, body: JSON.stringify({ storage_boxes: [{ id: 5, name: 'other' }, { id: 77, name: 'suslik-ab12-backups' }] }) });
  assert.equal(w.a.boxId(), 77);
  w.tick(5000);
  assert.deepEqual(w.calls.at(-1), ['getStorageBox', 77]);
});
