// SPDX-License-Identifier: AGPL-3.0-only
// The setup bytes a run tests: for source=ref the assets built from this commit, published as a
// throwaway pre-release, with the page built here for them; for source=release the release's own page.
// `exec(cmd, args, {env}) -> stdout` is injectable. Every child gets a minimal environment
// (lib/env.mjs): `gh` its token, nothing else any E2E_ key.
import {execFile} from 'node:child_process';
import {createHash} from 'node:crypto';
import {readFile} from 'node:fs/promises';
import path from 'node:path';
import {promisify} from 'node:util';
import {PAGE_URL} from './page.mjs';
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

// The Telegram backup's prebuilt Go tools, as release-draft.yml ships them (contract §6): without them a 4 GB
// server compiles them, which holds about 3 GB of memory, and the Telegram sign-in has no image.
export const TOOL_ASSETS = ['amd64', 'arm64'].flatMap((a) => ['getmedia', 'getcontacts', 'getchatmembers', 'tdl'].map((t) => `${t}-linux-${a}`));

export async function prepareRef({version, runId, repo, repoRoot, outDir, exec = defaultExec, prerelease, sha256File = defaultSha256, env = process.env}) {
  const full = `${version}-e2e.${runId}`;
  const tag = `v${full}`;
  const target = env.GITHUB_SHA || (await exec('git', ['rev-parse', 'HEAD'], {cwd: repoRoot, env: baseEnv(env)})).trim();
  const tools = `${outDir}-telegram-tools`;
  await exec(path.join(repoRoot, 'telegram-backup/tools/release-build.sh'), [tools], {env: baseEnv(env)});
  await exec(path.join(repoRoot, 'scripts/release-assets.sh'), [full, outDir],
    {env: baseEnv(env, {SETUP_PAGE_URL: PAGE_URL, REPO: repo, TELEGRAM_TOOLS: tools})});
  await exec('gh', ['release', 'create', tag, '--repo', repo, '--prerelease', '--title', tag, '--notes', 'setup-e2e throwaway', '--target', target,
    path.join(outDir, `suslik-${full}.tar.gz`), path.join(outDir, 'setup.sh'), path.join(outDir, 'SHA256SUMS'),
    ...TOOL_ASSETS.map((n) => path.join(outDir, n))], {env: ghEnv(env)});
  return {tag, setupSha256: await sha256File(path.join(outDir, 'setup.sh')), setupUrl: await setupUrlFor({exec, repo, tag, prerelease, env})};
}

// source=release: the release's own page, exactly the bytes users get, never rebuilt. The page,
// setup.sh and SHA256SUMS are downloaded and each file is checked against SHA256SUMS; the page must
// carry the hash of that setup.sh (the one it tells a server to run).
export const RELEASE_PAGE = 'suslik-setup.html';

export function parseSums(text) {
  const sums = new Map();
  for (const line of text.split('\n')) {
    if (!line.trim()) continue;
    const m = /^([0-9a-f]{64}) [ *]([^\s/]+)$/.exec(line.trimEnd());
    if (!m) throw new Error(`SHA256SUMS has a line that is not "<sha256>  <name>": ${line.slice(0, 80)}`);
    if (sums.has(m[2])) throw new Error(`SHA256SUMS lists ${m[2]} twice`);
    sums.set(m[2], m[1]);
  }
  return sums;
}

export async function fetchReleasePage({tag, repo, outDir, exec = defaultExec, sha256File = defaultSha256, env = process.env}) {
  const names = ['SHA256SUMS', 'setup.sh', RELEASE_PAGE];
  await exec('gh', ['release', 'download', tag, '--repo', repo, ...names.flatMap((n) => ['--pattern', n]), '--dir', outDir, '--clobber'], {env: ghEnv(env)});
  let sums;
  try {
    sums = parseSums(await readFile(path.join(outDir, 'SHA256SUMS'), 'utf8'));
  } catch (e) {
    throw new Error(`release ${tag}: ${e.code === 'ENOENT' ? 'has no SHA256SUMS' : e.message}`);
  }
  const hashes = {};
  for (const name of names.slice(1)) {
    if (!sums.has(name)) throw new Error(`release ${tag}: SHA256SUMS does not list ${name}`);
    let actual;
    try {
      actual = await sha256File(path.join(outDir, name));
    } catch (e) {
      throw new Error(`release ${tag}: ${e.code === 'ENOENT' ? `has no ${name}` : e.message}`);
    }
    if (actual !== sums.get(name)) throw new Error(`release ${tag}: ${name} does not match SHA256SUMS`);
    hashes[name] = actual;
  }
  const pageFile = path.join(outDir, RELEASE_PAGE);
  if (!(await readFile(pageFile, 'utf8')).includes(hashes['setup.sh'])) throw new Error(`release ${tag}: ${RELEASE_PAGE} does not carry the SHA-256 of its setup.sh`);
  return {tag, setupSha256: hashes['setup.sh'], pageFile};
}

export async function buildPage({exec = defaultExec, repoRoot, tag, setupSha256, setupUrl, out, prerelease, env = process.env}) {
  const args = ['setup/build.mjs', '--release', tag, '--setup-sha256', setupSha256, '--setup-url', setupUrl, '--out', out];
  if (prerelease) args.push('--prerelease');
  await exec('node', args, {cwd: repoRoot, env: baseEnv(env)});
}
