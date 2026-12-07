// SPDX-License-Identifier: AGPL-3.0-only
// bin/run.mjs end to end in --dry mode: the real page driver, scenarios and checks against the fakes.
// Skipped when Chromium is not installed (the lint job), unless E2E_REQUIRE_BROWSER=1.
import test from 'node:test';
import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {EventEmitter} from 'node:events';
import {fileURLToPath} from 'node:url';
import {existsSync} from 'node:fs';
import {mkdir, mkdtemp, readFile, rm, writeFile} from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import {main, summaryTable, aiProviderName, addressFrom, allChecks, AI_PROVIDERS, DEFAULT_AI_PROVIDER} from '../bin/run.mjs';
import {startFakeHetzner} from '../fixtures/fakes.mjs';
import {cleanup} from '../lib/cleanup.mjs';
import {Secrets} from '../lib/redact.mjs';
import {mkdtempSync as mkdtempSyncWs, writeFileSync as writeFileSyncWs} from 'node:fs';

// the secret path file of the container's server (lib/browser.mjs)
const WS_FILE = path.join(mkdtempSyncWs(path.join(os.tmpdir(), 'run-wspath-')), 'ws-path');
writeFileSyncWs(WS_FILE, `${'wspath-test-'.padEnd(48, 'x')}\n`, {mode: 0o600});

const required = process.env.E2E_REQUIRE_BROWSER === '1';
const pw = await import('@playwright/test').catch(() => null);
let exe = null;
try {
  exe = pw?.chromium.executablePath();
} catch { /* not installed */ }
const haveBrowser = !!exe && existsSync(exe);
const skip = haveBrowser ? false : 'Chromium is not installed (npm ci and npx playwright install chromium in tests/setup-e2e); set E2E_REQUIRE_BROWSER=1 to fail instead';
if (!haveBrowser && required) test('Chromium is installed (E2E_REQUIRE_BROWSER=1)', () => assert.fail('Chromium is not installed'));

async function dry(extraArgs, {env = {}, onDry, onLine, ...deps} = {}) {
  const dir = await mkdtemp(path.join(os.tmpdir(), 'run-test-'));
  const lines = [];
  const fakes = {};
  const stepSummary = path.join(dir, 'step-summary.md');
  const started = Date.now();
  const code = await main(['--scenarios', 'cloud,linux,cloud-failure', '--source', 'ref', '--dry', '--summary', path.join(dir, 'summary.json'), ...extraArgs], {
    env: {E2E_RUN_ID: 'test-1', E2E_TIMEOUT_MIN: '1', GITHUB_STEP_SUMMARY: stepSummary, ...env},
    stdout: (l) => { lines.push(l); onLine?.(l); },
    stderr: (l) => { lines.push(l); onLine?.(l); },
    onDry: (f) => { Object.assign(fakes, f); onDry?.(f); },
    ...deps,
  });
  const wallMs = Date.now() - started;
  const summary = JSON.parse(await readFile(path.join(dir, 'summary.json'), 'utf8').catch(() => 'null'));
  const table = await readFile(stepSummary, 'utf8').catch(() => null);
  await rm(dir, {recursive: true, force: true});
  return {code, log: lines.join('\n'), summary, table, fakes, wallMs};
}

test('dry run of all three scenarios passes against the fakes', {skip, timeout: 120_000}, async () => {
  const {code, log, summary, fakes} = await dry([]);
  assert.equal(code, 0, log);
  assert.deepEqual(Object.keys(summary.scenarios).sort(), ['cloud', 'cloud-failure', 'linux']);
  for (const s of Object.values(summary.scenarios)) assert.equal(s.status, 'pass');
  // the cloud server's Settings ▸ Connections checks (lib/connect.mjs) ran, as the paired owner device
  for (const n of ['imports-off', 'connect-secret', 'connect-module', 'connect-telegram', 'imports-still-off']) {
    assert.ok(n in summary.scenarios.cloud.steps, `the cloud scenario ran no ${n} step`);
  }
  const cloudFake = fakes.servers.find((f) => f.state.connect.devices.length);
  assert.ok(cloudFake, 'a device key was set up on the cloud server');
  assert.equal(cloudFake.state.connect.login?.state, 'cancelled');
  // every server made is labelled and gone again
  assert.ok(fakes.hetzner.state.created.length >= 3);
  const calls = fakes.hetzner.state.calls;
  for (const s of fakes.hetzner.state.created) {
    const labelled = s.labels['suslik-e2e-run'] === 'test-1'
      || calls.some((c) => c.method === 'PUT' && c.path === `/servers/${s.id}` && c.body?.labels?.['suslik-e2e-run'] === 'test-1');
    assert.ok(labelled, `server ${s.id} was never labelled`);
  }
  assert.equal(fakes.hetzner.state.servers.size, 0);
});

// Run 45757511009 stopped at connect-module and so never tried the Telegram sign-in: every connect check runs, each
// whatever the ones before it did, and the scenario names each that failed. Two knobs that each break one check.
test('a failed connect check does not stop the ones after it', {skip, timeout: 120_000}, async () => {
  const {code, log, summary} = await dry(['--scenarios', 'cloud'], {dryKnobs: {cloudMisbehave: {secretShowsValue: true, telegramNoLink: true}}});
  assert.equal(code, 1, log);
  const cloud = summary.scenarios.cloud;
  assert.equal(cloud.status, 'fail');
  assert.equal(cloud.failedCheck, 'connect-secret,connect-telegram');
  for (const n of ['imports-off', 'connect-secret', 'connect-module', 'connect-telegram', 'connector-custom', 'imports-still-off']) assert.ok(n in cloud.steps, n);
  for (const n of ['imports-off', 'connect-module', 'connector-custom', 'imports-still-off']) assert.match(log, new RegExp(`\\[cloud\\] check ${n}: pass`));
  assert.match(log, /\[cloud\] check connect-secret: FAIL secretRoundTrip: GET \/api\/v1\/secrets answers the value/);
  assert.match(log, /\[cloud\] check connect-telegram: FAIL telegramLogin: /);
  assert.match(log, /2 of 6 checks failed: connect-secret, connect-telegram/);
});

