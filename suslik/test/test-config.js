// SPDX-License-Identifier: AGPL-3.0-only

// loadConfig for tests. The bot listener's secret defaults to keys/bot-notify.token next to the data directory
// and is generated there on first load; tests get a throwaway file of their own instead, so a test run never
// writes a key into the checkout (keys/ is not in git). An explicit SUSLIK_BOT_TOKEN(_FILE) still wins.
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { loadConfig as load } from '../src/config.js';

const KEYS = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-keys-'));
const TOKEN_FILE = path.join(KEYS, 'bot-notify.token');

export function loadConfig (env = {}) {
  // No subscription token unless a test names a database: a run never reads the host's OpenClaw state.
  return load({ SUSLIK_BOT_TOKEN_FILE: TOKEN_FILE, SUSLIK_MAC_TOOLS_TOKEN_FILE: path.join(KEYS, 'mac-tools.token'), SUSLIK_CLAUDE_TOKEN_DB: '', ...env });
}
