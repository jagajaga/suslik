// SPDX-License-Identifier: AGPL-3.0-only
import test from 'node:test';
import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import {mkdtemp, rm, writeFile} from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import {prepareRef, buildPage, fetchReleasePage, parseSums, TOOL_ASSETS} from '../lib/release.mjs';

function recorder() {
  const calls = [];
  const exec = async (cmd, args, opts = {}) => {
    calls.push({cmd, args, opts, flat: [cmd, ...args].join(' ')});
    if (cmd === 'git') return 'abc123\n';
    if (cmd === 'gh' && args[0] === 'api') return 'https://api.github.com/repos/o/r/releases/assets/7\n';
    return '';
  };
  return {calls, exec};
}
const ref = (exec, env) => prepareRef({version: '0.1.0', runId: '55-1', repo: 'o/r', repoRoot: '/repo', outDir: '/out', exec, prerelease: true, sha256File: async () => 'b'.repeat(64), env});

// The ambient environment (GITHUB_SHA on CI) must not change what these tests see: env is injected.
test('prepareRef builds the assets, then publishes a pre-release named for the run', async () => {
  const {calls, exec} = recorder();
  const r = await ref(exec, {});
  assert.equal(r.tag, 'v0.1.0-e2e.55-1');
  assert.equal(r.setupSha256, 'b'.repeat(64));
  assert.equal(r.setupUrl, 'https://api.github.com/repos/o/r/releases/assets/7');
  const flat = calls.map((c) => c.flat);
  const git = flat.findIndex((c) => c === 'git rev-parse HEAD');
  const assets = flat.findIndex((c) => /scripts\/release-assets\.sh 0\.1\.0-e2e\.55-1 \/out$/.test(c));
  const create = flat.findIndex((c) => c.startsWith('gh release create v0.1.0-e2e.55-1'));
  assert.ok(git >= 0 && assets > git && create > assets, flat.join('\n'));
  assert.match(flat[create], /--prerelease/);
  assert.match(flat[create], /--target abc123/);
  assert.match(flat[create], /setup\.sh/);
  // the Telegram tools: built first, given to release-assets.sh, attached with the rest
  const tools = flat.findIndex((c) => c === '/repo/telegram-backup/tools/release-build.sh /out-telegram-tools');
  assert.ok(tools >= 0 && tools < assets, flat.join('\n'));
  assert.equal(calls[assets].opts.env.TELEGRAM_TOOLS, '/out-telegram-tools');
  for (const n of TOOL_ASSETS) assert.ok(flat[create].includes(` /out/${n}`), n);
  assert.equal(TOOL_ASSETS.length, 8);
});

test('prepareRef on CI targets GITHUB_SHA and asks git nothing', async () => {
  const {calls, exec} = recorder();
  await ref(exec, {GITHUB_SHA: 'f00dcafe'});
  const flat = calls.map((c) => c.flat);
  assert.equal(flat.filter((c) => c.startsWith('git ')).length, 0);
  assert.match(flat.find((c) => c.startsWith('gh release create')), /--target f00dcafe /);
});

test('children get a minimal environment: no E2E_ key, gh only its own token', async () => {
  const {calls, exec} = recorder();
  await ref(exec, {PATH: '/bin', HOME: '/h', GH_TOKEN: 'gh-fake', E2E_HCLOUD_TOKEN: 'hc-fake', E2E_ANTHROPIC_API_KEY: 'an-fake'});
  for (const c of calls) {
    assert.ok(c.opts.env, `${c.cmd} got the ambient environment`);
    assert.ok(!Object.keys(c.opts.env).some((k) => k.startsWith('E2E_')), c.flat);
    assert.equal(c.opts.env.PATH, '/bin');
    assert.equal('GH_TOKEN' in c.opts.env, c.cmd === 'gh', c.flat);
  }
  const assets = calls.find((c) => c.flat.includes('release-assets.sh'));
  assert.deepEqual(assets.opts.env, {PATH: '/bin', HOME: '/h', SETUP_PAGE_URL: 'https://jagajaga.me/suslik/setup', REPO: 'o/r', TELEGRAM_TOOLS: '/out-telegram-tools'});
});

test('prepareRef uses the public download URL when not private', async () => {
  const exec = async () => '';
  const r = await prepareRef({version: '0.1.0', runId: '1-1', repo: 'o/r', repoRoot: '/repo', outDir: '/out', exec, prerelease: false, sha256File: async () => 'c'.repeat(64), env: {}});
  assert.equal(r.setupUrl, 'https://github.com/o/r/releases/download/v0.1.0-e2e.1-1/setup.sh');
});

