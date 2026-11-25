// SPDX-License-Identifier: AGPL-3.0-only
// lib/browser.mjs: a real run connects to the Playwright server in the container, never launches a
// Chromium on the host; a dry run without the server launches one here.
import {test} from 'node:test';
import assert from 'node:assert/strict';
import {browserEndpoint, startBrowser} from '../lib/browser.mjs';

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

test('the endpoint is the loopback ws URL of the server, or nothing', () => {
  assert.equal(browserEndpoint({}), null);
  assert.equal(browserEndpoint({E2E_BROWSER_WS: ''}), null);
  assert.equal(browserEndpoint({E2E_BROWSER_WS: 'ws://127.0.0.1:41234/'}), 'ws://127.0.0.1:41234/');
  for (const bad of ['ws://172.17.0.2:3000/', 'wss://127.0.0.1:3000/', 'ws://127.0.0.1/', 'http://127.0.0.1:3000/', 'x']) {
    assert.throws(() => browserEndpoint({E2E_BROWSER_WS: bad}), /E2E_BROWSER_WS/, bad);
  }
});

test('a real run connects to the container and says so', async () => {
  for (const dry of [false, true]) {
    const {chromium, calls} = fakeChromium();
    const lines = [];
    await startBrowser({chromium, env: {E2E_BROWSER_WS: 'ws://127.0.0.1:41234/'}, dry, log: (l) => lines.push(l)});
    assert.deepEqual(calls.map((c) => c[0]), ['connect']);
    assert.equal(calls[0][1], 'ws://127.0.0.1:41234/');
    assert.match(lines.join('\n'), /^browser: Chromium 150\.0\.0\.0 in the Playwright container \(server at ws:\/\/127\.0\.0\.1:41234\/\)$/);
  }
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
