// SPDX-License-Identifier: AGPL-3.0-only
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { LINUX_REACHABLE, linuxCardModel, linuxChecksumBreaks, linuxCommand, linuxCommandBreaks, linuxServerEvent, linuxStatusEvent, renderLinux } from '../src/linux.js';
import '../src/prerelease.js';
import { macModel, renderMac } from '../src/mac.js';

const CODE = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567ABCDEFGHIJKLMNOPQRST';
const rel = { release: 'v1.2.3', prerelease: false, setupUrl: null };

test('linux command embeds version and code and nothing else', () => {
  assert.match(linuxCommand({ ...rel, release: 'v0.0.0-test' }, CODE), new RegExp('/download/v0\\.0\\.0-test/setup\\.sh && sudo sh suslik-setup\\.sh ' + CODE + '$'));
  assert.equal(linuxCommand(rel, CODE),
    'curl -fsSLo suslik-setup.sh https://github.com/jagajaga/suslik/releases/download/v1.2.3/setup.sh && sudo sh suslik-setup.sh ' + CODE);
});

// A pipe into sh ran nothing and said nothing when the download failed (a wrong version: 404), and the
// checksum the page showed was left to the reader: the command downloads, checks, and runs only then.
test('a release command checks setup.sh against the page\'s SHA-256 before running it', () => {
  const sha = 'c1a0a18a'.repeat(8);
  assert.equal(linuxCommand({ ...rel, setupSha256: sha }, CODE),
    'curl -fsSLo suslik-setup.sh https://github.com/jagajaga/suslik/releases/download/v1.2.3/setup.sh'
    + ` && echo '${sha}  suslik-setup.sh' | sha256sum -c - && sudo sh suslik-setup.sh ` + CODE);
  for (const bad of ['C1A0'.repeat(16), 'c1a0'.repeat(15), "x'; rm -rf / #".padEnd(64, 'a')]) assert.throws(() => linuxCommand({ ...rel, setupSha256: bad }, CODE), /checksum/);
});

test('the command and the checksum wrap only between whole pieces', () => {
  const cmd = linuxCommand({ ...rel, setupSha256: 'f'.repeat(64) }, CODE);
  const pieces = linuxCommandBreaks(cmd);
  assert.equal(pieces.join(''), cmd);
  // a break after each space and /, and in the middle of the checksum; none inside a word
  assert.deepEqual(pieces.slice(0, 4), ['curl ', '-fsSLo ', 'suslik-setup.sh ', 'https://']);
  assert.ok(pieces.includes('setup.sh ') && pieces.includes('suslik-setup.sh\' '));
  assert.equal(pieces.at(-1), CODE);
  assert.ok(pieces.includes('f'.repeat(32) + ' ') && pieces.join('').includes('\'' + 'f'.repeat(64) + '  suslik-setup.sh\''));
  assert.ok(pieces.slice(0, -1).every((p) => p.trim().length <= 33), 'no piece but the code wider than a phone\'s card');
  assert.ok(pieces.includes('\'' + 'f'.repeat(32)), 'the checksum in two even halves');
  assert.deepEqual(linuxChecksumBreaks('a'.repeat(32) + 'b'.repeat(32)), ['a'.repeat(32), 'b'.repeat(32)]);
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
  assert.ok(model.command.includes(`echo '${'f'.repeat(64)}  suslik-setup.sh' | sha256sum -c -`));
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
  for (const words of ['public IP address', 'ports 80 and 443', 'SUSLIK_PUBLIC_NAME', 'AWS or Google Cloud', 'with sudo']) assert.ok(LINUX_REACHABLE.includes(words), words);
});

test('the card links the install guide of its own release, as a link', () => {
  const made = [];
  const deps = { card: (title, body) => ({ title, body }), message: (t, tone) => ({ message: t, tone }), codeBlock: (t, id) => ({ code: t, id }),
    field: (o) => ({ field: o.testid }), emit() {},
    anchor: (text, url) => { const a = { text, url, attrs: {}, setAttribute(k, v) { this.attrs[k] = v; } }; made.push(a); return a; },
    line: (parts, tone) => ({ line: parts, tone }) };
  const body = renderLinux(linuxCardModel(rel, CODE), deps).body.filter(Boolean);
  assert.deepEqual(made.map((a) => [a.text, a.url]), [['The install guide', 'https://github.com/jagajaga/suslik/blob/v1.2.3/docs/INSTALL.md#from-the-setup-page-or-one-command']]);
  const guide = body.findIndex((b) => b.line);
  assert.ok(guide > body.findIndex((b) => b.message === LINUX_REACHABLE) && guide < body.findIndex((b) => b.id === 'linux-command'));
  assert.ok(!LINUX_REACHABLE.includes('as the install guide says'));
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
  assert.equal(m.downloadUrl, 'https://github.com/jagajaga/suslik-mac/releases/latest/download/Suslik.dmg');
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
