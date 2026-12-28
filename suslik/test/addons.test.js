// SPDX-License-Identifier: AGPL-3.0-only

// The owner's add-ons in the gateway (docs/modules/connectors.md "Add-ons"): a proposal carries the add-on's files (names
// and sizes checked here, the rest by the connector service), the assistant learns how the add-on's own tests went, the
// approval sheet and the row keep only the fields they have, rollback is a signed change whose instruction names the
// earlier version's digest, and an add-on's messages become Inbox items of their own. Against a fake connector client.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { Connectors, checkProposal } from '../src/connectors.js';
import { ConnectError, connectorInstruction, connectorOp, shapeAddon, shapeAddonSheet, shapeConnector } from '../src/connect.js';
import { loadDefinition, InvalidDefinition } from '../src/connector-def.js';

const EX = new URL('../../connectors/examples/addons/', import.meta.url);
const read = (p) => fs.readFileSync(new URL(p, EX), 'utf8');
const SLACK = read('slack-backup/definition.json');
const FILES = { 'addon.py': read('slack-backup/addon.py'), 'addon_test.py': read('slack-backup/addon_test.py'), 'samples/slack.json': read('slack-backup/samples/slack.json') };
const DIGEST = 'a'.repeat(64);

function client (answers = {}) {
  const calls = [];
  return {
    calls,
    enabled: true,
    async call (method, path, body) {
      calls.push({ method, path, body });
      const f = answers[`${method} ${path}`];
      if (f) return typeof f === 'function' ? f(body) : f;
      return {};
    },
  };
}

test('both example add-ons are definitions the gateway accepts, as the engine does', () => {
  for (const name of ['slack-backup', 'bank-mail']) {
    const d = loadDefinition(read(`${name}/definition.json`), { custom: true });
    assert.ok(d.addon);
  }
  const d = JSON.parse(SLACK);
  d.domains = ['slack.com'];
  assert.throws(() => loadDefinition(JSON.stringify(d), { custom: true }), (e) => e instanceof InvalidDefinition && e.reasons.some((r) => r.includes('domains has no place beside addon.inputs')));
});

test('a proposal carries the add-on\'s files; other names, too much, or files for a connector are refused', () => {
  const ok = checkProposal({ definition: SLACK, files: FILES });
  assert.deepEqual(ok.files, FILES);
  assert.throws(() => checkProposal({ definition: SLACK, files: { ...FILES, 'run.sh': 'x' } }), (e) => e.status === 400);
  assert.throws(() => checkProposal({ definition: SLACK, files: { ...FILES, 'samples/slack.json': 'x'.repeat(400 * 1024) } }), (e) => e.status === 413);
  const weather = fs.readFileSync(new URL('../../tests/fixtures/connectors/valid/my-weather.json', import.meta.url), 'utf8');
  assert.throws(() => checkProposal({ definition: weather, files: FILES }), (e) => e.status === 422);
});

test('the assistant\'s proposal sends the files, and its state says how the add-on\'s own tests went', async () => {
  const proof = { state: 'failed', tests: { passed: 4, failed: 1, failure: 'test_x failed: AssertionError: no' }, dryRun: {} };
  const sheet = { proof };
  const c = client({
    'POST /v1/connectors/proposals': { id: 'p0123456789abcdef', digest: DIGEST, proof: 'checking' },
    'GET /v1/connectors/proposals/p0123456789abcdef': { id: 'p0123456789abcdef', digest: DIGEST, title: 'Slack text backup', addon: sheet },
  });
  const cx = new Connectors({ client: c });
  const got = await cx.propose({ definition: SLACK, files: FILES }, 'assistant');
  assert.equal(got.addon, true);
  assert.deepEqual(c.calls[0].body.files, FILES);
  assert.deepEqual(await cx.proposalState('p0123456789abcdef'), { id: 'p0123456789abcdef', state: 'failed', why: 'test_x failed: AssertionError: no', tests: { passed: 4, failed: 1 } });
  proof.state = 'passed';
  proof.tests.failed = 0;
  assert.equal((await cx.proposalState('p0123456789abcdef')).state, 'waiting');
  sheet.warning = 'It cannot look at any photo or video for now: no subscription.';
  assert.equal((await cx.proposalState('p0123456789abcdef')).warning, sheet.warning);
  proof.state = 'checking';
  assert.equal((await cx.proposalState('p0123456789abcdef')).state, 'checking');
});

