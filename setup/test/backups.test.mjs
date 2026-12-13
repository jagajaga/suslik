// SPDX-License-Identifier: AGPL-3.0-only
// The Backups step's rules (src/backups.js): the choice is the person's (never "no backups" by default), the bucket's
// four values and their shapes, the gate events, and what the progress row and the done screen say. Invented values.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { test } from 'node:test';
import {
  BACKUP_HOW, BACKUP_KEY_NAMES, BACKUP_SKIP_WARNING, HETZNER_LOCATIONS, SPACES_REGIONS, backupEvents, backupLine, backupProgress,
  backupChoices, backupsModel, defaultChoice, endpointHost, hetznerBoxLocationFor, hetznerLocationFor, spacesRegionFor,
} from '../src/backups.js';
import { FEATURE_KEY_CODES } from '../src/wire.js';
import { safeLink } from '../src/links.js';
import { doneModel } from '../src/done.js';
import { progressModel } from '../src/progress.js';

const repo = join(import.meta.dirname, '../..');
const KEYS = { accessKey: ' INVENTEDACCESS01 ', secretKey: 'invented/secret+0123456789abcdef' };

test('the page, the wire, the server and the checker name the same values', () => {
  const status = readFileSync(join(repo, 'stack/setup/status.py'), 'utf8');
  const server = [...status.slice(status.indexOf('BACKUP_KEYS = (')).split(')')[0].matchAll(/"([A-Z0-9_]+)"/g)].map((m) => m[1]);
  const dest = readFileSync(join(repo, 'scripts/backup_dest.py'), 'utf8');
  const tuple = (name) => {
    const at = dest.indexOf(`\n${name} = (`);
    return at < 0 ? null : [...dest.slice(at).split(')')[0].matchAll(/"([A-Z0-9_]+)"/g)].map((m) => m[1]);
  };
  assert.deepEqual(BACKUP_KEY_NAMES, server);
  // the checker's bucket keys, then its Storage Box keys
  assert.deepEqual(BACKUP_KEY_NAMES.slice(0, 4), tuple('KEYS'));
  assert.deepEqual(BACKUP_KEY_NAMES.slice(4), tuple('BOX_KEYS'));
  assert.deepEqual(BACKUP_KEY_NAMES.map((k) => FEATURE_KEY_CODES[k]), [26, 27, 28, 29, 30, 31, 32]);
});

test('on Linux "later, in the app" is picked (the inbox reminds); the cloud provider\'s own storage is suggested; no backups is a choice', () => {
  assert.equal(defaultChoice(null), 'later');
  assert.deepEqual(backupsModel({ choice: 'later' }), { ready: true, errors: {}, endpoint: '', values: {} });
  // the cloud's own storage, made for the person by the page with the cloud token (backup-auto.js)
  assert.equal(defaultChoice('hetzner'), 'storagebox');
  assert.equal(defaultChoice('digitalocean'), 'spaces');
  assert.deepEqual(backupChoices('hetzner'), ['storagebox', 's3', 'none']);
  assert.deepEqual(backupChoices('digitalocean'), ['spaces', 's3', 'none']);
  assert.deepEqual(backupChoices(null), ['later', 'hetzner', 'digitalocean', 's3', 'none']);
  assert.deepEqual(backupsModel({ choice: 'storagebox' }), { ready: true, errors: {}, endpoint: '', values: {}, auto: 'storagebox' });
  assert.deepEqual(backupsModel({}).ready, false);
  assert.ok(backupsModel({ choice: null }).errors.choice);
  assert.deepEqual(backupsModel({ choice: 'none' }), { ready: true, errors: {}, endpoint: '', values: {} });
});

test('Hetzner and DigitalOcean: the endpoint follows the place; the bucket may be left to the server', () => {
  const h = backupsModel({ choice: 'hetzner', place: 'hel1', ...KEYS });
  assert.equal(h.ready, true);
  assert.deepEqual(h.values, { BACKUP_S3_ENDPOINT: 'hel1.your-objectstorage.com', BACKUP_S3_ACCESS_KEY: 'INVENTEDACCESS01', BACKUP_S3_SECRET_KEY: KEYS.secretKey });
  const d = backupsModel({ choice: 'digitalocean', region: 'fra1', bucket: 'my-space', ...KEYS });
  assert.deepEqual(d.values.BACKUP_S3_ENDPOINT, 'fra1.digitaloceanspaces.com');
  assert.equal(d.values.BACKUP_S3_BUCKET, 'my-space');
});

