// SPDX-License-Identifier: AGPL-3.0-only
// lib/browser.mjs: a real run connects to the Playwright server in the container, never launches a
// Chromium on the host; a dry run without the server launches one here.
import {test} from 'node:test';
import assert from 'node:assert/strict';
import {spawnSync} from 'node:child_process';
import {mkdtempSync, writeFileSync, rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import path from 'node:path';
import {fileURLToPath} from 'node:url';
import {browserEndpoint, readWsPath, startBrowser} from '../lib/browser.mjs';

const TEST_PATH = 'wspath-test-'.padEnd(48, 'x');
const fileOf = (content = `${TEST_PATH}\n`) => {
  const dir = mkdtempSync(path.join(tmpdir(), 'wspath-'));
  const f = path.join(dir, 'ws-path');
  writeFileSync(f, content, {mode: 0o600});
  return {f, done: () => rmSync(dir, {recursive: true, force: true})};
};

const fakeChromium = () => {
  const calls = [];
  const browser = {version: () => '150.0.0.0'};
  return {
    calls,
    chromium: {
      connect: async (ws, opts) => { calls.push(['connect', ws, opts]); return browser; },
      launch: async (opts) => { calls.push(['launch', opts]); return browser; },
    },
  };
};

test('the endpoint is the loopback ws URL of the server plus the secret path from the file, or nothing', () => {
  const {f, done} = fileOf();
  try {
    assert.equal(browserEndpoint({}), null);
    assert.equal(browserEndpoint({E2E_BROWSER_WS: ''}), null);
    const ep = browserEndpoint({E2E_BROWSER_WS: 'ws://127.0.0.1:41234/', E2E_BROWSER_WS_FILE: f});
    assert.equal(ep.url, `ws://127.0.0.1:41234/${TEST_PATH}`);
    assert.equal(ep.shown, 'ws://127.0.0.1:41234/');
    for (const bad of ['ws://172.17.0.2:3000/', 'wss://127.0.0.1:3000/', 'ws://127.0.0.1/', 'http://127.0.0.1:3000/', 'x', `ws://127.0.0.1:3000/${TEST_PATH}`]) {
      assert.throws(() => browserEndpoint({E2E_BROWSER_WS: bad, E2E_BROWSER_WS_FILE: f}), (e) => /E2E_BROWSER_WS/.test(e.message) && !e.message.includes(TEST_PATH), bad);
    }
  } finally { done(); }
});

test('a missing, unreadable, empty or too short path file fails clearly, and never prints a secret', () => {
  const ws = 'ws://127.0.0.1:41234/';
  assert.throws(() => browserEndpoint({E2E_BROWSER_WS: ws}), /E2E_BROWSER_WS_FILE is not set/);
  assert.throws(() => browserEndpoint({E2E_BROWSER_WS: ws, E2E_BROWSER_WS_FILE: '/nonexistent/ws-path'}), /cannot read the server's path file \(ENOENT\)/);
  assert.throws(() => readWsPath('/x', () => { throw Object.assign(new Error('nope'), {code: 'EACCES'}); }), /cannot read.*EACCES/);
  for (const content of ['', '\n', 'short', 'has/slash/'.repeat(8)]) {
    const {f, done} = fileOf(content);
    try {
      assert.throws(() => browserEndpoint({E2E_BROWSER_WS: ws, E2E_BROWSER_WS_FILE: f}), /does not hold a path of 32 or more/, JSON.stringify(content));
    } finally { done(); }
  }
});

test('a real run connects with the secret path and logs host:port only', async () => {
  const {f, done} = fileOf();
  try {
    for (const dry of [false, true]) {
      const {chromium, calls} = fakeChromium();
      const lines = [];
      await startBrowser({chromium, env: {E2E_BROWSER_WS: 'ws://127.0.0.1:41234/', E2E_BROWSER_WS_FILE: f}, dry, log: (l) => lines.push(l)});
      assert.deepEqual(calls.map((c) => c[0]), ['connect']);
      assert.equal(calls[0][1], `ws://127.0.0.1:41234/${TEST_PATH}`);
      assert.match(lines.join('\n'), /^browser: Chromium 150\.0\.0\.0 in the Playwright container \(server at ws:\/\/127\.0\.0\.1:41234\/\)$/);
      assert.ok(!lines.join('\n').includes(TEST_PATH));
    }
  } finally { done(); }
});

test('a failing connect does not put the path in the error either', async () => {
  const {f, done} = fileOf();
  try {
    const chromium = {connect: async (ws) => { throw new Error(`connect ECONNREFUSED ${new URL(ws).host}`); }};
    await assert.rejects(startBrowser({chromium, env: {E2E_BROWSER_WS: 'ws://127.0.0.1:41234/', E2E_BROWSER_WS_FILE: f}, dry: false, log: () => {}}), (e) => !e.message.includes(TEST_PATH));
  } finally { done(); }
});

// The container's entry (bin/browser-server.mjs) must refuse to start without the secret file, so a
// job that lost it fails instead of serving an open server. It exits before launching any browser.
test('the container entry refuses to start without a valid secret path file, and prints no secret', () => {
  const entry = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'bin', 'browser-server.mjs');
  const cases = [['/nonexistent/ws-path', /cannot read the secret path file.*ENOENT.*refusing to start/]];
  const short = fileOf('tooshort');
  cases.push([short.f, /does not hold a path of 32 or more.*refusing to start/]);
  try {
    for (const [file, re] of cases) {
      const r = spawnSync(process.execPath, [entry], {env: {PATH: process.env.PATH, WS_PATH_FILE: file}, encoding: 'utf8', timeout: 30_000});
      assert.equal(r.status, 1, r.stderr);
      assert.match(r.stderr, re);
      assert.ok(!r.stdout.includes('Listening'));
    }
    const unset = spawnSync(process.execPath, [entry], {env: {PATH: process.env.PATH}, encoding: 'utf8', timeout: 30_000});
    assert.equal(unset.status, 1);
    assert.match(unset.stderr, /\/run\/ws-path.*refusing to start/);
  } finally { short.done(); }
});

test('a real run without the container launches nothing', async () => {
  const {chromium, calls} = fakeChromium();
  await assert.rejects(startBrowser({chromium, env: {}, dry: false, log: () => {}}), /Playwright container: E2E_BROWSER_WS is not set/);
  assert.deepEqual(calls, []);
});

test('a dry run without the container launches Chromium here, with no E2E_ key and no Playwright signal handler', async () => {
  const {chromium, calls} = fakeChromium();
  const lines = [];
  const before = process.env.E2E_HCLOUD_TOKEN;
  process.env.E2E_HCLOUD_TOKEN = 'browser-test-token';
  try {
    await startBrowser({chromium, env: {}, dry: true, log: (l) => lines.push(l)});
  } finally {
    if (before === undefined) delete process.env.E2E_HCLOUD_TOKEN;
    else process.env.E2E_HCLOUD_TOKEN = before;
  }
  assert.deepEqual(calls.map((c) => c[0]), ['launch']);
  const opts = calls[0][1];
  assert.equal(opts.handleSIGINT, false);
  assert.equal(opts.handleSIGTERM, false);
  assert.equal(opts.handleSIGHUP, false);
  assert.ok(!Object.keys(opts.env).some((k) => k.startsWith('E2E_')));
  assert.match(lines.join('\n'), /on this host \(dry run\)/);
});