test('allChecks runs every check and names each failure', async () => {
  const ran = [];
  const lines = [];
  const step = async (n, fn) => { ran.push(n); try { return await fn(); } catch (e) { e.check ??= n; throw e; } };
  await assert.rejects(allChecks(step, (l) => lines.push(l), [
    ['a', async () => {}], ['b', async () => { throw new Error('b broke'); }], ['c', async () => {}], ['d', async () => { throw new Error('d broke\nstack'); }],
  ]), (e) => e.name === 'ScenarioFailed' && e.check === 'b,d' && /2 of 4 checks failed: b, d/.test(e.message));
  assert.deepEqual(ran, ['a', 'b', 'c', 'd']);
  assert.deepEqual(lines, ['check a: pass', 'check b: FAIL b broke', 'check c: pass', 'check d: FAIL d broke']);
  await allChecks(step, () => {}, [['e', async () => {}]]);       // all passing: no throw
});

// E2E_AI_PROVIDER (the workflow's input of that name): what the page is told to choose and the one key
// it is given reach the answers of every server the run sets up, the cloud's cloud-init and the
// Linux server's posted answers alike. The failure scenario always gets the invalid Anthropic key.
const answersOf = (fakes) => {
  // the servers the page made (the Linux VM is the harness's own)
  const cloud = fakes.hetzner.state.created.filter((s) => s.labels?.suslik === 'setup').map((s) => s.user_data ?? '');
  // the failure scenario's cloud server gets its answers from the page too, once refused: the invalid key again
  const posted = fakes.servers.map((s) => s.state.answers).filter((a) => a !== null);
  const linux = posted.filter((a) => !a.includes('ANTHROPIC_API_KEY=sk-ant-e2e-invalid-key-'));
  const resent = posted.filter((a) => a.includes('ANTHROPIC_API_KEY=sk-ant-e2e-invalid-key-'));
  return {cloud, linux, resent};
};
for (const [name, want, other] of [['openai', 'OPENAI_API_KEY=sk-e2e-dry-openai-', 'ANTHROPIC_API_KEY='], ['anthropic', 'ANTHROPIC_API_KEY=sk-ant-e2e-dry-key-', 'OPENAI_API_KEY=']]) {
  test(`E2E_AI_PROVIDER=${name}: every server is set up with ${AI_PROVIDERS[name].choice} and only its key`, {skip, timeout: 120_000}, async () => {
    const {code, log, fakes} = await dry([], {env: {E2E_AI_PROVIDER: name}});
    assert.equal(code, 0, log);
    assert.match(log, new RegExp(`AI ${AI_PROVIDERS[name].choice}`));
    const {cloud, linux, resent} = answersOf(fakes);
    assert.equal(cloud.length, 2, 'the cloud and the failure scenario each made one server');
    assert.equal(linux.length, 1, 'the Linux server got its answers from the page');
    assert.equal(resent.length, 1, 'the refused cloud server got the key sent again, on the same server');
    const failure = cloud.filter((u) => u.includes('ANTHROPIC_API_KEY=sk-ant-e2e-invalid-key-'));
    assert.equal(failure.length, 1, 'the failure scenario sets up with the invalid Anthropic key');
    for (const text of [...cloud.filter((u) => !failure.includes(u)), ...linux]) {
      assert.ok(text.includes(`AI_PROVIDER=${AI_PROVIDERS[name].choice}\n`), text);
      assert.ok(text.includes(want), text);
      assert.ok(!text.includes(other), text);
    }
  });
}

test('E2E_AI_PROVIDER: unset or blank means openai, case and spaces aside; anything else is refused', () => {
  assert.equal(DEFAULT_AI_PROVIDER, 'openai');
  for (const v of [undefined, '', '  ', 'openai', ' OpenAI ']) assert.equal(aiProviderName(v), 'openai', String(v));
  assert.equal(aiProviderName('anthropic'), 'anthropic');
  for (const v of ['claude', 'openai-key', 'gpt']) assert.equal(aiProviderName(v), null, v);
  assert.deepEqual(Object.fromEntries(Object.entries(AI_PROVIDERS).map(([k, p]) => [k, p.variable])),
    {openai: 'E2E_OPENAI_API_KEY', anthropic: 'E2E_ANTHROPIC_API_KEY'});
});

// Only the chosen provider's key is required, and a missing one is named before anything is created.
async function realRunEnv(env) {
  const dir = await mkdtemp(path.join(os.tmpdir(), 'run-provider-'));
  for (const f of ['setup/build.mjs', 'scripts/release-assets.sh']) {
    await mkdir(path.dirname(path.join(dir, f)), {recursive: true});
    await writeFile(path.join(dir, f), '');
  }
  const lines = [];
  let fetched = 0;
  const summaryFile = path.join(dir, 'summary.json');
  const code = await main(['--scenarios', 'linux', '--source', 'ref', '--summary', summaryFile], {
    env, repoRoot: dir, stdout: (l) => lines.push(l), stderr: (l) => lines.push(l),
    fetch: async () => { fetched++; throw new Error('network'); },
  });
  const summary = JSON.parse(await readFile(summaryFile, 'utf8'));
  await rm(dir, {recursive: true, force: true});
  return {code, log: lines.join('\n'), summary, fetched};
}

