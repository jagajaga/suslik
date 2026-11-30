// SPDX-License-Identifier: AGPL-3.0-only
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { LINUX_REACHABLE, linuxCardModel, linuxCommand, linuxServerEvent, linuxStatusEvent, renderLinux } from '../src/linux.js';
import '../src/prerelease.js';
import { macModel, renderMac } from '../src/mac.js';

const CODE = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567ABCDEFGHIJKLMNOPQRST';
const rel = { release: 'v1.2.3', prerelease: false, setupUrl: null };

test('linux command embeds version and code and nothing else', () => {
  assert.match(linuxCommand({ ...rel, release: 'v0.0.0-test' }, CODE), new RegExp('/download/v0\\.0\\.0-test/setup\\.sh \\| sudo sh -s -- ' + CODE + '$'));
  assert.equal(linuxCode(), 'curl -fsSL https://github.com/jagajaga/suslik/releases/download/v1.2.3/setup.sh | sudo sh -s -- ' + CODE);
  function linuxCode() { return linuxCommand(rel, CODE); }
});

test('the pre-release command reads the token from the shell variable', () => {
  const url = 'https://api.github.com/repos/jagajaga/suslik/releases/assets/1';
  const cmd = linuxCommand({ release: 'v1.2.3-e2e.9', prerelease: true, setupUrl: url }, CODE);
  assert.equal(cmd, 'curl -fsSL -H "Authorization: Bearer $SUSLIK_FETCH_TOKEN" -H "Accept: application/octet-stream" ' + url + ' | sudo SUSLIK_FETCH_TOKEN="$SUSLIK_FETCH_TOKEN" sh -s -- ' + CODE);
  assert.equal(linuxCardModel({ ...rel, prerelease: true, setupUrl: url }, CODE).note, 'Set SUSLIK_FETCH_TOKEN in this shell first.');
  assert.equal(linuxCardModel(rel, CODE).note, null);
});

test('a bad version, code or url is refused rather than put in a shell command', () => {
  for (const r of ['v1.2', '1.2.3', 'v1.2.3; rm -rf /', 'v1.2.3-a;b', 'v1.2.3-', 'v1.2.3-a b', 'v1.2.3\n', null]) assert.throws(() => linuxCommand({ release: r }, CODE), String(r));
  for (const c of ['', 'abc', CODE + 'A', CODE.slice(1) + '1', CODE.slice(1) + ';', CODE.toLowerCase()]) assert.throws(() => linuxCommand(rel, c), c);
  for (const u of ['http://x.example/a', 'https://x.example/a b', 'https://x.example/$(id)', 'https://x.example/a;b', null]) assert.throws(() => linuxCommand({ prerelease: true, setupUrl: u }, CODE), String(u));
});

test('the card shows the build checksum and sends the pasted address', () => {
  const model = linuxCardModel({ ...rel, setupSha256: 'f'.repeat(64) }, CODE);
  assert.equal(model.sha256, 'f'.repeat(64));
  const sent = [];
  const kids = [];
  const deps = {
    card: (title, body) => ({ title, body }), message: (t) => ({ message: t }), codeBlock: (t, id) => ({ code: t, id }),
    field: (o) => { kids.push(o); return { field: o.testid }; }, emit: (e) => sent.push(e),
  };
  const card = renderLinux(model, deps);
  assert.ok(card.body.some((b) => b?.id === 'linux-command' && b.code === model.command));
  assert.ok(card.body.some((b) => b?.code === 'f'.repeat(64) && b.id === 'linux-checksum'));
  assert.equal(kids[0].label, 'Paste the address setup.sh prints');
  assert.equal(kids[0].testid, 'linux-server');
  kids[0].onInput('https://203-0-113-7.sslip.io');
  assert.deepEqual(sent, [{ kind: 'setLinuxServer', text: 'https://203-0-113-7.sslip.io' }]);
  assert.deepEqual(linuxServerEvent('x'), { kind: 'setLinuxServer', text: 'x' });
});

test('the card says, before the command, that the machine must be reachable on 80 and 443', () => {
  // a fresh install behind NAT ran the command first and learnt it from the failure (30 Nov)
  const deps = { card: (title, body) => ({ title, body }), message: (t, tone) => ({ message: t, tone }), codeBlock: (t, id) => ({ code: t, id }),
    field: (o) => ({ field: o.testid }), emit() {} };
  const body = renderLinux(linuxCardModel(rel, CODE), deps).body.filter(Boolean);
  const said = body.findIndex((b) => b.message === LINUX_REACHABLE);
  assert.ok(said >= 0 && said < body.findIndex((b) => b.id === 'linux-command'));
  for (const words of ['public IP address', 'ports 80 and 443', 'SUSLIK_PUBLIC_NAME', 'AWS or Google Cloud']) assert.ok(LINUX_REACHABLE.includes(words), words);
});

test('the answers go once, when the server asks for them', () => {
  assert.deepEqual(linuxStatusEvent({ action: { kind: 'answers' } }, false), { kind: 'sendLinuxAnswers' });
  assert.equal(linuxStatusEvent({ action: { kind: 'answers' } }, true), null);
  assert.equal(linuxStatusEvent({ action: null }, false), null);
  assert.equal(linuxStatusEvent({ action: { kind: 'sign-in' } }, false), null);
  assert.equal(linuxStatusEvent(null, false), null);
});

test('the mac card links the release download and says to keep the Mac on', () => {
  const m = macModel();
  assert.equal(m.downloadUrl, 'https://github.com/jagajaga/suslik-mac/releases/latest/download/Suslik.zip');
  assert.equal(m.note, 'Open Suslik and choose Run Suslik on This Mac. Keep the Mac on so your assistant can answer.');
  const a = { setAttribute() {}, set textContent(v) { this.text = v; } };
  globalThis.document = { createElement: () => a };
  try {
    const card = renderMac(m, { card: (t, body) => ({ t, body }), message: (x) => ({ message: x }) });
    assert.equal(card.body[0], a);
    assert.equal(a.href, m.downloadUrl);
    assert.equal(card.body[1].message, m.note);
  } finally { delete globalThis.document; }
});
