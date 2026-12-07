// SPDX-License-Identifier: AGPL-3.0-only
// node bin/smoke-live.mjs --tag vX [--url https://jagajaga.me/suslik/setup] [--repo jagajaga/suslik]
//
// Release day, step 7 (the maintainers' private release-day runbook): static checks of the live setup page, everything
// fetched as a stranger (no token). Exit 0 only when:
//   - the served page (default: the official one, PAGE_URL) is byte for byte the release's
//     suslik-setup.html (the server copies the release asset after checking it, never a rebuild), and SHA256SUMS of the release lists it and setup.sh with their true hashes;
//   - the page is a release build of this tag, and its stamp shows the commit the tag points at;
//   - it has a Content-Security-Policy <meta> whose connect-src is exactly contract §6's list;
//   - the setup.sh it names is the release's own download URL, and the hash it shows is setup.sh's;
//   - setup.sh lets exactly this page's origin read a new server's status (its SETUP_PAGE_ORIGIN): a
//     page served anywhere else could not follow the install;
//   - loaded in headless Chromium, the page makes no request off its own origin.
// Exit 1 on a failed check, 2 on bad usage. --download-base, --api-url and --no-browser exist for the
// tests (tests/setup-e2e/unit/smoke-live.test.mjs).
import {createHash} from 'node:crypto';
import {fileURLToPath} from 'node:url';

export const CONNECT_SRC = 'connect-src https://api.hetzner.cloud https://api.hetzner.com https://api.digitalocean.com https://*.sslip.io https://*.nip.io';
const PAGE = 'suslik-setup.html';
/** The official setup page: the owner's server serves the release's own suslik-setup.html here. */
export const PAGE_URL = 'https://jagajaga.me/suslik/setup';

const sha256 = (buf) => createHash('sha256').update(buf).digest('hex');

async function get(url, fetchImpl) {
  // a stranger's request: no Authorization, no cookie
  const r = await fetchImpl(url, {headers: {'user-agent': 'suslik-smoke-live'}, redirect: 'follow'});
  if (!r.ok) throw new Error(`${url}: HTTP ${r.status}`);
  return Buffer.from(await r.arrayBuffer());
}

export function parseSums(text) {
  const sums = new Map();
  for (const line of text.split('\n')) {
    if (!line.trim()) continue;
    const m = /^([0-9a-f]{64}) [ *]([^\s/]+)$/.exec(line.trimEnd());
    if (!m) throw new Error(`SHA256SUMS has a line that is not "<sha256>  <name>": ${line.slice(0, 80)}`);
    sums.set(m[2], m[1]);
  }
  return sums;
}

function attr(tag, name) {
  const m = new RegExp(`\\b${name}\\s*=\\s*("([^"]*)"|'([^']*)')`, 'i').exec(tag);
  return m ? (m[2] ?? m[3]) : null;
}

export function pageFacts(html) {
  const metas = [...html.matchAll(/<meta\b[^>]*>/gi)].map((m) => m[0])
    .filter((t) => (attr(t, 'http-equiv') ?? '').toLowerCase() === 'content-security-policy');
  const csp = metas.length === 1 ? attr(metas[0], 'content') : null;
  const info = /<script type="application\/json" id="build-info">([^<]*)<\/script>/.exec(html);
  const stamp = /<footer class="stamp">Built from <a href="https:\/\/github\.com\/jagajaga\/suslik\/tree\/([0-9a-f]{40})">/.exec(html);
  return {cspMetas: metas.length, csp, info: info ? JSON.parse(info[1]) : null, stampCommit: stamp ? stamp[1] : null};
}

// Every request the page makes when a browser loads it, by URL.
export async function browserRequests(url) {
  const {chromium} = await import('@playwright/test');
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage();
    const seen = [];
    page.on('request', (req) => seen.push(req.url()));
    await page.goto(url, {waitUntil: 'networkidle'});
    await page.waitForTimeout(1000);
    return seen;
  } finally {
    await browser.close();
  }
}