// A real run drives Chromium in the Playwright container (lib/browser.mjs): without the server's
// endpoint, or with one that is not on the host's loopback, it stops before any request.
test('a real run needs the Playwright server of the container, on the loopback', async () => {
  const keys = {E2E_HCLOUD_TOKEN: 'fake-hcloud-token', E2E_RUN_ID: 'r-4', E2E_OPENAI_API_KEY: 'fake-openai-key'};
  const none = await realRunEnv(keys);
  assert.equal(none.code, 2, none.log);
  assert.equal(none.summary.aborted, 'environment');
  assert.match(none.log, /missing environment: E2E_BROWSER_WS/);
  assert.equal(none.fetched, 0);
  for (const ws of ['ws://10.0.0.5:3000/', 'http://127.0.0.1:3000/', 'ws://127.0.0.1/', 'not a url']) {
    const r = await realRunEnv({...keys, E2E_BROWSER_WS: ws, E2E_BROWSER_WS_FILE: WS_FILE});
    assert.equal(r.code, 2, ws);
    assert.equal(r.summary.aborted, 'environment', ws);
    assert.match(r.log, /E2E_BROWSER_WS/, ws);
    assert.equal(r.fetched, 0, ws);
  }
});

test('E2E_AI_PROVIDER requires only its own key and names it when missing', async () => {
  const common = {E2E_HCLOUD_TOKEN: 'fake-hcloud-token', E2E_RUN_ID: 'r-3', E2E_BROWSER_WS: 'ws://127.0.0.1:9/', E2E_BROWSER_WS_FILE: WS_FILE};
  for (const [provider, given, missing] of [
    [undefined, {E2E_ANTHROPIC_API_KEY: 'fake-anthropic-key'}, 'E2E_OPENAI_API_KEY'],
    ['openai', {E2E_ANTHROPIC_API_KEY: 'fake-anthropic-key'}, 'E2E_OPENAI_API_KEY'],
    ['anthropic', {E2E_OPENAI_API_KEY: 'fake-openai-key'}, 'E2E_ANTHROPIC_API_KEY'],
  ]) {
    const r = await realRunEnv({...common, ...given, ...(provider ? {E2E_AI_PROVIDER: provider} : {})});
    assert.equal(r.code, 2, r.log);
    assert.equal(r.summary.aborted, 'environment');
    assert.match(r.log, new RegExp(`missing environment: ${missing} \\(E2E_AI_PROVIDER is ${provider ?? 'openai'}\\)`));
    assert.ok(!r.log.includes('fake-'), 'no key value is printed');
    assert.equal(r.fetched, 0);
  }
  // the other provider's key is not needed: with only the chosen one the run gets past the check
  for (const [provider, given] of [['openai', {E2E_OPENAI_API_KEY: 'fake-openai-key'}], ['anthropic', {E2E_ANTHROPIC_API_KEY: 'fake-anthropic-key'}]]) {
    const r = await realRunEnv({...common, ...given, E2E_AI_PROVIDER: provider});
    assert.doesNotMatch(r.log, /missing environment/, r.log);
    assert.notEqual(r.summary.aborted, 'environment');
  }
  const bad = await realRunEnv({...common, E2E_OPENAI_API_KEY: 'fake-openai-key', E2E_AI_PROVIDER: 'claude'});
  assert.equal(bad.code, 2);
  assert.equal(bad.summary.aborted, 'usage');
  assert.match(bad.log, /E2E_AI_PROVIDER must be one of openai, anthropic/);
  assert.equal(bad.fetched, 0);
});

test('preflight aborts before any POST when the cap is exceeded, and says so in the summary', {skip}, async () => {
  const {code, fakes, log, summary, table} = await dry([], {env: {E2E_COST_CAP_EUR: '0.001'}});
  assert.notEqual(code, 0);
  assert.match(log, /cap/i);
  assert.equal(fakes.hetzner.state.calls.filter((c) => c.method === 'POST').length, 0);
  assert.equal(summary.aborted, 'preflight');
  for (const n of ['cloud', 'linux', 'cloud-failure']) assert.deepEqual(summary.scenarios[n], {status: 'not-run', failedCheck: null, steps: {}, ms: 0});
  assert.match(table, /Stopped early: preflight\./);
  assert.match(table, /\| cloud \| not-run \| {2}\| 0 s \|/);
});

test('empty environment variables mean the defaults', {skip}, async () => {
  const {code, log} = await dry(['--scenarios', 'cloud-failure'], {env: {E2E_COST_CAP_EUR: '', E2E_HCLOUD_LOCATION: '', E2E_TIMEOUT_MIN: ''}});
  assert.equal(code, 0, log);
});

test('a scenario that reaches done with an invalid key fails', {skip, timeout: 120_000}, async () => {
  const {code, summary, fakes} = await dry(['--scenarios', 'cloud-failure'], {dryKnobs: {failureReachesDone: true}});
  assert.notEqual(code, 0);
  assert.equal(summary.scenarios['cloud-failure'].status, 'fail');
  assert.equal(summary.scenarios['cloud-failure'].failedCheck, 'reached-done-with-invalid-key');
  assert.equal(fakes.hetzner.state.servers.size, 0, 'the server is cleaned up even though the scenario failed');
});

// The real page's panel for a server that stopped answering: the step it stalled in and the page's
// own log. The cloud-failure check takes it as the failure panel it is.
test("a silent server's failure panel, with its stalled step and the page's log, passes cloud-failure", {skip, timeout: 120_000}, async () => {
  const {code, summary, log, fakes} = await dry(['--scenarios', 'cloud-failure'], {dryKnobs: {pageInit: {silentPanel: true}}});
  assert.equal(code, 0, log);
  assert.equal(summary.scenarios['cloud-failure'].status, 'pass');
  assert.match(log, /failure panel: unanswered at Waiting for an answer: The server has not answered for 20 minutes\./);
  assert.equal(fakes.hetzner.state.servers.size, 0);
});