test('buildPage passes the contract flags, --prerelease only when asked', async () => {
  const calls = [];
  const exec = async (cmd, args) => calls.push([cmd, ...args].join(' '));
  await buildPage({exec, repoRoot: '/repo', tag: 'v1.0.0', setupSha256: 'd'.repeat(64), setupUrl: 'https://u/setup.sh', out: '/p/index.html', prerelease: true});
  await buildPage({exec, repoRoot: '/repo', tag: 'v1.0.0', setupSha256: 'd'.repeat(64), setupUrl: 'https://u/setup.sh', out: '/p/index.html', prerelease: false});
  assert.match(calls[0], /setup\/build\.mjs --release v1\.0\.0 --setup-sha256 d{64} --setup-url https:\/\/u\/setup\.sh --out \/p\/index\.html --prerelease$/);
  assert.doesNotMatch(calls[1], /--prerelease/);
});

// source=release: the release's own page, checked against its SHA256SUMS, never rebuilt.
const sha = (t) => createHash('sha256').update(t).digest('hex');
async function released(files, {sums} = {}) {
  const dir = await mkdtemp(path.join(os.tmpdir(), 'release-page-'));
  const calls = [];
  const exec = async (cmd, args, opts) => {
    calls.push({cmd, args, opts});
    for (const [name, body] of Object.entries(files)) await writeFile(path.join(dir, name), body);
    if (sums !== null) await writeFile(path.join(dir, 'SHA256SUMS'), sums ?? Object.entries(files).map(([n, b]) => `${sha(b)}  ${n}`).join('\n') + '\n');
    return '';
  };
  try {
    return {result: await fetchReleasePage({tag: 'v1.0.0-setup.1', repo: 'o/r', outDir: dir, exec, env: {PATH: '/bin', GH_TOKEN: 'gh-fake', E2E_HCLOUD_TOKEN: 'x'}}).catch((e) => e), calls};
  } finally {
    await rm(dir, {recursive: true, force: true});
  }
}
const SETUP = '#!/bin/sh\necho setup\n';
const PAGE = `<html>setup.sh ${sha(SETUP)}</html>`;

test('fetchReleasePage takes the release page whose bytes and setup.sh match SHA256SUMS', async () => {
  const {result, calls} = await released({'setup.sh': SETUP, 'suslik-setup.html': PAGE});
  assert.equal(result.setupSha256, sha(SETUP));
  assert.equal(path.basename(result.pageFile), 'suslik-setup.html');
  assert.deepEqual(calls[0].args.slice(0, 5), ['release', 'download', 'v1.0.0-setup.1', '--repo', 'o/r']);
  for (const n of ['SHA256SUMS', 'setup.sh', 'suslik-setup.html']) assert.ok(calls[0].args.join(' ').includes(`--pattern ${n}`), n);
  assert.deepEqual(Object.keys(calls[0].opts.env).sort(), ['GH_TOKEN', 'PATH']);
});

test('fetchReleasePage refuses a page or setup.sh that does not match, or is not listed', async () => {
  const good = `${sha(SETUP)}  setup.sh\n${sha(PAGE)}  suslik-setup.html\n`;
  assert.match((await released({'setup.sh': SETUP, 'suslik-setup.html': PAGE + ' '}, {sums: good})).result.message, /suslik-setup\.html does not match SHA256SUMS/);
  assert.match((await released({'setup.sh': SETUP + ' ', 'suslik-setup.html': PAGE}, {sums: good})).result.message, /setup\.sh does not match SHA256SUMS/);
  assert.match((await released({'setup.sh': SETUP}, {sums: `${sha(SETUP)}  setup.sh\n`})).result.message, /does not list suslik-setup\.html/);
  assert.match((await released({'setup.sh': SETUP, 'suslik-setup.html': PAGE}, {sums: null})).result.message, /has no SHA256SUMS/);
  assert.match((await released({'setup.sh': SETUP}, {sums: good})).result.message, /has no suslik-setup\.html/);
});

test('fetchReleasePage refuses a page that does not carry its setup.sh hash', async () => {
  const {result} = await released({'setup.sh': SETUP, 'suslik-setup.html': '<html>other</html>'});
  assert.match(result.message, /does not carry the SHA-256 of its setup\.sh/);
});

test('parseSums reads sha256sum output and refuses anything else', () => {
  assert.deepEqual([...parseSums(`${'a'.repeat(64)}  x.tar.gz\n${'b'.repeat(64)} *setup.sh\n`)], [['x.tar.gz', 'a'.repeat(64)], ['setup.sh', 'b'.repeat(64)]]);
  assert.throws(() => parseSums('nope  x\n'), /not "<sha256>  <name>"/);
  assert.throws(() => parseSums(`${'a'.repeat(64)}  ../x\n`), /not/);
  assert.throws(() => parseSums(`${'a'.repeat(64)}  x\n${'b'.repeat(64)}  x\n`), /twice/);
});
