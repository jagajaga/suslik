// SPDX-License-Identifier: AGPL-3.0-only
import test from 'node:test';
import assert from 'node:assert/strict';
import {probeServer} from '../lib/probe.mjs';

test('probeServer needs an <ip>.sslip.io address', async () => {
  assert.deepEqual(await probeServer('https://example.org'), ['probe: no address to probe']);
});

test('probeServer reports outcomes only, one line per probe, never the address', async () => {
  // 127.0.0.1: nothing listens on 443 or 80 here (or, if something does, it answers): an outcome either way
  const lines = await probeServer('https://127-0-0-1.sslip.io', {timeoutMs: 2000});
  assert.equal(lines.length, 3);
  assert.match(lines[0], /^probe: https, name <ip>\.sslip\.io: (error \S+|no answer|certificate from .*)$/);
  assert.match(lines[1], /^probe: https, name <ip>\.nip\.io: /);
  assert.match(lines[2], /^probe: http port 80: (error \S+|no answer|HTTP \d+.*)$/);
  for (const l of lines) assert.ok(!l.includes('127-0-0-1') && !l.includes('127.0.0.1'));
});