export async function smoke({url, tag, repo = 'jagajaga/suslik', downloadBase = 'https://github.com', apiUrl = 'https://api.github.com',
  fetchImpl = fetch, loadRequests = browserRequests}) {
  const results = [];
  const check = (name, ok, detail) => results.push({name, ok: Boolean(ok), detail});
  const dl = (name) => `${downloadBase}/${repo}/releases/download/${tag}/${name}`;
  let served, page, setup, sums;
  try {
    [served, page, setup, sums] = await Promise.all([get(url, fetchImpl), get(dl(PAGE), fetchImpl), get(dl('setup.sh'), fetchImpl),
      get(dl('SHA256SUMS'), fetchImpl).then((b) => parseSums(b.toString('utf8')))]);
  } catch (e) {
    check('download', false, `${e.message} (anonymously)`);
    return results;
  }
  check('download', true, `the page, ${PAGE}, setup.sh and SHA256SUMS, without a token`);
  check('served page is the release page', sha256(served) === sha256(page), `served ${sha256(served).slice(0, 12)}, release ${sha256(page).slice(0, 12)}`);
  check('SHA256SUMS', sums.get(PAGE) === sha256(page) && sums.get('setup.sh') === sha256(setup),
    `${PAGE} ${sums.get(PAGE) === sha256(page) ? 'matches' : 'differs'}, setup.sh ${sums.get('setup.sh') === sha256(setup) ? 'matches' : 'differs'}`);

  const facts = pageFacts(served.toString('utf8'));
  const info = facts.info ?? {};
  check('release build', info.release === tag && info.prerelease === false && info.dirty === false,
    `release ${info.release}, prerelease ${info.prerelease}, dirty ${info.dirty}`);
  let tagCommit = null;
  try {
    tagCommit = JSON.parse((await get(`${apiUrl}/repos/${repo}/commits/${tag}`, fetchImpl)).toString('utf8')).sha;
  } catch (e) {
    check('commit', false, e.message);
  }
  if (tagCommit) {
    check('commit', facts.stampCommit === tagCommit && info.commit === tagCommit,
      `tag ${tagCommit.slice(0, 12)}, stamp ${String(facts.stampCommit).slice(0, 12)}, build info ${String(info.commit).slice(0, 12)}`);
  }
  const directives = (facts.csp ?? '').split(';').map((d) => d.trim()).filter((d) => d.startsWith('connect-src'));
  check('csp', facts.cspMetas === 1 && directives.length === 1 && directives[0] === CONNECT_SRC,
    facts.cspMetas !== 1 ? `${facts.cspMetas} CSP <meta> tags` : `connect-src: ${directives.join(' | ') || 'none'}`);
  check('setup.sh', info.setupUrl === `https://github.com/${repo}/releases/download/${tag}/setup.sh` && info.setupSha256 === sha256(setup),
    `url ${info.setupUrl}, hash ${info.setupSha256 === sha256(setup) ? 'is' : 'is not'} setup.sh's`);
  const baked = /^SETUP_PAGE_ORIGIN='([^']*)'$/m.exec(setup.toString('utf8'))?.[1] ?? null;
  check('page origin', baked === new URL(url).origin, `setup.sh lets ${baked ?? 'no origin'} read the status, the page is on ${new URL(url).origin}`);

  if (loadRequests) {
    try {
      const origin = new URL(url).origin;
      const off = [...new Set((await loadRequests(url)).filter((u) => !u.startsWith('data:') && new URL(u).origin !== origin)
        .map((u) => new URL(u).host))];
      check('requests', off.length === 0, off.length ? `off ${origin}: ${off.join(', ')}` : `none off ${origin}`);
    } catch (e) {
      check('requests', false, `the browser: ${e.message}`);
    }
  }
  return results;
}

function parseArgs(argv) {
  const o = {};
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === '--no-browser') o.noBrowser = true;
    else if (['--url', '--tag', '--repo', '--download-base', '--api-url'].includes(a) && i + 1 < argv.length) o[a.slice(2)] = argv[++i];
    else throw new Error(`unknown or incomplete argument: ${a}`);
  }
  if (!o.tag) throw new Error('--tag is required');
  o.url ??= PAGE_URL;
  return o;
}

async function main(argv) {
  let o;
  try {
    o = parseArgs(argv);
  } catch (e) {
    console.error(`smoke-live: ${e.message}`);
    return 2;
  }
  const results = await smoke({url: o.url, tag: o.tag, repo: o.repo, downloadBase: o['download-base'], apiUrl: o['api-url'],
    loadRequests: o.noBrowser ? null : browserRequests});
  for (const r of results) console.log(`${r.ok ? 'PASS' : 'FAIL'} ${r.name}: ${r.detail}`);
  const failed = results.filter((r) => !r.ok).length;
  console.log(`smoke-live: ${failed ? `${failed} checks FAILED` : 'all checks pass'}`);
  return failed ? 1 : 0;
}

if (process.argv[1] === fileURLToPath(import.meta.url)) process.exit(await main(process.argv.slice(2)));