test('cloud destinations outside the allowed set fail the scenario', {skip, timeout: 120_000}, async () => {
  const {code, summary, log} = await dry(['--scenarios', 'cloud'], {dryKnobs: {pageInit: {extraHost: 'https://tracker.example.test/x.css'}}});
  assert.notEqual(code, 0);
  assert.equal(summary.scenarios.cloud.failedCheck, 'destinations');
  assert.match(log, /tracker\.example\.test/);
  // a failed scenario prints the provider calls its page made: method, path, status
  assert.match(log, /\[cloud\] provider: \d\d:\d\d:\d\d POST \/v1\/servers 201/);
});

test('a setup.sh checksum that differs from the page fails the linux scenario', {skip, timeout: 120_000}, async () => {
  const {code, summary} = await dry(['--scenarios', 'linux'], {dryKnobs: {pageInit: {checksum: 'f'.repeat(64)}}});
  assert.notEqual(code, 0);
  assert.equal(summary.scenarios.linux.failedCheck, 'linux-checksum');
});

// The values checked are the ones the run itself registered (setup code, pair code, owner password,
// TOTP URI and its secret, device tokens, keys), not a fixed list; the done screen's are registered
// from the page's own done:true answer before anything reads that screen.
test('summary.json and the log hold no registered secret or persona value', {skip, timeout: 120_000}, async () => {
  const secrets = new Secrets();
  const events = [];
  const add = secrets.add.bind(secrets);
  secrets.add = (name, value) => {
    if (typeof value === 'string' && value.length >= 6) events.push({name, value});
    return add(name, value);
  };
  const lines = [];
  const {summary, log} = await dry([], {dryKnobs: {failureReachesDone: true}, secrets, stdout: (l) => { lines.push(l); events.push({line: l}); }});
  const text = JSON.stringify(summary) + log + lines.join('\n');
  const registered = events.filter((e) => e.name);
  const names = new Set(registered.map((e) => e.name));
  for (const n of ['setup-code', 'pair-code', 'owner-password', 'owner-totp-uri', 'owner-totp-secret', 'device-token', 'hcloud-token', 'anthropic-key', 'owner-name']) {
    assert.ok(names.has(n), `${n} was never registered`);
  }
  for (const {name, value} of registered) assert.ok(!text.includes(value), `the ${name} value is in the output`);
  const firstRead = events.findIndex((e) => e.line?.includes('step read-done'));
  assert.ok(firstRead > 0);
  for (const n of ['pair-code', 'owner-password', 'owner-totp-uri', 'owner-totp-secret']) {
    const at = events.findIndex((e) => e.name === n);
    assert.ok(at >= 0 && at < firstRead, `${n} registered only after the done screen was read`);
  }
  assert.deepEqual(Object.keys(summary).sort(), ['aborted', 'scenarios']);
  assert.equal(summary.aborted, null);
  for (const s of Object.values(summary.scenarios)) assert.deepEqual(Object.keys(s).sort(), ['failedCheck', 'ms', 'status', 'steps']);
});

// The screenshots (lib/shots.mjs): every state of every scenario, and none shows a registered value
// as text outside a mask, nor any element that holds a secret by its nature unmasked.
test('a dry run screenshots every state, and no screenshot shows a registered secret', {skip, timeout: 120_000}, async () => {
  const secrets = new Secrets();
  const values = [];
  const add = secrets.add.bind(secrets);
  secrets.add = (name, value) => {
    if (typeof value === 'string' && value.length >= 6) values.push({name, value});
    return add(name, value);
  };
  let shots;
  const {code, log} = await dry(['--scenarios', 'cloud,linux,cloud-failure,linux-key-refused'], {secrets, onDry: (f) => { shots = f.shots; }});
  assert.equal(code, 0, log);
  // Progress shots are sampled: awaitOutcome shoots a step state it happens to see on a poll. The
  // fake Linux server's first answer (all steps done, asking for the answers) is on screen for one of
  // the page's polls, so whether it is shot depends on timing (CI run 45691208203 shot it, most runs
  // do not). The fixed states come in this order, and a progress shot only between the server and
  // the outcome.
  const labels = (scenario) => shots.record.filter((r) => r.scenario === scenario).map((r) => r.label);
  const fixed = (scenario, created, outcome) => {
    const all = labels(scenario);
    const progress = all.flatMap((l, i) => (l.startsWith('progress-') ? [i] : []));
    for (const i of progress) assert.ok(i > all.indexOf(created) && i < all.indexOf(outcome), `${scenario}: ${all[i]} outside ${created}..${outcome}: ${all}`);
    return all.filter((l) => !l.startsWith('progress-'));
  };
  assert.deepEqual(fixed('cloud', 'server-created', 'done'), ['start', 'cloud-token', 'cloud-ready', 'server-created', 'done', 'pairing-landing']);
  assert.deepEqual(fixed('linux', 'linux-server', 'done'), ['start', 'ai-and-you', 'linux-command', 'linux-server', 'done', 'pairing-landing']);
  // the refused cloud server takes the key again (answers-again), refuses it again, then is deleted
  assert.deepEqual(fixed('cloud-failure', 'server-created', 'failure-server-deleted'), ['start', 'cloud-token', 'cloud-ready', 'server-created', 'failure', 'answers-again', 'failure-server-deleted', 'start-again']);
  // the recovery: the panel, the AI step again with the new key typed (masked), then done
  const refused = labels('linux-key-refused').filter((l) => !l.startsWith('progress-'));
  assert.deepEqual(refused, ['start', 'ai-and-you', 'linux-command', 'linux-server', 'failure', 'answers-again', 'done', 'pairing-landing']);
  const names = new Set(values.map((v) => v.name));
  for (const n of ['setup-code', 'pair-code', 'owner-password', 'owner-totp-secret', 'hcloud-token', 'anthropic-key', 'openai-key', 'invalid-anthropic-key', 'fetch-token']) assert.ok(names.has(n), n);
  for (const r of shots.record) {
    for (const {name, value} of values) assert.ok(!r.shown.includes(value), `${r.scenario}/${r.label} shows the ${name}`);
    assert.ok(!/203\.0\.113\.|203-0-113-/.test(r.shown), `${r.scenario}/${r.label} shows the server's address`);
  }
  const done = shots.record.find((r) => r.scenario === 'cloud' && r.label === 'done');
  for (const id of ['done-server-url', 'done-qr', 'done-owner-password', 'done-totp-text']) assert.ok(done.known.includes(id), `${id} is not masked on done`);
});