test('another S3 service needs its address and a bucket', () => {
  assert.ok(backupsModel({ choice: 's3', ...KEYS }).errors.endpoint);
  assert.ok(backupsModel({ choice: 's3', endpoint: 's3.example.net', ...KEYS }).errors.bucket);
  const m = backupsModel({ choice: 's3', endpoint: 'https://S3.Example.net/', bucket: 'b-1', ...KEYS });
  assert.equal(m.ready, true);
  assert.equal(m.values.BACKUP_S3_ENDPOINT, 's3.example.net');
  for (const endpoint of ['http://s3.example.net', 's3.example.net:9000', 'https://s3.example.net/path', 'localhost', 'a b.example']) {
    assert.ok(backupsModel({ choice: 's3', endpoint, bucket: 'b-1', ...KEYS }).errors.endpoint, endpoint);
  }
  assert.equal(endpointHost(' https://h.example.com/ '), 'h.example.com');
});

test('bucket and key shapes are the gate\'s and the server\'s', () => {
  for (const bucket of ['ab', 'Bucket', 'b_1', '-b1', 'a..b', 'x'.repeat(64)]) {
    assert.ok(backupsModel({ choice: 'hetzner', bucket, ...KEYS }).errors.bucket, bucket);
  }
  assert.ok(backupsModel({ choice: 'hetzner', secretKey: KEYS.secretKey }).errors.accessKey);
  assert.ok(backupsModel({ choice: 'hetzner', accessKey: 'ACCESS01', secretKey: 'short' }).errors.secretKey);
  assert.ok(backupsModel({ choice: 'hetzner', accessKey: 'has space', secretKey: KEYS.secretKey }).errors.accessKey);
  assert.ok(backupsModel({ choice: 'hetzner', accessKey: 'ACCESS01', secretKey: 'quote"d-secret-1234' }).errors.secretKey);
});

test('the gate events are the values as secrets, none when nothing is ready', () => {
  assert.deepEqual(backupEvents({ choice: 'hetzner', place: 'nbg1', ...KEYS }), [
    { kind: 'setSecret', key: 'BACKUP_S3_ENDPOINT', value: 'nbg1.your-objectstorage.com' },
    { kind: 'setSecret', key: 'BACKUP_S3_ACCESS_KEY', value: 'INVENTEDACCESS01' },
    { kind: 'setSecret', key: 'BACKUP_S3_SECRET_KEY', value: KEYS.secretKey },
  ]);
  assert.deepEqual(backupEvents({ choice: 'none' }), []);
  assert.throws(() => backupEvents({ choice: 'hetzner' }));
});

test('the bucket stands near the server', () => {
  assert.equal(hetznerLocationFor('nbg1'), 'nbg1');
  assert.equal(hetznerLocationFor('hel1'), 'hel1');
  assert.equal(hetznerLocationFor('ash'), 'fsn1');
  assert.equal(hetznerLocationFor(''), 'fsn1');
  assert.equal(spacesRegionFor('fra1'), 'fra1');
  assert.equal(spacesRegionFor('nyc1'), 'nyc3');
  assert.equal(spacesRegionFor('sfo1'), 'sfo3');
  assert.equal(spacesRegionFor('xyz9'), 'ams3');
  assert.ok(HETZNER_LOCATIONS.length === 3 && SPACES_REGIONS.length === 12);
});

test('the console steps are links the page may open, and say what it costs', () => {
  for (const id of ['hetzner', 'digitalocean']) {
    assert.equal(safeLink(BACKUP_HOW[id].url), BACKUP_HOW[id].url, id);
    assert.equal(BACKUP_HOW[id].steps.length, 3, id);
    assert.match(BACKUP_HOW[id].cost, /month/);
  }
  assert.match(BACKUP_HOW.hetzner.steps.join(' '), /Security ▸ S3 Credentials ▸ Generate credentials/);
  assert.match(BACKUP_SKIP_WARNING, /Settings ▸ Backups/);
});

