// SPDX-License-Identifier: AGPL-3.0-only

// Guard (ui-truth class 2): every action the apps start answers what it is doing in one shape (src/action-outcome.js,
// docs/API.md "Action outcomes"), and "done" never reaches an app without a result, "failed" never without a reason.
// Each action endpoint below is fed every answer the connector service could give, good and broken, and every
// outcome found anywhere in what the gateway answers is checked. A new action route must be added to ACTIONS: the
// list of the extension routes that act is compared with extensions.js's own.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { outcomeProblem, runEndFields, shapeOutcome } from '../src/action-outcome.js';
import { Connect, connections, shapeMore } from '../src/connect.js';
import { Extensions, EXTENSION_ROUTES, shapeExtension } from '../src/extensions.js';

const T = 1_800_000_000;
// what the connector service might answer: well-formed outcomes, and the broken ones this guard exists for
const ANSWERS = [
  { state: 'queued', since: T, at: null, result: null, reason: null },
  { state: 'running', since: T, at: null, result: null, reason: null },
  { state: 'done', since: T, at: T + 9, result: { count: 3, unit: 'messages' }, reason: null },
  { state: 'done', since: T, at: T + 9, result: { count: 0, unit: 'item' }, reason: null },
  { state: 'failed', since: T, at: T + 9, result: null, reason: 'It took too long and was stopped.' },
  { state: 'done', since: T, at: T + 9, result: { count: null, unit: 'item' }, reason: null },  // count unknown
  { state: 'done', since: T, at: T + 9, result: null, reason: null },                 // done without a result
  { state: 'done', since: T, at: T + 9, result: { unit: 'item' }, reason: null },   // no count at all
  { state: 'done', since: T, at: T + 9, result: { count: -1, unit: 'x' }, reason: null },
  { state: 'done', since: T, at: T + 9, result: { count: 2 }, reason: null },
  { state: 'done', since: T, at: T + 9 },
  { state: 'failed', since: T, at: T + 9, result: null, reason: '' },                // failed without a reason
  { state: 'failed', since: T, at: T + 9, result: null, reason: '   ' },
  { state: 'failed', since: T },
  { state: 'running', since: null },
  { state: 'started' },
  {},
  null,
];

/** Every outcome inside `v` (an object with a state of the shape and a `since` key), with where it is. */
function outcomes (v, where = '$', out = []) {
  if (Array.isArray(v)) v.forEach((x, i) => outcomes(x, `${where}[${i}]`, out));
  else if (v && typeof v === 'object') {
    if (['queued', 'running', 'done', 'failed'].includes(v.state) && 'since' in v) out.push([where, v]);
    for (const [k, x] of Object.entries(v)) outcomes(x, `${where}.${k}`, out);
  }
  return out;
}

const client = (answer) => ({ enabled: true, call: async () => (answer && typeof answer === 'object' ? { ok: true, restarted: ['demo-mcp'], ...answer } : answer) });

// [name, how the gateway answers it given what the connector answered]
const ACTIONS = [
  ['POST /api/v1/connect/ext/:id/run/:run', (a) => new Extensions({ connect: { client: client(a) } }).run('chatapp', 'backup')],
  ['POST /api/v1/connect/ext/:id/signin/setup/:check', (a) => new Extensions({ connect: { client: client(a) } }).setup('mailco', 'redirects')],
  ['POST /api/v1/connect/:id/restart', (a) => new Connect({ client: client(a) }).restart('demo')],
  // where the apps read an action's outcome afterwards
  ['GET /api/v1/connect/ext/:id runs[].now', async (a) => shapeExtension({ id: 'chatapp', runs: [{ id: 'backup', role: 'copy', lastRun: null, now: a, next: null }] })],
  ['GET /api/v1/connect connections[].history.outcome', async (a) => connections({ keys: {}, modules: [], imports: { telegram: { state: 'done', at: T, message: 'x', outcome: a } } })],
  ['GET /api/v1/connect more.connectors[].started', async (a) => shapeMore({ connectors: [{ id: 'my-scale', title: 'Scale', state: 'connected', fields: [], accounts: [], started: a }] })],
];

