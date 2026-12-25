// SPDX-License-Identifier: AGPL-3.0-only
// The Camoucat module's solve_captcha (docs/examples/owner-modules/camoucat/image/captcha.js): it solves on the tab the
// session is on, and sends nothing without a key. The server and the browser are stand-ins with upstream's shapes.
import test from 'node:test';
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { addSolveCaptcha, launched } from '../docs/examples/owner-modules/camoucat/image/captcha.js';

function fakeBrowser (name) {
  const browser = new EventEmitter();
  const context = new EventEmitter();
  const tab = (n) => Object.assign(new EventEmitter(), { url: () => `${name}/${n}`, context: () => context });
  const first = tab(0);
  context.pages = () => [first];
  browser.contexts = () => [context];
  return { browser, first, openTab: (n) => { const t = tab(n); context.emit('page', t); return t; } };
}

function setup (t, { key = 'secret-key', solve = async () => ({ isSolved: true }) } = {}) {
  const dir = mkdtempSync(path.join(tmpdir(), 'captcha-'));
  t.after(() => rmSync(dir, { recursive: true }));
  const keyFile = path.join(dir, 'key');
  writeFileSync(keyFile, `${key}\n`);
  const text = (value) => ({ content: [{ type: 'text', text: JSON.stringify(value) }] });
  const tools = {
    session_open: { handler: async ({ id, browser, wait }) => { await wait; launched(browser); return text({ session_id: id }); } },
    switch_tab: { handler: async ({ fail }) => ({ ...text({}), isError: fail }) },
  };
  const server = { _registeredTools: tools, registerTool: (name, _, handler) => { tools[name] = { handler }; } };
  const solved = [];
  addSolveCaptcha(server, { keyFile, timeoutMs: 1, solver: ({ apiKey }) => ({
    solve: (page) => { solved.push([apiKey, page.url()]); return solve(page); } }) });
  const call = async (name, args) => {
    const result = await tools[name].handler(args);
    return { isError: Boolean(result.isError), ...JSON.parse(result.content[0].text) };
  };
  return { call, solved, keyFile };
}

test('two sessions opened at once each solve on their own browser', async (t) => {
  const { call, solved } = setup(t);
  const [a, b] = [fakeBrowser('a'), fakeBrowser('b')];
  let release;
  const opening = call('session_open', { id: 'A', browser: a.browser, wait: new Promise((r) => { release = r; }) });
  await call('session_open', { id: 'B', browser: b.browser });
  release();
  await opening;
  assert.equal((await call('solve_captcha', { session_id: 'A' })).solved, true);
  await call('solve_captcha', { session_id: 'B' });
  assert.deepEqual(solved, [['secret-key', 'a/0'], ['secret-key', 'b/0']]);
});

test('it follows the tab the session is on, as Camoucat does', async (t) => {
  const { call, solved } = setup(t);
  const a = fakeBrowser('a');
  await call('session_open', { id: 'A', browser: a.browser });
  const second = a.openTab(1);
  const on = async () => { await call('solve_captcha', { session_id: 'A' }); return solved.at(-1)[1]; };
  assert.equal(await on(), 'a/0');
  await call('switch_tab', { session_id: 'A', index: 1, fail: true });
  assert.equal(await on(), 'a/0');
  await call('switch_tab', { session_id: 'A', index: 1 });
  assert.equal(await on(), 'a/1');
  second.emit('close');
  assert.equal(await on(), 'a/0');
  a.browser.emit('disconnected');
  assert.match((await call('solve_captcha', { session_id: 'A' })).error, /No open session/);
});

test('without a key nothing is solved, and a key added later works at once', async (t) => {
  const { call, solved, keyFile } = setup(t, { key: '' });
  await call('session_open', { id: 'A', browser: fakeBrowser('a').browser });
  const refused = await call('solve_captcha', { session_id: 'A' });
  assert.equal(refused.isError, true);
  assert.match(refused.error, /not set up/);
  assert.deepEqual(solved, []);
  writeFileSync(keyFile, 'later');
  assert.equal((await call('solve_captcha', { session_id: 'A' })).solved, true);
});

test('a failure is an error without the key in it, and the next call may try again', async (t) => {
  const { call } = setup(t, { solve: async () => { throw new Error('refused secret-key'); } });
  await call('session_open', { id: 'A', browser: fakeBrowser('a').browser });
  for (let i = 0; i < 2; i++) {
    const failed = await call('solve_captcha', { session_id: 'A' });
    assert.deepEqual([failed.isError, failed.solved, failed.error], [true, false, 'refused <key>']);
  }
});

test('a second call while one is solving is refused', async (t) => {
  let finish;
  const { call } = setup(t, { solve: () => new Promise((r) => { finish = r; }) });
  await call('session_open', { id: 'A', browser: fakeBrowser('a').browser });
  const first = call('solve_captcha', { session_id: 'A' });
  assert.match((await call('solve_captcha', { session_id: 'A' })).error, /already being solved/);
  finish({ isSolved: true });
  assert.equal((await first).solved, true);
});

test('a server without the tools it follows is refused at the start', () => {
  assert.throws(() => addSolveCaptcha({ _registeredTools: {} }, {}), /no session_open tool/);
});

test('the container has 2 GB for each browser the server lets open', () => {
  const module = JSON.parse(readFileSync(new URL('../docs/examples/owner-modules/camoucat/module.json', import.meta.url), 'utf8'));
  const server = readFileSync(new URL('../docs/examples/owner-modules/camoucat/image/server.js', import.meta.url), 'utf8');
  const browsers = Number(/const MAX_BROWSERS = (\d+);/.exec(server)[1]);
  assert.ok(parseInt(module.containers[0].memory, 10) >= 2 * browsers, `${module.containers[0].memory} for ${browsers} browsers`);
});
