// SPDX-License-Identifier: AGPL-3.0-only

// Tests load their configuration through test/test-config.js, which gives the bot listener's secret a throwaway
// file. Loading src/config.js directly would generate keys/bot-notify.token in the checkout (the default path).
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { loadConfig } from './test-config.js';

const DIR = path.dirname(fileURLToPath(import.meta.url));

test('no test loads src/config.js itself (static or dynamic import)', () => {
  const direct = fs.readdirSync(DIR).filter((f) => f.endsWith('.js') && f !== 'test-config.js')
    .filter((f) => /['"]\.\.\/src\/config\.js['"]/.test(fs.readFileSync(path.join(DIR, f), 'utf8')));
  assert.deepEqual(direct, [], 'import { loadConfig } from \'./test-config.js\' instead');
});

test('the bot secret lives in a temporary file, never under the checkout', () => {
  const root = path.resolve(DIR, '..');
  const config = loadConfig({});
  assert.match(config.botToken, /^[0-9a-f]{64}$/);
  assert.ok(!fs.existsSync(path.join(root, 'keys', 'bot-notify.token')));
  assert.equal(loadConfig({ SUSLIK_BOT_TOKEN: 'x' }).botToken, 'x', 'an explicit token still wins');
});