test('a forbidden channel on the page fails the destinations check', {skip, timeout: 120_000}, async () => {
  const {code, summary, log} = await dry(['--scenarios', 'cloud'], {dryKnobs: {pageInit: {rtc: true}}});
  assert.notEqual(code, 0);
  assert.equal(summary.scenarios.cloud.failedCheck, 'destinations');
  assert.match(log, /forbidden:RTCPeerConnection/);
});

test('a server whose labelling fails is deleted at once, not at the end of the run', {skip, timeout: 120_000}, async () => {
  let hetzner;
  const {code, summary} = await dry(['--scenarios', 'cloud'], {onDry: (f) => { hetzner = f.hetzner; f.hetzner.state.misbehave.putFails = true; }});
  assert.notEqual(code, 0);
  assert.equal(summary.scenarios.cloud.failedCheck, 'label-server');
  const {calls, created} = hetzner.state;
  const del = calls.findIndex((c) => c.method === 'DELETE' && c.path === `/servers/${created[0].id}`);
  const lastMarkerCheck = calls.findLastIndex((c) => c.method === 'GET' && c.path === '/ssh_keys' && c.query.includes('name='));
  assert.ok(del >= 0 && del < lastMarkerCheck, 'deleted only by the final cleanup');
  assert.equal(hetzner.state.servers.size, 0);
});

test('the Linux VM is the cheapest current x86 type orderable at the location, never ARM or deprecated', {skip, timeout: 120_000}, async () => {
  // At nbg1, where the cheaper cx-fsn-only is priced but not orderable: the default location rotates
  // by day, and on an fsn1 day cx-fsn-only is the right answer.
  const {code, fakes, log} = await dry(['--scenarios', 'linux'], {env: {E2E_HCLOUD_LOCATION: 'nbg1'}});
  assert.equal(code, 0, log);
  const vm = fakes.hetzner.state.created.find((s) => s.name.startsWith('suslik-e2e-vm-'));
  assert.equal(vm.server_type.name, 'cx22');
});

test('a real run without Plan 1/2 files exits non-zero before any request', async () => {
  const empty = await mkdtemp(path.join(os.tmpdir(), 'run-empty-'));
  const lines = [];
  let fetched = 0;
  const summaryFile = path.join(empty, 'out', 'summary.json');
  const code = await main(['--scenarios', 'cloud', '--source', 'ref', '--page-dir', path.join(empty, 'page'), '--summary', summaryFile], {
    env: {E2E_HCLOUD_TOKEN: 'fake-hcloud-token', E2E_ANTHROPIC_API_KEY: 'fake-anthropic-key', E2E_OPENAI_API_KEY: 'fake-openai-key', E2E_RUN_ID: 'r-1'},
    repoRoot: empty,
    fetch: async () => {
      fetched++;
      throw new Error('network');
    },
    stdout: (l) => lines.push(l),
    stderr: (l) => lines.push(l),
  });
  const summary = JSON.parse(await readFile(summaryFile, 'utf8'));
  await rm(empty, {recursive: true, force: true});
  assert.notEqual(code, 0);
  assert.match(lines.join('\n'), /needs Plan 1\/2/);
  assert.equal(fetched, 0);
  assert.deepEqual(summary, {scenarios: {cloud: {status: 'not-run', failedCheck: null, steps: {}, ms: 0}}, aborted: 'plan-files'});
});

test('a real run with missing environment writes the summary too', async () => {
  const dir = await mkdtemp(path.join(os.tmpdir(), 'run-noenv-'));
  for (const f of ['setup/build.mjs', 'scripts/release-assets.sh']) {
    await mkdir(path.dirname(path.join(dir, f)), {recursive: true});
    await writeFile(path.join(dir, f), '');
  }
  const summaryFile = path.join(dir, 'summary.json');
  const code = await main(['--scenarios', 'linux', '--source', 'ref', '--summary', summaryFile], {env: {}, repoRoot: dir, stdout: () => {}, stderr: () => {}});
  const summary = JSON.parse(await readFile(summaryFile, 'utf8'));
  await rm(dir, {recursive: true, force: true});
  assert.equal(code, 2);
  assert.equal(summary.aborted, 'environment');
  assert.equal(summary.scenarios.linux.status, 'not-run');
});