test('the assistant sees an add-on\'s folder, last run and the real error, and only the run of the version it asks about', async () => {
  const lastRun = { at: 5, ok: false, did: '', why: 'The run could not be started.', error: 'RuntimeError: no space', digest: DIGEST };
  const row = { id: 'my-slack-backup', kind: 'form', title: 'Slack text backup', state: 'failed', source: 'custom', on: true, digest: DIGEST,
    addon: { schedule: 'Every day at 03:00', folder: 'Add-ons/Slack', lastRun } };
  const c = client({
    'POST /v1/connectors/proposals': { id: 'p0123456789abcdef', digest: DIGEST },
    'GET /v1/connectors/proposals/p0123456789abcdef': () => { throw new ConnectError(404, 'unknown', 'gone'); },
    'GET /v1/state': { more: { connectors: [row] } },
  });
  const cx = new Connectors({ client: c });
  await cx.propose({ definition: SLACK, files: FILES }, 'assistant');
  assert.deepEqual((await cx.brief())[0].addon, { folder: 'Add-ons/Slack', lastRun });
  assert.deepEqual(await cx.proposalState('p0123456789abcdef'), { id: 'p0123456789abcdef', state: 'approved', lastRun });
  row.addon.lastRun = { ...lastRun, digest: 'b'.repeat(64) };
  assert.deepEqual(await cx.proposalState('p0123456789abcdef'), { id: 'p0123456789abcdef', state: 'approved' });
});

test('the approval sheet keeps its fields and cuts what is too long', () => {
  const s = shapeAddonSheet({
    when: 'Every day at 03:00', reads: ['Your Slack messages in demo'], writes: ['Notes in Add-ons/Slack/'], reach: ['Nothing on the internet.'],
    gets: ['No keys or passwords.'], cant: 'It runs sealed off.', params: [], changes: ['Now runs: Every day at 04:30'],
    proof: { state: 'passed', tests: { passed: 5, failed: 0 }, dryRun: { ok: true, did: 'Saved 5', files: ['Add-ons/Slack/a.md'], count: 3 } },
    code: 'x'.repeat(40 * 1024), samples: { 'slack.json': '[]', '../../etc.json': 'no' }, extra: 'dropped',
  });
  assert.equal(s.proof.state, 'passed');
  assert.equal(s.proof.dryRun.count, 3);
  assert.equal(s.code.length, 32 * 1024);
  assert.deepEqual(Object.keys(s.samples), ['slack.json']);
  assert.equal(s.extra, undefined);
});

test('a mail add-on goes through the assistant\'s own path with its samples/gmail.json, and the sheet shows it', async () => {
  // The assistant's skill bundles the folder (openclaw/skills/addons/addons.py propose --dir) and the gateway's
  // proposal route passes it on: a mail add-on must carry samples/gmail.json, so neither may drop or refuse it.
  // The connector service's part, proof and approval of the same bundle: tests/test_addon_mail.py.
  const mail = (p) => read(`mail-forward/${p}`);
  const files = { 'addon.py': mail('addon.py'), 'addon_test.py': mail('addon_test.py'), 'samples/gmail.json': mail('samples/gmail.json') };
  const skill = fileURLToPath(new URL('../../openclaw/skills/addons/', import.meta.url));
  const r = spawnSync('python3', ['-I', '-c', 'import json, sys; sys.path.insert(0, sys.argv[1]); import addons; print(json.dumps(addons.bundle(sys.argv[2])))',
    skill, fileURLToPath(new URL('mail-forward/', EX))], { encoding: 'utf8' });
  assert.equal(r.status, 0, r.stderr);
  const body = JSON.parse(r.stdout);
  assert.deepEqual(body.files, files);
  const c = client({ 'POST /v1/connectors/proposals': { id: 'p0123456789abcdef', digest: DIGEST, proof: 'checking' } });
  const got = await new Connectors({ client: c }).propose(body, 'assistant');
  assert.equal(got.addon, true);
  assert.deepEqual(c.calls[0].body.files, files);
  assert.deepEqual(Object.keys(shapeAddonSheet({ samples: { 'gmail.json': '[]', 'vault.json': '[]', 'other.json': '[]' } }).samples), ['gmail.json', 'vault.json']);
});

