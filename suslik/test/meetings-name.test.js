// SPDX-License-Identifier: AGPL-3.0-only

// The meetings service is part of Suslik: its former name must not come back. Every spelling of it (with a hyphen,
// underscore, space or nothing between the words, any case) is counted in every tracked file but this guard; only the
// compatibility spots below may carry it, each exactly as often as listed, so a new use fails and a removed one
// shrinks the list.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { loadConfig } from './test-config.js';

const ROOT = path.join(path.dirname(fileURLToPath(import.meta.url)), '..');
const SELF = path.relative(ROOT, fileURLToPath(import.meta.url));
const FORMER = /meeting[-_ ]?sync/gi;

const ALLOWED = {
  // Settings under the old prefix are still read when the new one is unset (cutover safety).
  'deploy/deploy.sh': 3,
  'src/config.js': 2,
  'test/deploy.test.js': 1,
  // The short compatibility note.
  'meetings/README.md': 2,
  // Data outside this repository: the people registry's source tag, the published APK's file name.
  'meetings/server/app/people.py': 2,
  'meetings/server/app/main.py': 1,
  'meetings/server/tests/fake_registry/people_registry.py': 1,
  'meetings/server/tests/test_people.py': 1,
  'meetings/server/tests/test_api.py': 1,
};

/** {file: count} of the former name in tracked text files (this guard excluded). */
export function formerNameCounts (root = ROOT) {
  const files = execFileSync('git', ['ls-files', '-z'], { cwd: root, encoding: 'utf8' }).split('\0').filter(Boolean);
  const found = {};
  for (const f of files) {
    if (f === SELF) continue;
    let buf;
    try { buf = fs.readFileSync(path.join(root, f)); } catch { continue; } // deleted in the working tree
    if (buf.includes(0)) continue; // binary
    const n = (buf.toString('utf8').match(FORMER) || []).length;
    if (n) found[f] = n;
  }
  return found;
}

test('the former name of the meetings service appears only in the listed compatibility spots', () => {
  assert.deepEqual(formerNameCounts(), ALLOWED);
});

test('the guard sees every spelling, in any tracked file', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-name-'));
  execFileSync('git', ['init', '-q'], { cwd: dir });
  fs.writeFileSync(path.join(dir, 'a.md'), 'Meeting Sync meeting-sync MEETING_SYNC_URL meetingSync\n');
  fs.writeFileSync(path.join(dir, 'b.bin'), Buffer.from([0, 1, ...Buffer.from('meeting-sync')]));
  fs.writeFileSync(path.join(dir, 'untracked.md'), 'Meeting Sync');
  execFileSync('git', ['add', 'a.md', 'b.bin'], { cwd: dir });
  assert.deepEqual(formerNameCounts(dir), { 'a.md': 4 });
});

test('the gateway reads SUSLIK_MEETINGS_*, and the old MEETING_SYNC_* names only when the new ones are unset', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-meetings-token-'));
  fs.writeFileSync(path.join(dir, 'new.token'), 'new-token\n');
  fs.writeFileSync(path.join(dir, 'old.token'), 'old-token\n');
  const both = loadConfig({
    SUSLIK_MEETINGS_URL: 'http://meetings:8000', SUSLIK_MEETINGS_TOKEN_FILE: path.join(dir, 'new.token'),
    MEETING_SYNC_URL: 'http://old:8000', MEETING_SYNC_TOKEN_FILE: path.join(dir, 'old.token'),
  });
  assert.deepEqual(both.meetings, { url: 'http://meetings:8000', token: 'new-token' });
  const legacy = loadConfig({ MEETING_SYNC_URL: 'http://old:8000', MEETING_SYNC_TOKEN_FILE: path.join(dir, 'old.token') });
  assert.deepEqual(legacy.meetings, { url: 'http://old:8000', token: 'old-token' });
  assert.deepEqual(loadConfig({}).meetings, { url: '', token: '' });
});