// A real run (no --dry) against the fake Hetzner API whose asset build fails: before the release
// exists. The run stops in its `assets` phase with a summary, and the release it never made is
// nothing to delete (gh: "release not found"), not a second failure.
test('a run that fails building its assets writes the summary and does not fail on the release it never made', async () => {
  const dir = await mkdtemp(path.join(os.tmpdir(), 'run-assets-'));
  for (const [f, body] of [['setup/build.mjs', ''], ['scripts/release-assets.sh', ''], ['suslik/package.json', '{"version": "0.9.0"}']]) {
    await mkdir(path.dirname(path.join(dir, f)), {recursive: true});
    await writeFile(path.join(dir, f), body);
  }
  const hetzner = await startFakeHetzner();
  const lines = [];
  const ghCalls = [];
  const exec = async (cmd, args) => {
    if (cmd === 'git') return 'abc123\n';
    if (cmd.endsWith('release-assets.sh')) throw Object.assign(new Error('Command failed: release-assets.sh'), {stderr: 'release-assets: gitleaks is not installed\n'});
    if (cmd === 'gh') {
      ghCalls.push(args.slice(0, 2).join(' '));
      if (args[0] === 'release' && args[1] === 'delete') throw Object.assign(new Error(`Command failed: gh ${args.join(' ')}`), {stderr: 'release not found\n'});
    }
    return '';
  };
  const summaryFile = path.join(dir, 'summary.json');
  const fetch = (url, init) => globalThis.fetch(String(url).replace('https://api.hetzner.cloud/v1', hetzner.url), init);
  try {
    const code = await main(['--scenarios', 'cloud', '--source', 'ref', '--summary', summaryFile], {
      env: {E2E_HCLOUD_TOKEN: 'fake-hcloud-token', E2E_ANTHROPIC_API_KEY: 'fake-anthropic-key', E2E_OPENAI_API_KEY: 'fake-openai-key', E2E_RUN_ID: 'r-2', E2E_BROWSER_WS: 'ws://127.0.0.1:9/', E2E_BROWSER_WS_FILE: WS_FILE},
      repoRoot: dir, exec, fetch, stdout: (l) => lines.push(l), stderr: (l) => lines.push(l),
    });
    const log = lines.join('\n');
    assert.equal(code, 1, log);
    assert.deepEqual(ghCalls, ['release delete'], 'the release it never made is still asked for');
    assert.doesNotMatch(log, /could not delete release/);
    const summary = JSON.parse(await readFile(summaryFile, 'utf8'));
    assert.equal(summary.aborted, 'assets');
    assert.equal(summary.scenarios.cloud.status, 'not-run');
  } finally {
    await hetzner.close();
    await rm(dir, {recursive: true, force: true});
  }
});

// A scenario's time is its wall-clock time; its steps overlap, so their sum is not.
test('the summary table shows each scenario\'s wall-clock time, not the sum of its steps', () => {
  const table = summaryTable({cloud: {status: 'pass', failedCheck: null, steps: {'await-outcome': 40_000, 'certificate-step': 38_000, 'not-on-http': 30_000}, ms: 41_400}});
  assert.match(table, /\| cloud \| pass \| {2}\| 41 s \|/);
});

test('a dry run times each scenario by the clock', {skip, timeout: 120_000}, async () => {
  const {code, log, summary, table, wallMs} = await dry([]);
  assert.equal(code, 0, log);
  for (const [n, s] of Object.entries(summary.scenarios)) {
    assert.ok(s.ms > 0 && s.ms <= wallMs, `${n}: ${s.ms} ms in a ${wallMs} ms run`);
    assert.ok(s.ms >= Math.max(...Object.values(s.steps)), `${n}: shorter than its longest step`);
    assert.ok(table.includes(`| ${n} | pass |  | ${Math.round(s.ms / 1000)} s |`), table);
  }
});

// The fake page's options a scenario sets for itself (the linux checksum) never leak into the
// caller's knobs, so the same knobs serve a second run with another run id.
test('the dry-run knobs are never changed by a run', {skip, timeout: 120_000}, async () => {
  const dryKnobs = {};
  for (const id of ['knobs-1', 'knobs-2']) {
    const {code, log} = await dry(['--scenarios', 'linux'], {dryKnobs, env: {E2E_RUN_ID: id}});
    assert.equal(code, 0, `${id}: ${log}`);
  }
  assert.deepEqual(dryKnobs, {});
});

// SIGINT on cancel, then SIGTERM (and a repeated SIGINT): one cleanup, one summary, one exit code.
// The signals go out the moment the run creates its first server, so they always land mid-run. (They
// used to follow a 20 ms poll for that server: on a loaded CI box the run could end first, its handlers
// gone, and the test waited 120 s for an exit nobody would call. Now a missing exit fails within 60 s,
// with the run's log.)
test('signals during a run clean up once and write the summary', {skip, timeout: 120_000}, async () => {
  const signals = new EventEmitter();
  const exits = [];
  const cleanups = [];
  const lines = [];
  let hetzner;
  let runEnded = false;
  let signalledMidRun = null;
  let exited;
  const exitedP = new Promise((r) => { exited = r; });
  const signal = () => {
    signalledMidRun = !runEnded && signals.listenerCount('SIGINT') > 0;
    signals.emit('SIGINT');
    signals.emit('SIGTERM');
    signals.emit('SIGINT');
  };
  const runP = dry([], {
    handleSignals: true, signals, exit: (c) => { exits.push(c); exited(); },
    cleanupImpl: (...a) => { cleanups.push(Date.now()); return cleanup(...a); },
    onLine: (l) => lines.push(l),
    onDry: (f) => {
      hetzner = f.hetzner;
      const created = hetzner.state.created;
      const push = created.push.bind(created);
      created.push = (...a) => { const n = push(...a); if (n === 1) setImmediate(signal); return n; };
    },
  }).finally(() => { runEnded = true; });
  let late;
  const noExit = new Promise((_, reject) => { late = setTimeout(() => reject(new Error(`no exit 60 s after the signals (sent mid-run: ${signalledMidRun}); the run said:\n${lines.join('\n')}`)), 60_000); });
  try {
    await Promise.race([exitedP, noExit]);
  } finally {
    clearTimeout(late);
  }
  assert.equal(signalledMidRun, true, 'the signals came while the run was going, with its handlers on');
  const {code, summary, log} = await runP;
  assert.ok(hetzner.state.created.length, 'no server was created');
  assert.deepEqual(exits, [130]);
  assert.equal(code, 130);
  const markerChecks = hetzner.state.calls.filter((c) => c.method === 'GET' && c.path === '/ssh_keys' && c.query.includes('name='));
  assert.equal(markerChecks.length, 2, 'preflight and one cleanup, nothing more');
  assert.equal((log.match(/^SIG\w+: cleaning up$/gm) ?? []).length, 1, log);
  assert.equal(cleanups.length, 1, 'the run cleaned up more than once');
  assert.doesNotMatch(log, /^cleanup: /m);
  assert.equal(hetzner.state.servers.size, 0);
  assert.equal(summary.aborted, 'signal SIGINT');
  assert.equal(signals.listenerCount('SIGINT') + signals.listenerCount('SIGTERM'), 0);
});

