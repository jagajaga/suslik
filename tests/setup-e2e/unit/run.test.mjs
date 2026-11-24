// SPDX-License-Identifier: AGPL-3.0-only
// bin/run.mjs end to end in --dry mode: the real page driver, scenarios and checks against the fakes.
// Skipped when Chromium is not installed (the lint job), unless E2E_REQUIRE_BROWSER=1.
import test from 'node:test';
import assert from 'node:assert/strict';
import {existsSync} from 'node:fs';
import {mkdtemp, readFile, rm} from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import {main} from '../bin/run.mjs';
import {Secrets} from '../lib/redact.mjs';

const required = process.env.E2E_REQUIRE_BROWSER === '1';
const pw = await import('@playwright/test').catch(() => null);
let exe = null;
try {
  exe = pw?.chromium.executablePath();
} catch { /* not installed */ }
const haveBrowser = !!exe && existsSync(exe);
const skip = haveBrowser ? false : 'Chromium is not installed (npm ci and npx playwright install chromium in tests/setup-e2e); set E2E_REQUIRE_BROWSER=1 to fail instead';
if (!haveBrowser && required) test('Chromium is installed (E2E_REQUIRE_BROWSER=1)', () => assert.fail('Chromium is not installed'));

async function dry(extraArgs, {env = {}, ...deps} = {}) {
  const dir = await mkdtemp(path.join(os.tmpdir(), 'run-test-'));
  const lines = [];
  const fakes = {};
  const code = await main(['--scenarios', 'cloud,linux,cloud-failure', '--source', 'ref', '--dry', '--summary', path.join(dir, 'summary.json'), ...extraArgs], {
    env: {E2E_RUN_ID: 'test-1', E2E_TIMEOUT_MIN: '1', ...env},
    stdout: (l) => lines.push(l),
    stderr: (l) => lines.push(l),
    onDry: (f) => Object.assign(fakes, f),
    ...deps,
  });
  const summary = JSON.parse(await readFile(path.join(dir, 'summary.json'), 'utf8').catch(() => 'null'));
  await rm(dir, {recursive: true, force: true});
  return {code, log: lines.join('\n'), summary, fakes};
}

test('dry run of all three scenarios passes against the fakes', {skip, timeout: 120_000}, async () => {
  const {code, log, summary, fakes} = await dry([]);
  assert.equal(code, 0, log);
  assert.deepEqual(Object.keys(summary.scenarios).sort(), ['cloud', 'cloud-failure', 'linux']);
  for (const s of Object.values(summary.scenarios)) assert.equal(s.status, 'pass');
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

test('preflight aborts before any POST when the cap is exceeded', {skip}, async () => {
  const {code, fakes, log} = await dry([], {env: {E2E_COST_CAP_EUR: '0.001'}});
  assert.notEqual(code, 0);
  assert.match(log, /cap/i);
  assert.equal(fakes.hetzner.state.calls.filter((c) => c.method === 'POST').length, 0);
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

test('cloud destinations outside the allowed set fail the scenario', {skip, timeout: 120_000}, async () => {
  const {code, summary, log} = await dry(['--scenarios', 'cloud'], {dryKnobs: {pageInit: {extraHost: 'https://tracker.example.test/x.css'}}});
  assert.notEqual(code, 0);
  assert.equal(summary.scenarios.cloud.failedCheck, 'destinations');
  assert.match(log, /tracker\.example\.test/);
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
  assert.deepEqual(Object.keys(summary).sort(), ['scenarios']);
  for (const s of Object.values(summary.scenarios)) assert.deepEqual(Object.keys(s).sort(), ['failedCheck', 'status', 'steps']);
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

test('the Linux VM is the cheapest current x86 type, never ARM or deprecated', {skip, timeout: 120_000}, async () => {
  const {code, fakes, log} = await dry(['--scenarios', 'linux']);
  assert.equal(code, 0, log);
  const vm = fakes.hetzner.state.created.find((s) => s.name.startsWith('suslik-e2e-vm-'));
  assert.equal(vm.server_type.name, 'cx22');
});

test('a real run without Plan 1/2 files exits non-zero before any request', async () => {
  const empty = await mkdtemp(path.join(os.tmpdir(), 'run-empty-'));
  const lines = [];
  let fetched = 0;
  const code = await main(['--scenarios', 'cloud', '--source', 'ref', '--page-dir', path.join(empty, 'page')], {
    env: {E2E_HCLOUD_TOKEN: 'fake-hcloud-token', E2E_ANTHROPIC_API_KEY: 'fake-anthropic-key', E2E_OPENAI_API_KEY: 'fake-openai-key', E2E_RUN_ID: 'r-1'},
    repoRoot: empty,
    fetch: async () => {
      fetched++;
      throw new Error('network');
    },
    stdout: (l) => lines.push(l),
    stderr: (l) => lines.push(l),
  });
  await rm(empty, {recursive: true, force: true});
  assert.notEqual(code, 0);
  assert.match(lines.join('\n'), /needs Plan 1\/2/);
  assert.equal(fetched, 0);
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
