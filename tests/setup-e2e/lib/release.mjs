// SPDX-License-Identifier: AGPL-3.0-only
// The setup bytes a run tests: for source=ref the assets built from this commit, published as a
// throwaway pre-release; for source=release the published ones. Plus building the page for them.
// `exec(cmd, args, {env}) -> stdout` is injectable. Every child gets a minimal environment
// (lib/env.mjs): `gh` its token, nothing else any E2E_ key.
import {execFile} from 'node:child_process';
import {createHash} from 'node:crypto';
import {readFile} from 'node:fs/promises';
import path from 'node:path';
import {promisify} from 'node:util';
import {dropRef} from './cleanup.mjs';
import {baseEnv, ghEnv} from './env.mjs';

export {dropRef};

const run = promisify(execFile);
export const defaultExec = async (cmd, args, opts = {}) => (await run(cmd, args, {maxBuffer: 64 << 20, env: baseEnv(), ...opts})).stdout;
const defaultSha256 = async (file) => createHash('sha256').update(await readFile(file)).digest('hex');

export const publicSetupUrl = (repo, tag) => `https://github.com/${repo}/releases/download/${tag}/setup.sh`;

// While the repositories are private only the API asset URL works (with the fetch token).
async function setupUrlFor({exec, repo, tag, prerelease, env}) {
  if (!prerelease) return publicSetupUrl(repo, tag);
  const url = (await exec('gh', ['api', `repos/${repo}/releases/tags/${tag}`, '--jq', '.assets[] | select(.name == "setup.sh") | .url'], {env: ghEnv(env)})).trim();
  if (!url) throw new Error(`release ${tag} has no setup.sh asset`);
  return url;
}

export async function prepareRef({version, runId, repo, repoRoot, outDir, exec = defaultExec, prerelease, sha256File = defaultSha256, env = process.env}) {
  const full = `${version}-e2e.${runId}`;
  const tag = `v${full}`;
  const target = env.GITHUB_SHA || (await exec('git', ['rev-parse', 'HEAD'], {cwd: repoRoot, env: baseEnv(env)})).trim();
  await exec(path.join(repoRoot, 'scripts/release-assets.sh'), [full, outDir], {env: baseEnv(env, {SETUP_PAGE_ORIGIN: 'https://jagajaga.github.io', REPO: repo})});
  await exec('gh', ['release', 'create', tag, '--repo', repo, '--prerelease', '--title', tag, '--notes', 'setup-e2e throwaway', '--target', target,
    path.join(outDir, `suslik-${full}.tar.gz`), path.join(outDir, 'setup.sh'), path.join(outDir, 'SHA256SUMS')], {env: ghEnv(env)});
  return {tag, setupSha256: await sha256File(path.join(outDir, 'setup.sh')), setupUrl: await setupUrlFor({exec, repo, tag, prerelease, env})};
}

// source=release: the published setup.sh, hashed here.
export async function describeRelease({tag, repo, outDir, exec = defaultExec, prerelease, sha256File = defaultSha256, env = process.env}) {
  await exec('gh', ['release', 'download', tag, '--repo', repo, '--pattern', 'setup.sh', '--dir', outDir, '--clobber'], {env: ghEnv(env)});
  return {tag, setupSha256: await sha256File(path.join(outDir, 'setup.sh')), setupUrl: await setupUrlFor({exec, repo, tag, prerelease, env})};
}

export async function buildPage({exec = defaultExec, repoRoot, tag, setupSha256, setupUrl, out, prerelease, env = process.env}) {
  const args = ['setup/build.mjs', '--release', tag, '--setup-sha256', setupSha256, '--setup-url', setupUrl, '--out', out];
  if (prerelease) args.push('--prerelease');
  await exec('node', args, {cwd: repoRoot, env: baseEnv(env)});
}
