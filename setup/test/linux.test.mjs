// SPDX-License-Identifier: AGPL-3.0-only
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { LINUX_NAT_NOTE, LINUX_REACHABLE, linuxCardModel, linuxPublicIpProblem, linuxChecksumBreaks, linuxCommand, linuxCommandBreaks, linuxServerEvent, linuxStatusEvent, renderLinux } from '../src/linux.js';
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

// Plain objects for the card's pieces; `kids` of a block are what it holds now.
function fakeDeps(over = {}) {
  const fields = [];
  const deps = {
    card: (title, body) => ({ title, body }), message: (t, tone) => ({ message: t, tone, setAttribute() {} }), codeBlock: (t, id) => ({ code: t, id }),
    para: (t, cls) => ({ para: t, cls }), line: (parts, tone) => ({ line: parts, tone }),
    block: (cls, kids) => ({ block: cls, kids, replaceChildren(...k) { this.kids = k; } }),
    disclosure: (title, note, body, opts) => ({ element: { disclosure: title, body, testid: opts?.testid, open: Boolean(opts?.expanded) } }),
    field: (o) => { fields.push(o); return { field: o.testid }; },
    addressField: () => ({ field: 'linux-server' }),
    relay: 'the relay note',
    command: (ip) => linuxCardModel(rel, CODE, { publicIp: ip }).command,
    ...over,
  };
  return { deps, fields };
}
const shownCommand = (card) => card.body.find((b) => b?.block === 'linux-command-slot').kids[0];

test('the card shows the command and the build checksum, and offers the pasted address only as a fallback', () => {
  const model = linuxCardModel({ ...rel, setupSha256: 'f'.repeat(64) }, CODE);
  assert.equal(model.sha256, 'f'.repeat(64));
  const { deps } = fakeDeps();
  const card = renderLinux(model, deps);
  assert.equal(shownCommand(card).code, model.command);
  assert.ok(model.command.includes(`echo '${'f'.repeat(64)}  suslik-setup.sh' | sha256sum -c -`));
  assert.ok(card.body.find((el) => el?.testid === 'linux-verify').body.some((b) => b?.code === 'f'.repeat(64) && b.id === 'linux-checksum'));
  // the machine reports back by itself; pasting is a closed fallback
  const paste = card.body.find((b) => b?.testid === 'linux-paste');
  assert.equal(paste.open, false);
  assert.deepEqual(paste.body, [{ field: 'linux-server' }]);
  assert.ok(card.body.some((b) => b?.para === 'the relay note'));
  // without the relay, the paste field is open
  const { deps: noRelay } = fakeDeps({ relay: null });
  assert.equal(renderLinux(model, noRelay).body.find((b) => b?.testid === 'linux-paste').open, true);
  assert.deepEqual(linuxServerEvent('x'), { kind: 'setLinuxServer', text: 'x' });
});

test('behind NAT the public address goes on the command as a flag: nothing to edit on the machine', () => {
  const { deps, fields } = fakeDeps();
  const card = renderLinux(linuxCardModel(rel, CODE), deps);
  const ip = fields.find((f) => f.testid === 'linux-public-ip');
  ip.onInput('192.168.1.5');
  assert.ok(!shownCommand(card).code.includes('--public-ip'), 'a private address is refused');
  ip.onInput('203.0.113.7');
  assert.ok(shownCommand(card).code.endsWith(' ' + CODE + ' --public-ip 203.0.113.7'));
  assert.equal(linuxPublicIpProblem('203.0.113.7'), null);
  for (const bad of ['10.0.0.1', '172.16.3.4', '192.168.0.1', '127.0.0.1', '100.64.0.1', '256.1.1.1', '1.2.3', 'x; rm']) assert.ok(linuxPublicIpProblem(bad), bad);
  assert.throws(() => linuxCommand(rel, CODE, { publicIp: '1.2.3.4; id' }));
  for (const words of ['ports 80 and 443']) assert.ok(LINUX_REACHABLE.includes(words), words);
  // the old way, a line added by hand to a root-owned file, is gone
  assert.ok(!LINUX_REACHABLE.includes('SUSLIK_PUBLIC_NAME') && !LINUX_NAT_NOTE.includes('SUSLIK_PUBLIC_NAME'));
});

test('the card links the install guide of its own release, as a link, after the command', () => {
  const made = [];
  const { deps } = fakeDeps({ anchor: (text, url) => { const a = { text, url, attrs: {}, setAttribute(k, v) { this.attrs[k] = v; } }; made.push(a); return a; } });
  const body = renderLinux(linuxCardModel(rel, CODE), deps).body.filter(Boolean);
  assert.deepEqual(made.map((a) => [a.text, a.url]), [['The install guide', 'https://github.com/jagajaga/suslik/blob/v1.2.3/docs/INSTALL.md#from-the-setup-page-or-one-command']]);
  const said = body.findIndex((b) => b.message === LINUX_REACHABLE);
  assert.ok(said >= 0 && said < body.findIndex((b) => b.block === 'linux-command-slot'));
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