for (const [name, size] of [['under 2 GB', 'cx-tiny'], ['over the cost cap', 'cx-huge']]) {
  test(`a page-created server ${name} ends the scenario at once and is deleted`, {skip, timeout: 120_000}, async () => {
    const {code, summary, fakes} = await dry(['--scenarios', 'cloud'], {dryKnobs: {pageInit: {size}}});
    assert.notEqual(code, 0);
    const s = summary.scenarios.cloud;
    assert.equal(s.status, 'fail');
    assert.equal(s.failedCheck, name === 'under 2 GB' ? 'server-size' : 'cost-cap');
    // nothing after the size check ran: not the done screen, not a single check on the server
    assert.equal(s.steps['read-done'], undefined);
    assert.ok(fakes.hetzner.state.deletes.some((d) => d.kind === 'servers'), 'the server was deleted');
    assert.equal(fakes.hetzner.state.servers.size, 0);
  });
}

test('bad usage exits 2', async () => {
  const lines = [];
  assert.equal(await main(['--scenarios', 'nope', '--source', 'ref', '--dry'], {env: {}, stdout: () => {}, stderr: (l) => lines.push(l)}), 2);
  assert.equal(await main(['--source', 'ref', '--bogus'], {env: {}, stdout: () => {}, stderr: () => {}}), 2);
  assert.equal(await main(['--source', 'ref', '--page-url', 'https://x.test/'], {env: {}, stdout: () => {}, stderr: () => {}}), 2);
});

// The runner's SIGTERM can come while the run's own cleanup is under way: it must neither start a
// second cleanup nor find no handler (which would kill the process half way through).
test('a signal during the normal cleanup waits for that cleanup', {skip, timeout: 120_000}, async () => {
  const signals = new EventEmitter();
  const exits = [];
  const cleanups = [];
  const {code, summary} = await dry(['--scenarios', 'cloud-failure'], {
    handleSignals: true, signals, exit: (c) => exits.push(c),
    cleanupImpl: async (...a) => {
      cleanups.push(1);
      assert.ok(signals.listenerCount('SIGTERM') > 0, 'no handler while cleaning up');
      signals.emit('SIGTERM');
      return cleanup(...a);
    },
  });
  assert.equal(cleanups.length, 1);
  assert.deepEqual(exits, [143]);
  assert.equal(code, 143);
  assert.equal(summary.scenarios['cloud-failure'].status, 'pass');
});

// The real process, as the runner signals it on cancel: SIGINT, SIGTERM, SIGINT again. Nothing
// else (Playwright installs its own handlers by default) may exit before the cleanup and summary.
test('a cancelled dry-run process cleans up once, writes its summary and exits 130', {skip, timeout: 120_000}, async () => {
  const dir = await mkdtemp(path.join(os.tmpdir(), 'run-signal-'));
  const summaryFile = path.join(dir, 'summary.json');
  const cli = fileURLToPath(new URL('../bin/run.mjs', import.meta.url));
  const child = spawn(process.execPath, [cli, '--scenarios', 'cloud,linux,cloud-failure', '--source', 'ref', '--dry', '--summary', summaryFile], {env: {...process.env, E2E_RUN_ID: 'sig-1'}});
  let out = '';
  let sent = false;
  const onData = (d) => {
    out += d;
    if (!sent && out.includes('step create-server')) {
      sent = true;
      child.kill('SIGINT');
      setTimeout(() => child.kill('SIGTERM'), 5);
      setTimeout(() => child.kill('SIGINT'), 10);
    }
  };
  child.stdout.on('data', onData);
  child.stderr.on('data', onData);
  const code = await new Promise((r) => child.on('exit', (c) => r(c)));
  try {
    assert.ok(sent, out);
    assert.equal(code, 130, out);
    assert.equal((out.match(/^SIG\w+: cleaning up$/gm) ?? []).length, 1, out);
    assert.doesNotMatch(out, /^cleanup: /m, out);
    const summary = JSON.parse(await readFile(summaryFile, 'utf8'));
    assert.equal(summary.aborted, 'signal SIGINT');
  } finally {
    await rm(dir, {recursive: true, force: true});
  }
});

test('the run\'s location turns daily over the three locations, so no address is set up more than about twice a week', async () => {
  const {ROTATION, rotatingLocation} = await import('../bin/run.mjs');
  const day = 86_400_000;
  const t0 = Date.parse('2026-11-25T12:00:00Z');
  assert.deepEqual([0, 1, 2, 3].map((d) => rotatingLocation(t0 + d * day)), ['hel1', 'nbg1', 'fsn1', 'hel1']);
  assert.deepEqual([...ROTATION].sort(), ['fsn1', 'hel1', 'nbg1']);
});