test('every extension route that acts is in this guard', () => {
  const acting = EXTENSION_ROUTES.filter(([m, p]) => m === 'post' && /\/(run|setup)\//.test(p)).map(([m, p]) => `${m.toUpperCase()} ${p}`);
  for (const r of acting) assert.ok(ACTIONS.some(([name]) => name === r), `${r} is not checked here`);
});

test('no action answers done without a result or failed without a reason', async () => {
  for (const [name, act] of ACTIONS) {
    for (const a of ANSWERS) {
      let got;
      try {
        got = await act(a);
      } catch (e) {
        assert.ok(e.status >= 400 && e.message && !/HTTP|Error:/.test(e.message), `${name}: a refusal says why in plain words`);
        continue;
      }
      for (const [where, o] of outcomes(got)) {
        assert.equal(outcomeProblem(o), '', `${name} with ${JSON.stringify(a)}: ${where} = ${JSON.stringify(o)}`);
      }
    }
  }
});

test('a well-formed outcome is passed on as it is, and nothing beside it', () => {
  for (const a of ANSWERS.slice(0, 6)) assert.deepEqual(shapeOutcome({ ...a, path: '/home/example', job: 'x' }), a);
  for (const a of ANSWERS.slice(6)) assert.equal(shapeOutcome(a), null, JSON.stringify(a));
});

test('a setup check answers its own outcome, never a bare ok', async () => {
  const ext = (a) => new Extensions({ connect: { client: client(a) } });
  const done = await ext(ANSWERS[2]).setup('mailco', 'redirects');
  assert.equal(done.ok, true);
  assert.deepEqual(done.result, { count: 3, unit: 'messages' });
  const failed = await ext(ANSWERS[4]).setup('mailco', 'redirects');
  assert.equal(failed.ok, false);
  assert.equal(failed.reason, 'It took too long and was stopped.');
  await assert.rejects(ext({}).setup('mailco', 'redirects'), (e) => e.status === 502);
});

test('an unknown count stays unknown: never turned into 0 ("nothing new") on the way to the apps', async () => {
  const unknown = { state: 'done', since: T, at: T + 9, result: { count: null, unit: 'item' }, reason: null };
  assert.deepEqual(shapeOutcome(unknown).result, { count: null, unit: 'item' });
  for (const [name, act] of ACTIONS) {
    let got;
    try {
      got = await act(unknown);
    } catch {
      continue;
    }
    for (const [where, o] of outcomes(got)) {
      if (o.state === 'done') assert.equal(o.result.count, null, `${name}: ${where} = ${JSON.stringify(o)}`);
    }
  }
  const ext = shapeExtension({ id: 'chatapp', runs: [{ id: 'backup', role: 'copy', lastRun: { at: T, ok: true, reason: null, result: { count: null, unit: 'item' } }, now: null, next: null }] });
  assert.deepEqual(ext.runs[0].lastRun.result, { count: null, unit: 'item' });
});

test('a run\'s end reaches the apps as done, partial, skipped or failed with why and how much, in the module and connector rows', () => {
  const T = 1796000000;
  const ends = [
    [{ at: T, ok: true, state: 'done', reason: null, result: { count: 7, unit: 'chat' } }, { state: 'done', reason: null, result: { count: 7, unit: 'chat' } }],
    [{ at: T, ok: true, state: 'done', reason: null, result: null }, { state: 'done', reason: null, result: null }],
    [{ at: T, ok: true, state: 'partial', reason: 'One feed did not answer.', result: { count: 3, unit: 'post' } },
      { state: 'partial', reason: 'One feed did not answer.', result: { count: 3, unit: 'post' } }],
    [{ at: T, ok: true, state: 'skipped', reason: 'The backup is paused: resume it first.', result: { count: 3, unit: 'chat' } },
      { state: 'skipped', reason: 'The backup is paused: resume it first.', result: null }],
    [{ at: T, ok: false, state: 'failed', reason: 'It took too long and was stopped.', result: null },
      { state: 'failed', reason: 'It took too long and was stopped.', result: null }],
  ];
  for (const [given, want] of ends) {
    assert.deepEqual(runEndFields(given), want);
    const ext = shapeExtension({ id: 'chatapp', runs: [{ id: 'backup', role: 'copy', lastRun: given, now: null, next: null }] });
    assert.deepEqual(ext.runs[0].lastRun, { at: T, ok: given.ok, ...want }, `module run: ${given.state}`);
    const [row] = shapeMore({ connectors: [{ id: 'linkedin', title: 'LinkedIn', blurb: 'b', kind: 'form', state: 'connected', detail: 'd',
      accounts: [], multiple: false, fields: [], steps: [], link: null, needsKeys: [], source: 'owner', auth: [], on: true,
      memory: null, needsSignin: false, lastRun: { ...given, message: 'm', job: 'check' } }] }).connectors;
    assert.deepEqual(row.lastRun, { at: T, ok: given.ok, message: 'm', job: 'check', ...want }, `connector: ${given.state}`);
  }
  // partial, skipped and failed never come without a why; an unknown state is not passed on (the old fields stay)
  for (const bad of [{ state: 'partial', reason: ' ' }, { state: 'skipped' }, { state: 'failed', reason: null }, { state: 'ok' }]) {
    assert.deepEqual(runEndFields(bad), {});
    const ext = shapeExtension({ id: 'chatapp', runs: [{ id: 'backup', role: 'copy', lastRun: { at: T, ok: true, ...bad }, now: null, next: null }] });
    assert.equal('state' in ext.runs[0].lastRun, false);
  }
});
