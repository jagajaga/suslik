// SPDX-License-Identifier: AGPL-3.0-only
// Without the pre-release module (a release build), pre-release input is refused, not half-handled.
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { answerEvents } from '../src/answers.js';
import { linuxCommand } from '../src/linux.js';

const CODE = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567ABCDEFGHIJKLMNOPQRST';

test('no pre-release module: no token answers and no pre-release command', () => {
  const form = { choice: 'claude-subscription', name: 'Zoe', tz: 'UTC', cloud: true, origin: 'null', prerelease: true, downloadToken: 'tok' };
  assert.throws(() => answerEvents(form), /no pre-release support/);
  assert.throws(() => linuxCommand({ prerelease: true, setupUrl: 'https://example.org/setup.sh' }, CODE), /no pre-release support/);
  assert.doesNotThrow(() => answerEvents({ ...form, prerelease: false }));
});