// Each install has its own name, <prefix>-<ip>.sslip.io (run 45667015926: a reused address had used
// up Let's Encrypt's five certificates for <ip>.sslip.io): the run checks it reaches the server so.
test('addressFrom: the server is reached by its prefixed name, for the address on screen', () => {
  assert.equal(addressFrom('203.0.113.7', 'k7m2qx-203-0-113-7.sslip.io'), 'https://k7m2qx-203-0-113-7.sslip.io');
  assert.equal(addressFrom('203.0.113.7', 'k7m2qx-203-0-113-7.nip.io'), 'https://k7m2qx-203-0-113-7.sslip.io');
  // the fake page shows its URL
  assert.equal(addressFrom('https://k7m2qx-203-0-113-7.sslip.io', 'k7m2qx-203-0-113-7.sslip.io'), 'https://k7m2qx-203-0-113-7.sslip.io');
  const fails = (check) => (e) => e.check === check;
  assert.throws(() => addressFrom('203.0.113.7', '203-0-113-7.sslip.io'), fails('server-name'));
  assert.throws(() => addressFrom('203.0.113.7', null), fails('server-name'));
  assert.throws(() => addressFrom('203.0.113.7', 'k7m2qx-203-0-113-8.sslip.io'), fails('server-address'));
  assert.throws(() => addressFrom('203.0.113.7', 'k7m2qx-203-0-113-7.sslip.io.evil.example'), fails('server-name'));
  assert.throws(() => addressFrom('no address', 'k7m2qx-203-0-113-7.sslip.io'), fails('server-address'));
});

// ---- a release page; the refused key's recovery

// A release build has no download-token field (the dry run always has a token): cloud and
// cloud-failure pass, and the run says the token was not typed.
test('a dry run of a release page passes cloud and cloud-failure, and says the token went untyped', {skip, timeout: 120_000}, async () => {
  const {code, log, summary} = await dry(['--scenarios', 'cloud,cloud-failure'], {dryKnobs: {pageInit: {release: true}}});
  assert.equal(code, 0, log);
  for (const s of Object.values(summary.scenarios)) assert.equal(s.status, 'pass');
  for (const n of ['cloud', 'cloud-failure']) assert.match(log, new RegExp(`\\[${n}\\] a download token was given, but this page is a release build with no token field: not typed`));
});

test('linux-key-refused is opt-in: a run without --scenarios runs the other three', {skip, timeout: 120_000}, async () => {
  const {ALL, OPT_IN} = await import('../bin/run.mjs');
  assert.deepEqual(ALL, ['cloud', 'linux', 'cloud-failure']);
  assert.deepEqual(OPT_IN, ['linux-key-refused']);
  const dir = await mkdtemp(path.join(os.tmpdir(), 'run-test-'));
  try {
    const code = await main(['--source', 'ref', '--dry', '--summary', path.join(dir, 'summary.json')], {env: {E2E_RUN_ID: 'test-1', E2E_TIMEOUT_MIN: '1'}, stdout: () => {}, stderr: () => {}});
    assert.equal(code, 0);
    assert.deepEqual(Object.keys(JSON.parse(await readFile(path.join(dir, 'summary.json'), 'utf8')).scenarios), ALL);
  } finally {
    await rm(dir, {recursive: true, force: true});
  }
});

// The Linux path with the refused key, then "Change answers" and the run's own provider and key: the
// fake server got the invalid key first and the run's key second, one retry between, and setup ended
// done with the checks of a finished server.
for (const [name, want] of [['openai', 'OPENAI_API_KEY=sk-e2e-dry-openai-'], ['anthropic', 'ANTHROPIC_API_KEY=sk-ant-e2e-dry-key-']]) {
  test(`linux-key-refused (E2E_AI_PROVIDER=${name}): the new key goes to the same server after one retry, and setup is done`, {skip, timeout: 120_000}, async () => {
    const {code, log, summary, fakes} = await dry(['--scenarios', 'linux-key-refused'], {env: {E2E_AI_PROVIDER: name}});
    assert.equal(code, 0, log);
    const r = summary.scenarios['linux-key-refused'];
    assert.equal(r.status, 'pass');
    for (const n of ['change-answers', 'await-outcome-again', 'pair-devices', 'owner-login']) assert.ok(n in r.steps, n);
    assert.match(log, /\[linux-key-refused\] failure panel: step at install: Anthropic did not accept this API key/);
    const [server] = fakes.servers;
    assert.equal(server.state.retries, 1);
    assert.equal(server.state.answersPosted.length, 2);
    assert.ok(server.state.answersPosted[0].includes('ANTHROPIC_API_KEY=sk-ant-e2e-invalid-key-'));
    assert.ok(server.state.answersPosted[1].includes(`AI_PROVIDER=${AI_PROVIDERS[name].choice}\n`));
    assert.ok(server.state.answersPosted[1].includes(want));
    assert.ok(!server.state.answersPosted[1].includes('invalid-key'));
    assert.equal(fakes.hetzner.state.servers.size, 0);
  });
}

test('linux-key-refused fails when the refused key reaches done', {skip, timeout: 120_000}, async () => {
  const {code, summary} = await dry(['--scenarios', 'linux-key-refused'], {dryKnobs: {acceptRefusedKey: true}});
  assert.equal(code, 1);
  assert.equal(summary.scenarios['linux-key-refused'].failedCheck, 'reached-done-with-invalid-key');
});

// cloud-failure: the refused key's panel offers no "Try again" (the server's failure says retry
// "answers"), and after the delete "Start again" leads back to the AI step.
test('cloud-failure fails when the refused key\'s panel offers "Try again"', {skip, timeout: 120_000}, async () => {
  const {code, summary} = await dry(['--scenarios', 'cloud-failure'], {dryKnobs: {cloudFailure: {retry: undefined}}});
  assert.equal(code, 1);
  assert.equal(summary.scenarios['cloud-failure'].failedCheck, 'no-bare-retry');
});

test('cloud-failure fails when "Start again" does not lead back to the AI step', {skip, timeout: 120_000}, async () => {
  const {code, summary, fakes} = await dry(['--scenarios', 'cloud-failure'], {dryKnobs: {pageInit: {noStartAgain: true}}});
  assert.equal(code, 1);
  assert.equal(summary.scenarios['cloud-failure'].failedCheck, 'start-again');
  assert.equal(fakes.hetzner.state.servers.size, 0);
});
