// SPDX-License-Identifier: AGPL-3.0-only
// The relay report (relay.js): the page's topic and mac are the server's (scripts/setup_boot.py, whose test vectors these
// are), and the page takes an address only with the right mac for its own setup code.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { webcrypto } from 'node:crypto';
import { relayAddress, relayMac, relayTopic } from '../src/relay.js';

const subtle = webcrypto.subtle;
const CODE_A = 'A'.repeat(52);
const CODE_B = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567ABCDEFGHIJKLMNOPQRST';
const line = (report) => JSON.stringify({ id: 'x', event: 'message', message: JSON.stringify(report) });

test('topic and mac match the server\'s vectors', async () => {
  assert.equal(await relayTopic(CODE_A, subtle), 'f961b74dc39258180de7585cd430429c');
  assert.equal(await relayMac(CODE_A, 'https://k7m2qx-203-0-113-7.sslip.io', subtle), 'c380cf75a7912b0b3037871e35b57ad355d4d7765830b9cebdeea8c1f33cfdcf');
  assert.equal(await relayTopic(CODE_B, subtle), '0b1ed582b1f52ab10f00700a7047ded6');
  assert.equal(await relayMac(CODE_B, 'https://home.example.com', subtle), '4c9ac2f6be43553af10874b96cb1d106ef5892779190567e5be86fe3a6429d9a');
});

test('only a report signed with this setup code is taken; the newest good one wins', async () => {
  const good = { v: 1, address: 'https://k7m2qx-203-0-113-7.sslip.io', mac: 'c380cf75a7912b0b3037871e35b57ad355d4d7765830b9cebdeea8c1f33cfdcf' };
  const forged = { v: 1, address: 'https://evil.example.com', mac: 'c380cf75a7912b0b3037871e35b57ad355d4d7765830b9cebdeea8c1f33cfdcf' };
  assert.equal(await relayAddress(line(good) + '\n' + line(forged) + '\n', CODE_A, subtle), good.address);
  assert.equal(await relayAddress(line(forged), CODE_A, subtle), null);
  assert.equal(await relayAddress(line(good), CODE_B, subtle), null);
  assert.equal(await relayAddress('not json\n{"event":"open"}\n', CODE_A, subtle), null);
  assert.equal(await relayAddress('', CODE_A, subtle), null);
});