test('an add-on\'s row carries its last and next run, and its earlier version only by digest', () => {
  const row = shapeConnector({
    id: 'my-slack-backup', title: 'Slack text backup', kind: 'form', state: 'connected', detail: 'Saved 5', source: 'custom', on: true,
    addon: { schedule: 'Every day at 03:00', reads: ['r'], writes: ['w'], reach: ['n'], gets: ['g'], lastRun: { at: 1, ok: true, did: 'Saved 5 Slack messages from 3 channels.' },
      nextRun: 2, previous: { digest: DIGEST }, folder: 'Add-ons/Slack', tests: 5, secret: 'never' },
  });
  assert.equal(row.addon.lastRun.did, 'Saved 5 Slack messages from 3 channels.');
  assert.equal(row.addon.nextRun, 2);
  assert.deepEqual(row.addon.previous, { digest: DIGEST });
  assert.equal(row.addon.secret, undefined);
  assert.equal(shapeAddon({ previous: { digest: 'nothex' } }).previous, null);
});

test('rollback is a signed change: its instruction names the earlier version, and it goes to the rollback route', async () => {
  assert.deepEqual(connectorInstruction('addon.rollback', { id: 'my-slack-backup', digest: DIGEST }), { op: 'addon.rollback', id: 'my-slack-backup', digestHead: DIGEST.slice(0, 12) });
  assert.throws(() => connectorInstruction('addon.rollback', { id: 'my-slack-backup', digest: 'x' }));
  const c = client();
  const said = await connectorOp(c, 'addon.rollback', { id: 'my-slack-backup', digest: DIGEST });
  assert.deepEqual(c.calls[0], { method: 'POST', path: '/v1/connectors/my-slack-backup/rollback', body: { digest: DIGEST } });
  assert.match(said, /earlier version/);
});

test('an add-on\'s messages become Inbox items "From your add-on …", once each', async () => {
  const c = client({ 'POST /v1/connectors/addon-messages': { messages: [{ id: 'my-week', title: 'Garmin week', body: 'You ran 21 km.', at: 5 }, { id: 'BAD ID', body: 'x' }] } });
  const told = [];
  const cx = new Connectors({ client: c, notify: async (user, item) => told.push([user, item]) });
  assert.equal(await cx.deliverAddonMessages(), 1);
  assert.equal(told.length, 1);
  assert.equal(told[0][0], 1);
  assert.equal(told[0][1].title, 'From your add-on Garmin week');
  assert.equal(told[0][1].kind, 'addon');
  assert.equal(told[0][1].body, 'You ran 21 km.');
});

test('the schedule reaches the apps as parts they say in their own time format', async () => {
  const { shapeScheduleParts } = await import('../src/connect.js');
  assert.deepEqual(shapeScheduleParts({ kind: 'weekly', at: 5, days: ['mon', 'x1'], extra: 1 }), { kind: 'weekly', at: 5, days: ['mon'] });
  assert.deepEqual(shapeScheduleParts({ kind: 'every', minutes: 360 }), { kind: 'every', minutes: 360 });
  assert.equal(shapeScheduleParts({ kind: 'Bad kind' }), null);
  assert.deepEqual(shapeAddon({ schedule: 'Every day at 03:00', scheduleParts: { kind: 'daily', at: 9 } }).scheduleParts, { kind: 'daily', at: 9 });
});