test('the done screen says where backups go and how the first one went, honestly', () => {
  const on = backupLine({ state: 'on', where: 'Hetzner Object Storage, bucket suslik-backup-abcdefghij', first: 'ok', message: null });
  assert.equal(on.tone, 'ok');
  assert.match(on.text, /^Backups: on, to Hetzner Object Storage, bucket suslik-backup-abcdefghij\. The first backup worked/);
  // the key itself is on the done screen, with its own "saved" check (done.js), not pushed to the app
  assert.doesNotMatch(on.text, /backup key/);
  const firstFailed = backupLine({ state: 'on', where: 'x', first: 'failed', message: 'The first backup failed: no space. Try again.' });
  assert.equal(firstFailed.tone, 'error');
  assert.match(firstFailed.text, /did not work\. The first backup failed: no space/);
  const refused = backupLine({ state: 'failed', where: 'fsn1.your-objectstorage.com', first: null, message: 'The storage did not accept these keys. Backups are off until you set them up in the Suslik app: Settings ▸ Backups.' });
  assert.equal(refused.tone, 'error');
  assert.match(refused.text, /^Backups: off\. The storage did not accept/);
  assert.equal(backupLine({ state: 'off', message: 'No place for backups was given.' }).tone, 'warn');
  assert.match(backupLine(null).text, /did not say/);
  assert.equal(backupLine({ state: 'on', first: 'running' }).tone, 'warn');
});

test('the done model shows the Backups section only when the server says something', () => {
  const base = { server_url: 'https://k7m2qx-203-0-113-7.sslip.io', pair_code: 'ABCD2345', pair_expires: 1795000900, graph: 'on',
    owner: { username: 'owner', password: 'pw-example', totp_uri: 'otpauth://totp/S:o?secret=JBSWY3DPEHPK3PXP' } };
  assert.equal(doneModel(base, 0).backup, null, 'an older server');
  assert.equal(doneModel({ ...base, backup: { state: 'on', where: 'w', first: 'ok' } }, 0).backup.tone, 'ok');
});

test('the progress row of the first backup says what the server is doing', () => {
  assert.equal(backupProgress(null), null);
  assert.match(backupProgress({ state: 'checking' }), /Checking the bucket/);
  assert.match(backupProgress({ state: 'on', first: 'running' }), /first backup/);
  assert.match(backupProgress({ state: 'failed' }), /Setup goes on/);
  let m = progressModel(null, { type: 'start', mode: 'linux', provider: null }, 0);
  m = progressModel(m, { type: 'status', http: 200, body: {
    steps: [{ id: 'assistant', state: 'done', started: 1, finished: 9 }, { id: 'backups', state: 'running', started: 10, finished: null },
      { id: 'suslik', state: 'pending', started: null, finished: null }],
    failed: null, action: null, done: false, result: null, backup: { state: 'on', where: 'w', first: 'running', message: null } } }, 20_000);
  const row = m.rows.find((r) => r.id === 'backups');
  assert.equal(row.label, 'First backup');
  assert.match(row.note, /Making the first backup/);
});

test('the done screen says where chat photos and files are kept, as the server said', () => {
  const base = { server_url: 'https://k7m2qx-203-0-113-7.sslip.io', pair_code: 'ABCD2345', pair_expires: 1795000900, graph: 'on',
    owner: { username: 'owner', password: 'pw-example', totp_uri: 'otpauth://totp/S:o?secret=JBSWY3DPEHPK3PXP' } };
  const off = doneModel({ ...base, backup: { state: 'off', media: "Photos and files from your chats are kept on this server's disk, encrypted." } }, 0);
  assert.match(off.media, /this server's disk/);
  assert.equal(doneModel({ ...base, backup: { state: 'on', first: 'ok', media: ' ' } }, 0).media, null);
  assert.match(BACKUP_SKIP_WARNING, /own disk/);
});
