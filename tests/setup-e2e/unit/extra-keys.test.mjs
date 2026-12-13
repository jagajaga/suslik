// SPDX-License-Identifier: AGPL-3.0-only
// The "More features" key of a run: found in every form a request may carry it, allowed only to the
// new server, and checked on the server without printing it.
import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import {test} from 'node:test';
import {carriedForms, extraKeyTestId} from '../lib/page.mjs';
import {EXTRA_KEY, assertExtraKeys, assertExtraKeysOnVm} from '../bin/run.mjs';
import {KEY_NAMES, KEYS_NOT_ASKED} from '../../../setup/src/keys.js';
import {CHECKED_KEYS} from '../../../setup/src/services.js';
import {KNOWN_SELECTOR} from '../lib/shots.mjs';

// synthetic, made here (a literal would look like a leaked key to the secret scan)
const KEY = ['e2e', 'serp', '0123456789abcdef'.repeat(2)].join('-');
const X = {extraKeys: {SERPAPI_KEY: KEY}};
const SERVER = new Set(['203-0-113-7.sslip.io', '203-0-113-7.nip.io']);
const result = (off) => ({features_off: off});

test('the key is found as it is and base64-encoded at any alignment', () => {
  for (const pre of ['', 'a', 'ab', 'abc', 'SERPAPI_KEY="']) {
    const b64 = Buffer.from(pre + KEY + '"\n').toString('base64');
    assert.ok(carriedForms(KEY).some((f) => b64.includes(f)), JSON.stringify(pre));
  }
  assert.ok(carriedForms(KEY).some((f) => `{"user_data":"x${KEY}y"}`.includes(f)));
  assert.ok(!carriedForms(KEY).some((f) => Buffer.from('nothing of it here at all').toString('base64').includes(f)));
});

test('sent only to the server and stored: passes', () => {
  assertExtraKeys(X, new Map([[KEY, new Set(['203-0-113-7.sslip.io'])]]), result(['FIREFLIES_API_KEY']), SERVER);
});

test('sent to the provider, never sent, or off on the server: fails, naming the check', () => {
  const fails = (carriers, r, check) => assert.throws(() => assertExtraKeys(X, carriers, r, SERVER), (e) => e.check === check);
  fails(new Map([[KEY, new Set(['203-0-113-7.sslip.io', 'api.hetzner.cloud'])]]), result([]), 'extra-key-destinations');
  fails(new Map([[KEY, new Set()]]), result([]), 'extra-key-sent');
  fails(new Map([[KEY, new Set(['203-0-113-7.nip.io'])]]), result(['SERPAPI_KEY']), 'extra-key-stored');
  fails(new Map([[KEY, new Set(['203-0-113-7.nip.io'])]]), {}, 'extra-key-stored');
});

test('on the VM: compared by hash, never printed, mode 600', async () => {
  const sum = createHash('sha256').update(KEY).digest('hex');
  const cmds = [];
  const sshFn = (stdout) => async (ip, keyPath, cmd) => { cmds.push(cmd); return {code: 0, stdout}; };
  await assertExtraKeysOnVm(X, {ip: '203.0.113.7', keyPath: 'k', sshFn: sshFn(`600\n${sum}  -\n`)});
  assert.ok(!cmds.some((c) => c.includes(KEY)) && cmds[0].includes('SERPAPI_KEY'));
  await assert.rejects(assertExtraKeysOnVm(X, {ip: 'x', keyPath: 'k', sshFn: sshFn(`644\n${sum}  -\n`)}), (e) => e.check === 'extra-key-on-server');
  await assert.rejects(assertExtraKeysOnVm(X, {ip: 'x', keyPath: 'k', sshFn: sshFn(`600\n${'0'.repeat(64)}  -\n`)}), (e) => e.check === 'extra-key-on-server');
});

test('every key field is masked in screenshots, whatever it shows', () => {
  assert.equal(extraKeyTestId('FIREFLIES_API_KEY'), 'more-key-fireflies-api-key');
  assert.ok(KNOWN_SELECTOR.includes('[data-testid^="more-key-"]'));
});

// The page asks for the run's key (a services row has its field) and checks it by its shape only: a synthetic value
// would be refused by a live check. A checked key may go to its own service, nowhere else.
test('the run\'s key is one the page asks for and does not check live; a checked key may reach its own service', () => {
  assert.ok(KEY_NAMES.includes(EXTRA_KEY) && !KEYS_NOT_ASKED.includes(EXTRA_KEY) && !CHECKED_KEYS.includes(EXTRA_KEY));
  const ff = {extraKeys: {FIREFLIES_API_KEY: KEY}};
  assertExtraKeys(ff, new Map([[KEY, new Set(['203-0-113-7.sslip.io', 'api.fireflies.ai'])]]), result([]), SERVER);
  assert.throws(() => assertExtraKeys(ff, new Map([[KEY, new Set(['203-0-113-7.sslip.io', 'api.openai.com'])]]), result([]), SERVER),
    (e) => e.check === 'extra-key-destinations');
});
