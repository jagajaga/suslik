// SPDX-License-Identifier: AGPL-3.0-only
import test from 'node:test';
import assert from 'node:assert/strict';
import {prepareRef, buildPage} from '../lib/release.mjs';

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
  assert.deepEqual(assets.opts.env, {PATH: '/bin', HOME: '/h', SETUP_PAGE_ORIGIN: 'https://jagajaga.github.io', REPO: 'o/r'});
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
