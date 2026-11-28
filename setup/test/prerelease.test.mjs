// SPDX-License-Identifier: AGPL-3.0-only
import assert from 'node:assert/strict';
import { execFileSync, spawnSync } from 'node:child_process';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { after, before, test } from 'node:test';
import { bundle } from '../build.mjs';

const setupDir = join(import.meta.dirname, '..');
const work = mkdtempSync(join(tmpdir(), 'setup-prerelease-'));
after(() => rmSync(work, { recursive: true, force: true }));

const gateDir = join(work, 'gate');
before(() => {
  mkdirSync(gateDir);
  writeFileSync(join(gateDir, 'gate.wasm'), Buffer.from([0, 0x61, 0x73, 0x6d, 1, 0, 0, 0]));
  const built = join(setupDir, 'gate/.lake/build/connect-src.txt');
  const lake = spawnSync('lake', ['--version'], { stdio: 'ignore' }).status === 0;
  const line = lake ? execFileSync('lake', ['exe', 'gate-csp'], { cwd: join(setupDir, 'gate'), encoding: 'utf8' }).trim()
    : existsSync(built) ? readFileSync(built, 'utf8').trim() : null;
  assert.ok(line, 'need `lake` on PATH or setup/gate/.lake/build/connect-src.txt');
  writeFileSync(join(gateDir, 'connect-src.txt'), line + '\n');
});

const buildTo = (name, extra) => {
  const out = join(work, name);
  const r = spawnSync('node', [join(setupDir, 'build.mjs'), '--gate-dir', gateDir, '--commit', 'a'.repeat(40), '--out', out, ...extra], { encoding: 'utf8' });
  assert.equal(r.status, 0, r.stderr);
  return readFileSync(out, 'utf8');
};

const RELEASE = ['--release', 'v1.2.3', '--setup-sha256', 'a'.repeat(64), '--setup-url', 'https://example.org/setup.sh'];

const TOKEN_FIELD = ['GitHub token', 'prerelease-fetch-token', 'SUSLIK_FETCH_TOKEN', 'fetchToken'];

test('release build has no github token field', () => {
  const html = buildTo('release.html', RELEASE);
  for (const s of TOKEN_FIELD) assert.ok(!html.includes(s), s);
  // and a pre-release build of the same sources has it, so the absence above is the flag's doing
  const pre = buildTo('pre.html', ['--release', 'v1.2.3-setup.1', ...RELEASE.slice(2), '--prerelease']);
  for (const s of TOKEN_FIELD) assert.ok(pre.includes(s), s);
});

// setup-e2e tags its pre-releases v<version>-e2e.<run id>-<attempt>: a hyphen inside the suffix is a valid
// pre-release identifier (semver, and setup/src/linux.js), so such a page builds.
test('a pre-release suffix may hold a hyphen, as the e2e run tags have', () => {
  const pre = buildTo('e2e.html', ['--release', 'v1.2.3-e2e.46106328349-1', ...RELEASE.slice(2), '--prerelease']);
  for (const s of TOKEN_FIELD) assert.ok(pre.includes(s), s);
});

// The field can only ever reach a pre-release: a full release version, or no release, with --prerelease fails the build.
test('--prerelease is refused for a full release and for a build with no release', () => {
  for (const extra of [[...RELEASE, '--prerelease'], ['--release', 'v1.2.3+build.5', ...RELEASE.slice(2), '--prerelease'], ['--prerelease']]) {
    const out = join(work, 'refused.html');
    rmSync(out, { force: true });
    const r = spawnSync('node', [join(setupDir, 'build.mjs'), '--gate-dir', gateDir, '--commit', 'a'.repeat(40), '--out', out, ...extra], { encoding: 'utf8' });
    assert.equal(r.status, 1, extra.join(' '));
    assert.match(r.stderr, /--prerelease needs a pre-release version/);
    assert.ok(!existsSync(out), 'nothing is written');
  }
});

// A release page that imports every release module (as main.js will) still has no token path.
test('a release bundle of all release modules has no token path; a pre-release one has it', () => {
  const entry = join(setupDir, 'src', `zz-bundle-${process.pid}.js`);
  writeFileSync(entry, [
    "import { aiModel } from './ai.js';", "import { answerEvents } from './answers.js';",
    "import { linuxCardModel } from './linux.js';", "import { macModel } from './mac.js';", "import { anchor } from './links.js';",
    `export function zzBundle${process.pid}() { return [aiModel, answerEvents, linuxCardModel, macModel, anchor]; }`,
  ].join('\n'));
  try {
    const release = bundle(entry);
    assert.ok(release.includes('function linuxCommand'));
    for (const s of ['SUSLIK_FETCH_TOKEN', 'GitHub token', 'fetchToken', 'prerelease-fetch', 'Authorization']) assert.ok(!release.includes(s), s);
    const pre = bundle(entry, { prerelease: true });
    for (const s of ['SUSLIK_FETCH_TOKEN', 'GitHub token', 'fetchToken']) assert.ok(pre.includes(s), s);
    writeFileSync(entry, "import { renderPrereleaseToken } from './prerelease.js';\nexport function zzBad() { return renderPrereleaseToken; }\n");
    assert.throws(() => bundle(entry), /prerelease-only/);
  } finally {
    rmSync(entry, { force: true });
  }
});

test('the pre-release field text lives only in src/prerelease.js', () => {
  const holders = readdirSync(join(setupDir, 'src')).filter((f) => f.endsWith('.js'))
    .filter((f) => /GitHub token|prerelease-fetch|FETCH_TOKEN|fetchToken/.test(readFileSync(join(setupDir, 'src', f), 'utf8')));
  assert.deepEqual(holders, ['prerelease.js']);
});
