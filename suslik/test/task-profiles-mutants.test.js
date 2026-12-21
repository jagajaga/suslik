// SPDX-License-Identifier: AGPL-3.0-only
// Every guard of the task profiles (src/task-profiles.js, the bot listener's take route in src/server.js, the plugin's
// hook) can fail: each mutant copies src/, test/, contracts/ and the plugin inside the package, breaks one rule in the copy, and
// test/task-profiles.test.js must then fail.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const PKG = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const TP = 'src/task-profiles.js';

const MUTANTS = [
  ['a hook session is an inbound task', TP, "if (head === 'hook') return 'inbound';", "if (head === 'hook') return 'direct';"],
  ['only a proven owner requester is direct', TP, 'if (requester?.senderIsOwner === true) return', 'if (requester?.senderIsOwner) return'],
  ['someone else\'s chat is not direct', TP, "return !chat.deleted && Number(chat.user_id) === 1 ? 'direct' : 'other';", "return 'direct';"],
  ['a sub-agent is restricted', TP, "if (head === 'subagent') return 'other';", ''],
  ['graphiti search is closed to restricted tasks', TP, "if (GRAPHITI_WRITES.has(name) || profile === 'direct') return { ok: true, profile };", 'return { ok: true, profile };'],
  ['locked-away contours are out by default', TP, '.filter((c) => !c.separate_storage)', '.filter(() => true)'],
  ['a claim is used once', TP, 'match[0].used = true;', ''],
  ['a claim matches its arguments', TP, 'c.tool === t && Object.keys(c.params).every((k) => canonical(c.params[k]) === canonical(a[k]))', 'c.tool === t'],
  ['two tasks at once get what both may see', TP, 'if (ids.length === 1) {', 'if (true) {'],
  ['a claim expires', TP, 'this.claims = this.claims.filter((c) => !c.used && c.at >= cutoff);', 'this.claims = this.claims.filter((c) => !c.used);'],
  ['his own chats only can be full', TP, "if (!RESTRICTED.includes(id)) throw new TaskProfilesError(400, 'Your own chats always read everything');", ''],
  ['graph-tools takes with the circles bearer, not the bot secret', 'src/server.js', 'req.url.startsWith(PROFILES_TAKE_PATH) ? circlesBearer() : token', 'token'],
  ['the plugin fails closed', 'openclaw-plugin/suslik-cards/index.js', "return { block: true, blockReason: `Suslik is unreachable (${e.message}), so memory cannot be read in this task now.` };", 'return undefined;'],
  ['the plugin claims graphiti too', 'openclaw-plugin/suslik-cards/index.js', "const PROFILE_TOOL_PREFIXES = ['graph-tools__', 'graphiti__'];", "const PROFILE_TOOL_PREFIXES = ['graph-tools__'];"],
];

function runCopy (mutate) {
  const dir = fs.mkdtempSync(path.join(PKG, '.mutant-'));
  try {
    for (const d of ['src', 'assets', 'connectors', 'contracts', 'openclaw-plugin']) fs.cpSync(path.join(PKG, d), path.join(dir, d), { recursive: true });
    fs.cpSync(path.join(PKG, 'test'), path.join(dir, 'test'), { recursive: true, filter: (p) => !/mutants/.test(path.basename(p)) });
    if (mutate) mutate(dir);
    const env = { ...process.env };
    delete env.NODE_TEST_CONTEXT;
    return spawnSync(process.execPath, ['--test', '--test-reporter=tap', path.join(dir, 'test', 'task-profiles.test.js')], { encoding: 'utf8', timeout: 120_000, env });
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

test('the unbroken copy passes, so a failing mutant run means the mutant', () => {
  const r = runCopy(null);
  assert.equal(r.status, 0, r.stdout.slice(-2000));
  assert.match(r.stdout, /# pass [1-9]\d*\n# fail 0/);
});

for (const [guard, file, from, to] of MUTANTS) {
  test(`mutant: ${guard}`, () => {
    const r = runCopy((dir) => {
      const f = path.join(dir, file);
      const text = fs.readFileSync(f, 'utf8');
      assert.equal(text.split(from).length, 2, `the mutant's text is in ${file} once: ${from}`);
      fs.writeFileSync(f, text.replace(from, to));
    });
    assert.notEqual(r.status, 0, `no test caught the mutant: ${guard}`);
    assert.match(r.stdout, /# fail [1-9]/, `the copy did not run its tests: ${r.stdout.slice(-1000)}`);
  });
}
