// SPDX-License-Identifier: AGPL-3.0-only
// The real end-to-end run of the setup page (what .github/workflows/setup-e2e.yml calls):
//   node bin/run.mjs --scenarios cloud,linux,cloud-failure --source ref|release [--release-tag vX]
//        [--page-dir DIR | --page-url URL] [--dry] [--summary FILE]
// --dry runs all of it against the fakes (fixtures/), with no network, no gh and no build; with
// --page-dir, against a page built elsewhere (a pre-release or a release build).
// Scenarios: cloud, linux and cloud-failure by default; linux-key-refused only when named (one more
// machine: the Linux path with a key the provider refuses, then "Change answers" and the run's own key).
// Env: E2E_HCLOUD_TOKEN, E2E_AI_PROVIDER (openai, the default, or anthropic), E2E_OPENAI_API_KEY or
// E2E_ANTHROPIC_API_KEY (only the chosen provider's is required), E2E_FETCH_TOKEN, E2E_RUN_ID,
// E2E_COST_CAP_EUR (0.50), E2E_HCLOUD_LOCATION (unset: one of ROTATION, by day), E2E_TIMEOUT_MIN (60),
// E2E_LINUX_MIN_GB (4), E2E_BROWSER_WS (a real run: ws://127.0.0.1:PORT/ of the Playwright server in
// the container that runs Chromium) and E2E_BROWSER_WS_FILE (the file holding its secret path; never
// printed), lib/browser.mjs; a dry run without it launches Chromium here);
// empty counts as unset.
// Exit 0 only if every scenario passed and nothing is left in the test project; 2 on bad usage.
// Everything printed goes through Secrets.redact; summary.json holds statuses, check names and
// timings, never a value. It is written on every exit after the arguments parse: a run that stops
// early (missing files or environment, preflight, building the assets, a signal) names the phase
// in `aborted`, and the scenarios it never finished are `not-run` or `interrupted`. No trace or video
// of the browser is ever made; screenshots only through lib/shots.mjs, every secret blacked out, into
// E2E_SHOTS_DIR (a dry run: a temporary directory; a real run without it takes none).
import {createHash} from 'node:crypto';
import {execFile} from 'node:child_process';
import {appendFile, copyFile, mkdir, mkdtemp, readFile, rm, writeFile} from 'node:fs/promises';
import {existsSync} from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {promisify} from 'node:util';
import {fileURLToPath} from 'node:url';
import {createClient, assertTestProject, HcloudError} from '../lib/hcloud.mjs';
import {worstCaseEur, enforceCap} from '../lib/cost.mjs';
import {cleanup, RUN_LABEL} from '../lib/cleanup.mjs';
import {Secrets} from '../lib/redact.mjs';
import * as checks from '../lib/checks.mjs';
import * as connect from '../lib/connect.mjs';
import {openPage, driveCloud, driveLinux, deleteFromFailure, startAgain, changeAnswers, awaitOutcome, readDone} from '../lib/page.mjs';
import {createVm, diagnose, runSetupCommand, sampleVm, ssh, timings, waitForSsh} from '../lib/linux-vm.mjs';
import {prepareRef, fetchReleasePage, buildPage, dropRef, defaultExec} from '../lib/release.mjs';
import {BROWSER_WS, BROWSER_WS_FILE, browserEndpoint, startBrowser} from '../lib/browser.mjs';
import {baseEnv, ghEnv} from '../lib/env.mjs';
import {createShots, ShotLeak} from '../lib/shots.mjs';
import {probeServer} from '../lib/probe.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const DEFAULT_ROOT = path.resolve(HERE, '../../..');
const FAKE_PAGE_DIR = path.resolve(HERE, '../fixtures/fake-page');
// The default; OPT_IN scenarios run only when --scenarios names them (each costs one more machine).
export const ALL = ['cloud', 'linux', 'cloud-failure'];
export const OPT_IN = ['linux-key-refused'];
const KNOWN = [...ALL, ...OPT_IN];

// Where the run's three servers live, one location a day in turn. Hetzner hands a project the
// addresses it just released again, and Let's Encrypt issues at most 5 certificates a week for one
// name (<ip>.sslip.io, <ip>.nip.io): runs in one place used those up (run 45556350888, "too many
// certificates (5) already issued for this exact set of identifiers"). A day in each of three
// places keeps an address at about two setups a week. Since then every install's name carries its
// own prefix (<prefix>-<ip>.sslip.io, run 45667015926), so a reused address no longer shares a name.
export const ROTATION = ['fsn1', 'hel1', 'nbg1'];
export const rotatingLocation = (nowMs) => ROTATION[Math.floor(nowMs / 86_400_000) % ROTATION.length];
// Well formed (the page checks the shape: sk-ant- and 20 more), so only Anthropic can refuse it.
const INVALID_ANTHROPIC_KEY = 'sk-ant-e2e-invalid-key-000000000000000000000000';

// E2E_AI_PROVIDER: the assistant's chat provider on the servers the run sets up, as the Mac e2e picks
// it (suslik-mac LocalSetupCheck.swift). The page's AI choice, the answer it fills in and the secret
// that holds its key. OpenAI is only the chat provider (and so the graph's extraction model,
// scripts/installer.py graph_defaults); the graph's embedder is voyage-4-nano either way.
export const AI_PROVIDERS = {
  openai: {choice: 'openai-key', variable: 'E2E_OPENAI_API_KEY', field: 'openaiKey'},
  anthropic: {choice: 'anthropic-key', variable: 'E2E_ANTHROPIC_API_KEY', field: 'anthropicKey'},
};
export const DEFAULT_AI_PROVIDER = 'openai';
// E2E_AI_PROVIDER's provider name, the default when unset or blank; null for any other value.
export function aiProviderName(value) {
  const v = String(value ?? '').trim().toLowerCase();
  const name = v || DEFAULT_AI_PROVIDER;
  return Object.hasOwn(AI_PROVIDERS, name) ? name : null;
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

class Usage extends Error {}
export class ScenarioFailed extends Error {
  constructor(check, detail) {
    super(`${check}: ${detail}`);
    this.name = 'ScenarioFailed';
    this.check = check;
  }
}

function parseArgs(argv) {
  const o = {scenarios: ALL, source: null, releaseTag: null, pageDir: null, pageUrl: null, dry: false, summary: 'summary.json'};
  const val = (i) => {
    if (i + 1 >= argv.length) throw new Usage(`${argv[i]} needs a value`);
    return argv[i + 1];
  };
  for (let i = 0; i < argv.length; i++) {
    switch (argv[i]) {
      case '--dry': o.dry = true; break;
      case '--scenarios': o.scenarios = val(i++).split(',').map((s) => s.trim()).filter(Boolean); break;
      case '--source': o.source = val(i++); break;
      case '--release-tag': o.releaseTag = val(i++); break;
      case '--page-dir': o.pageDir = val(i++); break;
      case '--page-url': o.pageUrl = val(i++); break;
      case '--summary': o.summary = val(i++); break;
      default: throw new Usage(`unknown argument: ${argv[i]}`);
    }
  }
  if (!o.scenarios.length || o.scenarios.some((s) => !KNOWN.includes(s))) throw new Usage(`--scenarios takes a subset of ${KNOWN.join(',')}`);
  if (!['ref', 'release'].includes(o.source)) throw new Usage('--source ref|release is required');
  if (o.pageDir && o.pageUrl) throw new Usage('--page-dir and --page-url are exclusive');
  if (o.pageUrl && o.source === 'ref') throw new Usage('the deployed page cannot carry this commit: --page-url needs --source release');
  return o;
}

// ---------------------------------------------------------------- preflight

// Before anything is created: the project must be the test project, and the worst case the run
// could cost (a server per scenario, three at least, the whole timeout plus an hour of slack) must
// fit the cap.
async function preflight({client, location, timeoutMin, capEur, linuxMinGb = 4, servers = 3}) {
  await assertTestProject(client);
  const types = await client.listAll('/server_types', 'server_types');
  const gross = (t) => Number(t.prices?.find((p) => p.location === location)?.price_hourly?.gross);
  // The Linux VM runs on the cheapest current x86 type with E2E_LINUX_MIN_GB (4) of memory or more.
  const current = (t) => !t.deprecated && !t.deprecation;
  // A price at a location does not mean the type can be ordered there: the type's own `locations`
  // say where it can (an entry with a deprecation is going away). Run 45526495556 picked a type nbg1
  // priced but refused ("unsupported location for server type").
  const orderable = (t) => !Array.isArray(t.locations) || t.locations.some((l) => l.name === location && !l.deprecation && l.available !== false);
  // 4 GB, the page's recommended (and preselected) size: two 2 GB VMs (cpx12) stopped answering
  // during the assistant step, ssh included (runs 45533359144 and 45540036931).
  const usable = types.filter((t) => current(t) && orderable(t) && t.architecture === 'x86' && t.memory >= linuxMinGb && Number.isFinite(gross(t))).sort((a, b) => gross(a) - gross(b));
  if (!usable.length) throw new Error(`no current x86 server type with ${linuxMinGb} GB or more is offered at ${location}`);
  const {pricing} = await client.get('/pricing');
  const ipv4 = Number(pricing?.primary_ips?.find((p) => p.type === 'ipv4')?.prices?.find((p) => p.location === location)?.price_hourly?.gross);
  const hours = Math.ceil(timeoutMin / 60) + 1;
  const estimate = (serverType) => worstCaseEur({serverType, location, ipv4HourlyEur: ipv4, servers: Math.max(3, servers), hours});
  const refType = usable[0];
  enforceCap(estimate(refType), capEur);
  return {types, refType, estimate: (t) => enforceCap(estimate(t), capEur)};
}

// ---------------------------------------------------------------- scenario pieces

const tid = (page, id) => page.getByTestId(id);
const hostOf = (url) => new URL(url).hostname;
const dashed = (ip) => ip.replaceAll('.', '-');

// A server's name: <prefix>-<a-b-c-d>.sslip.io or the nip.io twin, the prefix the install's own.
const SERVER_NAME = /^([a-z0-9]{4,16})-(\d+-\d+-\d+-\d+)\.(sslip|nip)\.io$/;

// The page shows the server's IP address (or, the fake page, its URL); it reaches the server as
// https://<prefix>-<a-b-c-d>.sslip.io (or the nip.io twin). `host` is that name as the run learnt it:
// the host of the page's own status requests (cloud: the prefix came with the cloud-init), or of the
// address setup.sh printed (Linux). It must carry a prefix and name the address on screen.
export function addressFrom(text, host) {
  const url = text.match(/https:\/\/\S+/);
  const shown = url ? new URL(url[0].replace(/[.,;]+$/, '')).hostname : text.match(/^(\d{1,3}(?:\.\d{1,3}){3})$/)?.[1];
  if (!shown) throw new ScenarioFailed('server-address', 'the page shows no address for the new server');
  const m = SERVER_NAME.exec(host ?? '');
  if (!m) throw new ScenarioFailed('server-name', `the server is reached as ${host ?? 'nothing'}, not as <prefix>-<ip>.sslip.io`);
  const shownDashed = SERVER_NAME.exec(shown)?.[2] ?? dashed(shown);
  if (shownDashed !== m[2]) throw new ScenarioFailed('server-address', 'the page shows another address than the one it reaches');
  return `https://${m[1]}-${m[2]}.sslip.io`;
}

// The host the page's first status request went to (the server's name, prefix included).
function capturePolledHost(context) {
  return new Promise((resolve) => {
    context.on('request', (req) => {
      if (req.headers()['x-setup-code'] && new URL(req.url()).pathname === '/setup/status') resolve(new URL(req.url()).hostname);
    });
  });
}

// The setup code travels in a header of the page's own status requests: that is where a cloud run
// learns it, without the page having to show it.
function captureSetupCode(context, secrets) {
  return new Promise((resolve) => {
    context.on('request', (req) => {
      const c = req.headers()['x-setup-code'];
      if (c) {
        secrets.add('setup-code', c);
        resolve(c);
      }
    });
  });
}

function within(promise, ms, what) {
  let timer;
  const late = new Promise((_, reject) => { timer = setTimeout(() => reject(new ScenarioFailed(what, `not available within ${ms} ms`)), ms); });
  return Promise.race([promise, late]).finally(() => clearTimeout(timer));
}

async function certificateDoneOrFinished(page, timeoutMs, pollMs) {
  const start = Date.now();
  for (;;) {
    const state = await page.locator('[data-testid="progress-step-certificate"]').evaluateAll((els) => els[0]?.getAttribute('data-state') ?? null);
    if (state === 'done' || (await tid(page, 'done').isVisible()) || (await tid(page, 'failure').isVisible())) return;
    if (Date.now() - start > timeoutMs) throw new ScenarioFailed('certificate-step', 'the certificate step did not finish in time');
    await sleep(pollMs);
  }
}

// The one "More features" key a scenario gives (SERPAPI_KEY, a synthetic value: the page checks it by its shape only,
// and nothing asks SerpApi during setup, so no real key is needed; a key the page checks live with its service, as it
// does Fireflies' since it asks for it, would be refused there): it went to the new server and nowhere else but its
// own service's check, in any form (never to Hetzner inside the cloud-init), and the server has it: its result does
// not list it as off. `serverHosts`: the server's names.
export const KEY_CHECK_HOST = {ELEVENLABS_API_KEY: 'api.elevenlabs.io', DEEPSEEK_API_KEY: 'api.deepseek.com', FIREFLIES_API_KEY: 'api.fireflies.ai'};
export const EXTRA_KEY = 'SERPAPI_KEY';
export function assertExtraKeys(X, carriers, result, serverHosts) {
  for (const [name, value] of Object.entries(X.extraKeys ?? {})) {
    const hosts = [...(carriers?.get(value) ?? [])];
    if (!hosts.length) throw new ScenarioFailed('extra-key-sent', `${name} was never sent`);
    const elsewhere = hosts.filter((h) => !serverHosts.has(h) && h !== KEY_CHECK_HOST[name]);
    if (elsewhere.length) throw new ScenarioFailed('extra-key-destinations', `${name} went to ${elsewhere.join(', ')}`);
    if (!Array.isArray(result?.features_off)) throw new ScenarioFailed('extra-key-stored', 'the result has no features_off');
    if (result.features_off.includes(name)) throw new ScenarioFailed('extra-key-stored', `the server says ${name} is off`);
  }
}

// Linux: the VM's secrets.env holds the key exactly, mode 600, compared by SHA-256 (no value printed).
export async function assertExtraKeysOnVm(X, {ip, keyPath, sshFn = ssh}) {
  for (const [name, value] of Object.entries(X.extraKeys ?? {})) {
    const want = createHash('sha256').update(value).digest('hex');
    const {stdout} = await sshFn(ip, keyPath,
      `sudo stat -c %a /opt/suslik/secrets.env; sudo sed -n 's/^${name}=//p' /opt/suslik/secrets.env | tr -d '\\n' | sha256sum`);
    const [mode, sum] = String(stdout).trim().split(/\s+/);
    if (mode !== '600') throw new ScenarioFailed('extra-key-on-server', `secrets.env has mode ${mode}`);
    if (sum !== want) throw new ScenarioFailed('extra-key-on-server', `secrets.env does not hold the ${name} the page was given`);
  }
}

// Hosts the page contacts by design, besides the provider and the new server (the gate's connect-src): each key's own
// service, which checks it before it is used, and, on the Linux path, the relay the machine reports its address on.
export const KEY_CHECK_HOSTS = ['api.anthropic.com', 'api.openai.com', 'api.elevenlabs.io', 'api.deepseek.com', 'api.fireflies.ai'];
export const RELAY_HOST = 'ntfy.sh';

function assertDestinations(destinations, allowed, check = 'destinations') {
  for (const h of KEY_CHECK_HOSTS) allowed.add(h);
  const bad = [...destinations].filter((h) => !allowed.has(h));
  if (bad.length) throw new ScenarioFailed(check, `the browser contacted hosts outside the allowed set: ${bad.join(', ')}`);
}

// ---------------------------------------------------------------- screenshots

// A screenshot that would show a secret fails the scenario; any other trouble taking one is only
// logged (a screenshot is for people to look at, not a check of the product).
function shooter(X, name, log) {
  const shot = async (page, label) => {
    if (X.callsByPage?.has(page)) shot.lastPage = page; // the setup page, not the server's own pages
    try {
      await X.shots.take(page, name, label);
    } catch (e) {
      if (e instanceof ShotLeak) throw new ScenarioFailed('screenshot-mask', e.message);
      log(`screenshot ${label}: ${e?.name ?? 'Error'}: ${String(e?.message ?? e).split('\n')[0]}`);
    }
  };
  shot.lastPage = null;
  return shot;
}

// The server's own pairing page (the QR's link), in a context of its own: a GET shows it and pairs
// nothing (contract 5; the landing-page check has just read it the same way).
async function shotLanding(X, url, shot) {
  if (!X.shots.dir) return;
  const context = await X.browser.newContext({viewport: {width: 390, height: 844}, isMobile: true, hasTouch: true}); // the phone that scanned the QR
  try {
    const page = await context.newPage();
    await page.goto(url, {timeout: 60_000});
    await shot(page, 'pairing-landing');
  } catch (e) {
    X.out(`screenshot pairing-landing: ${e?.name ?? 'Error'}`);
  } finally {
    await context.close().catch(() => {});
  }
}

// `a=done b=running c=pending` -> `progress-b`: the step that is running (or the last one done).
const progressLabel = (states) => {
  const pairs = states.split(' ').map((p) => p.split('='));
  const at = pairs.find(([, st]) => st === 'running') ?? pairs.filter(([, st]) => st === 'done').at(-1) ?? pairs[0];
  return `progress-${String(at?.[0] ?? 'start').replace(/[^a-z0-9-]/gi, '')}-${String(at?.[1] ?? '').replace(/[^a-z0-9-]/gi, '')}`;
};

const hideAddress = (X, ip) => {
  if (typeof ip !== 'string') return;
  X.shots.hide(ip);
  X.shots.hide(dashed(ip));
};

// ---------------------------------------------------------------- the scenarios

// `X` is the run context built in main(): browser, client, secrets, log, answers, timeouts, dry fakes.
// `defaults` are a scenario's own fake-page options; the test's knobs override them.
async function openFor(X, server, defaults = {}) {
  const init = X.dry ? {pollMs: 50, ...defaults, ...X.knobs.pageInit} : undefined;
  const opts = X.dry
    ? {dir: X.pageDir ?? FAKE_PAGE_DIR, init, reroute: {'api.hetzner.cloud': X.dry.hetzner.url, '*.sslip.io': server.url, '*.nip.io': server.url}}
    : {dir: X.pageDir, liveUrl: X.pageUrl};
  const opened = await openPage(X.browser, {...opts, watch: Object.values(X.extraKeys ?? {})});
  (X.callsByPage ??= new WeakMap()).set(opened.page, opened.providerCalls);
  opened.getCode = () => within(opened.codeP, X.timeoutMs, 'setup-code');
  const hostP = capturePolledHost(opened.page.context());
  opened.getHost = () => within(hostP, X.timeoutMs, 'server-name');
  return opened;
}

// Label as soon as the create answer is seen, keeping the labels the page set; then hold the
// server to the price assumption the preflight made (2 GB or more, inside the cap).
async function labelCreated(X, created) {
  const {id} = await created;
  try {
    const {server} = await X.client.get(`/servers/${id}`);
    await X.client.put(`/servers/${id}`, {labels: {...(server.labels ?? {}), [RUN_LABEL]: X.runId}});
    const type = X.pre.types.find((t) => t.name === server.server_type?.name);
    if (type) X.out(`the page made a ${type.name} (${type.memory} GB, ${type.cores} vCPU ${type.cpu_type ?? ''}) at ${server.datacenter?.location?.name ?? '?'}`);
    if (!type) throw new ScenarioFailed('server-size', 'the page created a server of a type the project does not list');
    if (!(type.memory >= 2)) throw new ScenarioFailed('server-size', `the page's default size has ${type.memory} GB of RAM, expected 2 GB or more`);
    try {
      X.pre.estimate(type);
    } catch (e) {
      throw new ScenarioFailed('cost-cap', e.message);
    }
  } catch (e) {
    // It bills from now on, and a failed lookup or label leaves it unlabelled: it goes at once, not
    // when the run's cleanup would have found it.
    await X.client.del(`/servers/${id}`).catch(() => {});
    throw e instanceof ScenarioFailed ? e : new ScenarioFailed('label-server', `${e?.name ?? 'Error'}: ${e?.message ?? e}`);
  }
  return id;
}

// A failed size or cost check must stop the scenario now: the rejection of `labelled` wins the race,
// its resolution never does (the work being raced carries on).
function abortable(work, labelled) {
  work.catch(() => {});
  return Promise.race([work, labelled.then(() => new Promise(() => {}))]);
}

// The fake page says its setup code; the real page (a dry run with --page-dir) only sends it, so the
// fake server takes the first one it is sent.
async function fakeLearnsCode(page, server) {
  const said = await page.evaluate(() => window.__setupCode);
  if (said) {
    server.state.setupCode = said;
    return;
  }
  page.context().on('request', (req) => {
    const c = req.headers()['x-setup-code'];
    if (c && server.state.setupCode === 'pending') server.state.setupCode = c;
  });
}

async function startServerFake(X, {graph, failed, asksAnswers = false, lateKeys = false, misbehave = {}, refuseKeys = []}) {
  const {startFakeServer} = await import('../fixtures/fakes.mjs');
  const s = await startFakeServer({setupCode: 'pending', result: {graph}, misbehave, refuseKeys});
  s.state.failed = failed ?? null;
  // a Linux server asks the page for its answers (scripts/setup_boot.py); a cloud server has them in cloud-init
  if (asksAnswers) s.state.action = {kind: 'answers'};
  // a cloud server's answers (SETUP_KEYS="yes") are in cloud-init too: it asks only for the late keys round, which the
  // page answers once its services step is decided (a Linux server asks it after its answers: fixtures/fakes.mjs)
  else if (lateKeys) s.state.action = {kind: 'keys', late: true};
  X.closers.push(s.close);
  X.dry.servers.push(s); // for the harness's own tests (onDry): what the page answered it
  return s;
}

export function registerResult(secrets, result) {
  secrets.add('pair-code', result?.pair_code);
  secrets.add('owner-password', result?.owner?.password);
  secrets.add('owner-totp-uri', result?.owner?.totp_uri);
  let totpSecret = null;
  try {
    totpSecret = new URL(result?.owner?.totp_uri).searchParams.get('secret');
  } catch { /* no URI, nothing more to register */ }
  secrets.add('owner-totp-secret', totpSecret);
}

// The checks every finished setup must pass, in the order contract 5 needs: the landing page pairs
// once, so the result is read twice first and the status goes 410 only after the pairings.
async function finishedChecks(X, {page, statusResult, code, expectGraph, log, step, shot, connections = false}) {
  // The page's own done:true answer holds what the done screen shows: registered before anything
  // reads that screen, so even a driver error quoting the element is redacted.
  const shown = await step('status-result', () => within(statusResult, 30_000, 'status-result'));
  registerResult(X.secrets, shown?.result);
  const d = await step('read-done', () => readDone(page));
  const result = await step('result-rereadable', () => checks.resultRereadable(d.serverUrl, code, {secrets: X.secrets}));
  registerResult(X.secrets, result);
  X.shots.hide(hostOf(d.serverUrl));
  await shot(page, 'done');
  const qr = `${result.server_url}/pair?code=${result.pair_code}`;
  const appLink = `suslik://pair?server=${encodeURIComponent(result.server_url)}&code=${result.pair_code}`;
  if (d.serverUrl !== result.server_url) throw new ScenarioFailed('done-server-url', 'the done screen shows another server address than the result');
  if (d.qrText !== qr) throw new ScenarioFailed('done-qr', 'the QR does not encode <server_url>/pair?code=<pair_code>');
  if (d.pairLink !== appLink) throw new ScenarioFailed('done-pair-link', 'the Mac button is not the app link');
  if (d.graphOffShown !== (expectGraph !== 'on')) throw new ScenarioFailed('done-graph-off', `the graph-off notice is ${d.graphOffShown ? 'shown' : 'missing'}`);
  const o = {secrets: X.secrets};
  await step('landing-page', () => checks.landingPage(d.serverUrl, result.pair_code, o));
  await shotLanding(X, qr, shot);
  const tokens = await step('pair-devices', () => checks.pairDevices(d.serverUrl, result.pair_code, o));
  await step('status-gone', () => checks.statusGone(d.serverUrl, code, o));
  await step('graph-state', () => checks.graphState(d.serverUrl, tokens.android, expectGraph, o));
  await step('owner-login', () => checks.ownerLogin(d.serverUrl, result.owner, o));
  // Last: the one check that needs the AI provider, so a refused AI call leaves every other check run.
  const took = await step('bot-answers', () => checks.botAnswers(d.serverUrl, tokens.android, {...o, ...(X.dry ? {pollMs: 20} : {})}));
  log(`the bot's first answer took ${Math.round(took / 1000)} s`);
  // Settings ▸ Connections as the paired owner device (lib/connect.mjs): after the bot, since they switch modules and
  // restart services. The history imports are checked off before anything else and again at the end. Each runs even
  // when one before it failed, so one run proves or disproves them all (run 45757511009 stopped at connect-module and
  // said nothing of the Telegram sign-in); then the scenario fails, naming every check that did.
  if (connections) {
    const dev = connect.ownerDevice(d.serverUrl, tokens.android, result.owner);
    const co = {...o, log, ...(X.dry ? {pollMs: 20, applyTimeoutMs: 5000, switchTimeoutMs: 5000, loginTimeoutMs: 5000, importTimeoutMs: 5000, importPollMs: 20} : {})};
    // the Linux scenario runs the connector check only: it is the scenario whose server can be looked into over ssh
    // when a check fails (diagnose), which the connector's chain (sandbox, feeder, graph) needs
    await allChecks(step, log, connections === 'connector' ? [
      ['connector-custom', () => connect.connectorCustom(dev, co)],
    ] : [
      ['imports-off', () => connect.importsOff(dev, co)],
      ['connect-secret', () => connect.secretRoundTrip(dev, co)],
      // built from this commit, the server builds the meetings image at setup: it must offer them
      ['connect-module', () => connect.moduleToggle(dev, {...co, meetingsOffered: o.source === 'ref'})],
      ['connect-telegram', () => connect.telegramLogin(dev, co)],
      ['connector-custom', () => connect.connectorCustom(dev, co)],
      ['imports-still-off', () => connect.importsOff(dev, co)],
    ]);
  }
  log('all checks on the finished server passed');
  return {...d, result};
}

// Runs every [name, fn] as a step, each whatever the ones before it did, and logs each outcome on a line of its own;
// then throws one ScenarioFailed naming every check that failed (its `check`: their names, comma-separated).
export async function allChecks(step, log, checks) {
  const failed = [];
  for (const [name, fn] of checks) {
    try {
      await step(name, fn);
      log(`check ${name}: pass`);
    } catch (e) {
      failed.push(name);
      log(`check ${name}: FAIL ${String(e?.message ?? e).split('\n')[0]}`);
    }
  }
  if (failed.length) throw new ScenarioFailed(failed.join(','), `${failed.length} of ${checks.length} checks failed: ${failed.join(', ')}`);
}

// While setup runs: a wrong code is refused, and once the certificate exists plain HTTP serves nothing.
async function duringChecks(X, {page, base, code, plain, step}) {
  await step('certificate-step', () => certificateDoneOrFinished(page, X.timeoutMs, X.dry ? 20 : 2000));
  await step('wrong-code', () => checks.statusRejectsWrongCode(base, {secrets: X.secrets}));
  await step('not-on-http', () => checks.statusNotOnHttp(new URL(base).host, code, {secrets: X.secrets, ...(plain ? {url: plain} : {})}));
}

async function scenarioCloud(X, {step, log, shot}) {
  const server = X.dry ? await startServerFake(X, {graph: 'on', lateKeys: true, misbehave: X.knobs.cloudMisbehave}) : null;
  const opened = await step('open-page', () => openFor(X, server));
  const {page, created, destinations, statusResult} = opened;
  opened.codeP = captureSetupCode(page.context(), X.secrets);
  created.then(({ipv4}) => hideAddress(X, ipv4));
  if (server) await fakeLearnsCode(page, server);
  await shot(page, 'start');
  const labelled = labelCreated(X, created);
  labelled.catch(() => {});
  const {shownAddress} = await abortable(step('create-server', () => driveCloud(page, X.answers.cloud, X.secrets, {shot: (l) => shot(page, l), log})), labelled);
  const code = await abortable(opened.getCode(), labelled);
  const address = addressFrom(shownAddress, await abortable(opened.getHost(), labelled));
  try {
    const during = duringChecks(X, {page, base: server ? server.url : address, code, plain: server ? `${server.url}/plain/setup/status` : null, step});
    during.catch(() => {});
    const onChange = (states) => shot(page, progressLabel(states));
    const outcome = await abortable(step('await-outcome', () => awaitOutcome(page, {timeoutMs: X.timeoutMs, log, onChange, ...(X.dry ? {pollMs: 50} : {})})), labelled);
    await labelled;
    // the outcome first: a check during setup that failed because setup did is not the news
    if (outcome !== 'done') {
      await shot(page, 'failure');
      throw new ScenarioFailed('setup-failed', `setup failed${outcome.failedStep ? ` at step ${outcome.failedStep}` : ''}: ${outcome.message}`);
    }
    await during;
  } catch (e) {
    if (!X.dry) for (const line of await probeServer(address).catch(() => ['probe: failed'])) log(line);
    throw e;
  }
  const d = await finishedChecks(X, {page, statusResult, code, expectGraph: 'on', log, step, shot, connections: true});
  const host = hostOf(address);
  assertDestinations(destinations, new Set(['api.hetzner.cloud', host, host.replace(/\.sslip\.io$/, '.nip.io'), hostOf(d.serverUrl)]));
  if (!X.dry) await step('extra-key', () => assertExtraKeys(X, opened.carriers, d.result,
    new Set([host, host.replace(/\.sslip\.io$/, '.nip.io'), hostOf(d.serverUrl)])));
}

// The page's own POSTs of answers and retries, by host: a recovery sends them to the one server.
function setupPosts(context) {
  const posts = {answers: [], retry: []};
  context.on('request', (req) => {
    if (req.method() !== 'POST') return;
    const u = new URL(req.url());
    const kind = {'/setup/answers': 'answers', '/setup/retry': 'retry'}[u.pathname];
    if (kind) posts[kind].push(u.hostname);
  });
  return posts;
}

// A failure the server says needs new answers: the refused key (setup_boot.py KeyRefused, the page's
// failed.retry "answers"). Its panel offers no bare "Try again", which would only wait.
// scripts/setup_boot.py key_refused (an older server said "the … API key was refused (HTTP 401)")
const KEY_REFUSED = /\b(anthropic|openai) (api key was refused|did not accept this api key)\b/i;

const scenarioLinux = (X, ctx) => linuxPath(X, ctx, {refused: false});

// linux-key-refused: the Linux path first with an Anthropic key Anthropic refuses (whatever
// E2E_AI_PROVIDER is), then the recovery a person makes: "Change answers", the run's own AI choice
// and key (E2E_AI_PROVIDER's: with openai the person switches to OpenAI there; a dry run types the
// fake's accepted key), "Send the answers". The page posts the retry once, the new answers go to the
// same server, and setup ends done, with the checks every finished server passes.
const scenarioLinuxKeyRefused = (X, ctx) => linuxPath(X, ctx, {refused: true});

async function linuxPath(X, {step, log, shot}, {refused}) {
  // One key, the chat provider's: the graph extracts with that provider (scripts/installer.py
  // graph_defaults), so it is on unless the VM is below the embedder's memory (off-small-machine).
  const expectGraph = X.pre.refType.memory >= 4 ? 'on' : 'off-small-machine';
  const refuseKeys = refused && !X.knobs.acceptRefusedKey ? [INVALID_ANTHROPIC_KEY] : [];
  const server = X.dry ? await startServerFake(X, {graph: expectGraph, asksAnswers: true, refuseKeys}) : null;
  const keyDir = await mkdtemp(path.join(X.tmp, 'key-'));
  const keyPath = path.join(keyDir, 'id_ed25519');
  let publicKey = 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIE2eDryRunKeyNotUsedAnywhere e2e-dry';
  if (!X.dry) {
    await promisify(execFile)('ssh-keygen', ['-q', '-t', 'ed25519', '-N', '', '-f', keyPath, '-C', 'suslik-e2e'], {env: baseEnv()});
    publicKey = (await readFile(`${keyPath}.pub`, 'utf8')).trim();
  }
  const vm = await step('create-vm', () => createVm(X.client, {runId: X.runId, sshPublicKey: publicKey, location: X.location, serverType: X.pre.refType.name, suffix: refused ? '-refused' : ''}));
  X.vms.push(vm.id);
  hideAddress(X, vm.ipv4);
  let sampler = null;
  try {
    if (!X.dry) await step('wait-for-ssh', () => waitForSsh(vm.ipv4, keyPath));
    sampler = X.dry ? null : sampleVm({ip: vm.ipv4, keyPath, log});
    const simulatedSetup = `#!/bin/sh\n# simulated setup.sh for the dry run ${X.runId}\n`;
    const simulatedSha = createHash('sha256').update(simulatedSetup).digest('hex');
    const opened = await step('open-page', () => openFor(X, server, {checksum: simulatedSha}));
    const {page, destinations, statusResult} = opened;
    const posts = setupPosts(page.context());
    await shot(page, 'start');
    let ranSha = null;
    let printed = null;
    const runCommand = async (command) => {
      if (X.dry) {
        server.state.setupCode = command.trim().split(/\s+/).at(-1);
        // the real page (--page-dir) has its own checksum baked in: nothing ran, so this check is
        // only meaningful against the fake page
        ranSha = X.pageDir ? ((await tid(page, 'linux-checksum').textContent()) ?? '').trim() : simulatedSha;
        printed = `https://k7m2qx-${dashed(vm.ipv4)}.sslip.io`;
        return printed;
      }
      const r = await runSetupCommand({ip: vm.ipv4, keyPath, command, fetchToken: X.answers.linux.fetchToken});
      ranSha = r.setupSha256;
      printed = r.address;
      return r.address;
    };
    const {openaiKey, ...noOpenai} = X.answers.linux;
    const first = refused ? {...noOpenai, aiChoice: 'anthropic-key', anthropicKey: INVALID_ANTHROPIC_KEY} : X.answers.linux;
    const driven = await step('drive-linux', () => driveLinux(page, first, X.secrets, {runCommand, shot: (l) => shot(page, l)}));
    if (driven.checksum !== ranSha) throw new ScenarioFailed('linux-checksum', 'the checksum on the page is not the SHA-256 of the setup.sh that ran');
    const address = addressFrom(driven.shownAddress, printed ? hostOf(printed) : null);
    const during = duringChecks(X, {page, base: server ? server.url : address, code: driven.setupCode, plain: server ? `${server.url}/plain/setup/status` : null, step});
    during.catch(() => {});
    const onChange = (states) => shot(page, progressLabel(states));
    let outcome = await step('await-outcome', () => awaitOutcome(page, {timeoutMs: X.timeoutMs, log, onChange, ...(X.dry ? {pollMs: 50} : {})}));
    if (refused) {
      await shot(page, outcome === 'done' ? 'done-with-invalid-key' : 'failure');
      if (outcome === 'done') throw new ScenarioFailed('reached-done-with-invalid-key', 'setup finished with an invalid Anthropic key: it half-works silently');
      log(`failure panel: ${outcome.kind || 'step'} at ${outcome.failedStep || 'no step'}: ${outcome.message}`);
      if (!/\banthropic (api key was refused|did not accept this api key)\b/i.test(outcome.text)) throw new ScenarioFailed('failure-names-key', `the failure panel does not say the Anthropic API key was refused: ${outcome.message}`);
      if (outcome.offers.includes('failure-retry')) throw new ScenarioFailed('no-bare-retry', 'the refused key\'s panel offers "Try again", which would only wait for answers');
      if (!outcome.offers.includes('failure-change')) throw new ScenarioFailed('change-answers', `the refused key's panel offers no "Change answers" (it offers ${outcome.offers.join(', ') || 'nothing'})`);
      await step('change-answers', () => changeAnswers(page, X.answers.linux, X.secrets, {shot: (l) => shot(page, l)}));
      outcome = await step('await-outcome-again', () => awaitOutcome(page, {timeoutMs: X.timeoutMs, log, onChange, ...(X.dry ? {pollMs: 50} : {})}));
    }
    if (outcome !== 'done') {
      await shot(page, 'failure');
      throw new ScenarioFailed('setup-failed', `setup failed${outcome.failedStep ? ` at step ${outcome.failedStep}` : ''}: ${outcome.message}`);
    }
    if (refused) {
      // one retry, and both answers to the one server the command set up
      if (posts.retry.length !== 1) throw new ScenarioFailed('one-retry', `the page posted ${posts.retry.length} retries, expected 1`);
      if (posts.answers.length !== 2) throw new ScenarioFailed('answers-twice', `the page posted its answers ${posts.answers.length} times, expected 2`);
      const hosts = new Set([...posts.answers, ...posts.retry]);
      if (hosts.size !== 1 || !hosts.has(hostOf(printed))) throw new ScenarioFailed('same-server', 'the new answers or the retry went to another server than the one set up');
    }
    await during;
    // the recovery's checks are the cheap ones: no connector (the linux scenario has it)
    const d = await finishedChecks(X, {page, statusResult, code: driven.setupCode, expectGraph, log, step, shot, connections: refused ? false : 'connector'});
    if (!X.dry) {
      // where the time went: the setup steps, the install's commands, the assistant's first turns
      const text = await timings({ip: vm.ipv4, keyPath}).catch((t) => `timings failed: ${t?.name ?? 'error'}`);
      for (const line of text.split('\n')) log(`vm timings: ${line}`);
    }
    const lhost = hostOf(address);
    assertDestinations(destinations, new Set([RELAY_HOST, lhost, lhost.replace(/\.sslip\.io$/, '.nip.io'), hostOf(d.serverUrl)]));
    if (!X.dry && !refused) {
      await step('extra-key', () => assertExtraKeys(X, opened.carriers, d.result,
        new Set([lhost, lhost.replace(/\.sslip\.io$/, '.nip.io'), hostOf(d.serverUrl)])));
      await step('extra-key-on-server', () => assertExtraKeysOnVm(X, {ip: vm.ipv4, keyPath}));
    }
  } catch (e) {
    // the one server of the run we can look into: what it looked like, before it goes
    if (!X.dry) {
      sampler?.stop();
      for (const sample of sampler?.samples ?? []) for (const line of sample.split('\n')) log(`vm sample: ${line}`);
      const text = await diagnose({ip: vm.ipv4, keyPath}).catch((d) => `diagnostics failed: ${d?.name ?? 'error'}`);
      for (const line of text.split('\n')) log(`vm: ${line}`);
    }
    throw e;
  } finally {
    sampler?.stop();
    await X.client.del(`/servers/${vm.id}`).catch(() => {});
    await rm(keyDir, {recursive: true, force: true});
  }
}

async function scenarioCloudFailure(X, {step, log, shot}) {
  const {refusedKeyFailure} = X.dry ? await import('../fixtures/fakes.mjs') : {};
  const server = X.dry
    // what the real server says (scripts/setup_boot.py, stack/setup/status.py): a retry asks for answers
    ? await startServerFake(X, {graph: 'on', refuseKeys: [INVALID_ANTHROPIC_KEY], failed: X.knobs.failureReachesDone ? null : {...refusedKeyFailure(`ANTHROPIC_API_KEY=${INVALID_ANTHROPIC_KEY}`, INVALID_ANTHROPIC_KEY), ...X.knobs.cloudFailure}})
    : null;
  const opened = await step('open-page', () => openFor(X, server));
  const {page, created, destinations} = opened;
  opened.codeP = captureSetupCode(page.context(), X.secrets);
  created.then(({ipv4}) => hideAddress(X, ipv4));
  if (server) await fakeLearnsCode(page, server);
  await shot(page, 'start');
  const {openaiKey, ...noOpenai} = X.answers.cloud;
  const labelled = labelCreated(X, created);
  labelled.catch(() => {});
  // whatever E2E_AI_PROVIDER is: an Anthropic key that Anthropic refuses, so the run needs no second real key
  const invalid = {...noOpenai, aiChoice: 'anthropic-key', anthropicKey: INVALID_ANTHROPIC_KEY};
  const {shownAddress} = await abortable(step('create-server', () => driveCloud(page, invalid, X.secrets, {shot: (l) => shot(page, l), log})), labelled);
  const onChange = (states) => shot(page, progressLabel(states));
  const outcome = await abortable(step('await-outcome', () => awaitOutcome(page, {timeoutMs: X.timeoutMs, log, onChange, ...(X.dry ? {pollMs: 50} : {})})), labelled);
  const address = addressFrom(shownAddress, await abortable(opened.getHost(), labelled));
  await shot(page, outcome === 'done' ? 'done-with-invalid-key' : 'failure');
  if (outcome === 'done') throw new ScenarioFailed('reached-done-with-invalid-key', 'setup finished with an invalid Anthropic key: it half-works silently');
  // The deliberate failure is the refused key (the assistant step). A server that went silent instead
  // (a certificate Let's Encrypt refused, run 45667015926) is a failure panel too, as long as it
  // names the step it stalled in and shows the last log lines the page has.
  log(`failure panel: ${outcome.kind || 'step'} at ${outcome.failedStep || 'no step'}: ${outcome.message}`);
  if (!outcome.failedStep || !outcome.logTail.trim()) {
    if (!X.dry) for (const line of await probeServer(address).catch(() => ['probe: failed'])) log(line);
    throw new ScenarioFailed('failure-panel', `the failure panel has no step or no log tail: ${outcome.message}`);
  }
  // The refused key: a bare retry would only ask for the answers again, so the panel offers no "Try again";
  // it offers "Change answers", whose new answers go to the same server (no new server), and Delete.
  // Sent again with the same invalid key, the same server refuses it again: one create, no second server.
  if (KEY_REFUSED.test(outcome.text)) {
    if (outcome.offers.includes('failure-retry')) throw new ScenarioFailed('no-bare-retry', 'the refused key\'s panel offers "Try again", which would only wait for answers');
    if (!outcome.offers.includes('failure-change')) throw new ScenarioFailed('change-answers', `the refused key's panel offers no "Change answers" (it offers ${outcome.offers.join(', ') || 'nothing'})`);
    if (!/this server stays/i.test(outcome.text)) throw new ScenarioFailed('failure-hint', 'the refused key\'s panel does not say the server stays and takes a new key');
    await abortable(step('change-answers', () => changeAnswers(page, invalid, X.secrets, {shot: (l) => shot(page, l)})), labelled);
    const again = await abortable(step('await-outcome-again', () => awaitOutcome(page, {timeoutMs: X.timeoutMs, log, onChange, ...(X.dry ? {pollMs: 50} : {})})), labelled);
    if (again === 'done') throw new ScenarioFailed('reached-done-with-invalid-key', 'setup finished after the invalid key was sent again');
    if (!KEY_REFUSED.test(again.text)) throw new ScenarioFailed('refused-again', `the same server did not refuse the key sent again: ${again.message}`);
    log(`sent again to the same server, refused again: ${again.message}`);
  } else {
    log(`not the refused key (${outcome.kind || 'step'}): "Try again" is ${outcome.offers.includes('failure-retry') ? '' : 'not '}offered`);
  }
  const id = await labelled;
  await step('delete-server', async () => {
    await deleteFromFailure(page);
    const deadline = Date.now() + 120_000;
    for (;;) {
      try {
        await X.client.get(`/servers/${id}`);
      } catch (e) {
        if (e instanceof HcloudError && e.status === 404) return;
        throw e;
      }
      if (Date.now() > deadline) throw new ScenarioFailed('server-deleted', 'the server still exists 120 s after "delete server"');
      await sleep(X.dry ? 50 : 3000);
    }
  });
  await shot(page, 'failure-server-deleted');
  // "Start again": a new server from the first step, the AI choice
  await step('start-again', () => startAgain(page, X.dry ? {timeoutMs: 5000} : {}));
  await shot(page, 'start-again');
  const host = hostOf(address);
  assertDestinations(destinations, new Set(['api.hetzner.cloud', host, host.replace(/\.sslip\.io$/, '.nip.io')]));
}

const SCENARIOS = {cloud: scenarioCloud, linux: scenarioLinux, 'cloud-failure': scenarioCloudFailure, 'linux-key-refused': scenarioLinuxKeyRefused};

async function runScenario(X, name) {
  const started = Date.now();
  const steps = {};
  const log = (m) => X.out(`[${name}] ${m}`);
  let shot = null;
  const step = async (n, fn) => {
    const t = Date.now();
    log(`step ${n}`);
    try {
      return await fn();
    } catch (e) {
      if (e && typeof e === 'object') e.check ??= n;
      throw e;
    } finally {
      steps[n] = Date.now() - t;
    }
  };
  try {
    shot = shooter(X, name, log);
    await SCENARIOS[name](X, {step, log, shot});
    log('PASS');
    return {status: 'pass', failedCheck: null, steps, ms: Date.now() - started};
  } catch (e) {
    log(`FAIL ${String(e?.stack ?? e).split('\n').slice(0, 8).join(' | ')}`);
    // where it stopped, for the person reading the run (masked like every other)
    if (shot?.lastPage && !shot.lastPage.isClosed()) await shot(shot.lastPage, 'at-failure').catch(() => {});
    for (const call of X.callsByPage?.get(shot?.lastPage) ?? []) log(`provider: ${call}`);
    return {status: 'fail', failedCheck: String(e?.check ?? 'scenario'), steps, ms: Date.now() - started};
  }
}

// The step summary table. A scenario's time is its wall-clock time (`ms`): its steps overlap (the
// checks during setup run alongside the wait for the outcome), so their sum overstates it.
export function summaryTable(scenarios, aborted = null) {
  const rows = Object.entries(scenarios).map(([n, r]) => `| ${n} | ${r.status} | ${r.failedCheck ?? ''} | ${Math.round(r.ms / 1000)} s |`);
  const head = aborted ? `Stopped early: ${aborted}.\n\n` : '';
  return `### setup-e2e\n\n${head}| scenario | result | failing check | time |\n|---|---|---|---|\n${rows.join('\n')}\n`;
}

// ---------------------------------------------------------------- main

export async function main(argv, {env = process.env, stdout = console.log, stderr = console.error, fetch = globalThis.fetch, repoRoot = DEFAULT_ROOT,
  exec = defaultExec, onDry, dryKnobs = {}, handleSignals = false, signals = process, exit = process.exit, secrets = new Secrets(), cleanupImpl = cleanup} = {}) {
  const out = (l) => stdout(secrets.redact(l));
  const err = (l) => stderr(secrets.redact(l));
  let o;
  try {
    o = parseArgs(argv);
  } catch (e) {
    if (!(e instanceof Usage)) throw e;
    err(`usage: ${e.message}`);
    if (env.GITHUB_STEP_SUMMARY) await appendFile(env.GITHUB_STEP_SUMMARY, '### setup-e2e\n\nStopped early: usage (exit 2).\n').catch(() => {});
    return 2;
  }
  const get = (k, d) => (env[k] === undefined || env[k] === '' ? d : env[k]);
  const dry = o.dry;
  const providerName = aiProviderName(env.E2E_AI_PROVIDER);

  // The summary, once, whichever way the run ends.
  const results = {};
  let aborted = null;
  let summaryWritten = null;
  const writeSummary = () => (summaryWritten ??= writeSummaryNow());
  const writeSummaryNow = async () => {
    const unfinished = aborted?.startsWith('signal') ? 'interrupted' : 'not-run';
    const scenarios = Object.fromEntries(o.scenarios.map((n) => [n, results[n] ?? {status: unfinished, failedCheck: null, steps: {}, ms: 0}]));
    try {
      await mkdir(path.dirname(path.resolve(o.summary)), {recursive: true});
      await writeFile(o.summary, JSON.stringify({scenarios, aborted}, null, 2) + '\n');
      if (env.GITHUB_STEP_SUMMARY) await appendFile(env.GITHUB_STEP_SUMMARY, summaryTable(scenarios, aborted));
    } catch (e) {
      err(`summary: ${e.message}`);
    }
  };

  // E2E_AI_PROVIDER: a value the run does not know is bad usage, before anything else is looked at
  if (!providerName) {
    err(`usage: E2E_AI_PROVIDER must be one of ${Object.keys(AI_PROVIDERS).join(', ')} (unset means ${DEFAULT_AI_PROVIDER})`);
    aborted = 'usage';
    await writeSummary();
    return 2;
  }
  const provider = AI_PROVIDERS[providerName];

  // What this run needs from Plans 1 and 2 must exist before a single server can be created.
  if (!dry) {
    const need = [];
    // source=release tests the release's own page: nothing is built here
    if (o.source === 'ref') need.push('setup/build.mjs', 'scripts/release-assets.sh');
    const missing = need.filter((f) => !existsSync(path.join(repoRoot, f)));
    if (missing.length) {
      err(`this run needs Plan 1/2: ${missing.join(' and ')} not found`);
      aborted = 'plan-files';
      await writeSummary();
      return 1;
    }
    // only the chosen provider's key: a run on OpenAI needs no Anthropic key, and the other way round
    // and the Playwright server in the container that runs the browser (lib/browser.mjs)
    const wanted = ['E2E_HCLOUD_TOKEN', provider.variable, 'E2E_RUN_ID', BROWSER_WS, BROWSER_WS_FILE];
    const absent = wanted.filter((k) => !get(k));
    if (absent.length) {
      err(`missing environment: ${absent.join(', ')}${absent.includes(provider.variable) ? ` (E2E_AI_PROVIDER is ${providerName})` : ''}`);
      aborted = 'environment';
      await writeSummary();
      return 2;
    }
    try {
      browserEndpoint(env);
    } catch (e) {
      err(`usage: ${e.message}`);
      aborted = 'environment';
      await writeSummary();
      return 2;
    }
  }

  const runId = get('E2E_RUN_ID', dry ? `dry-${Date.now()}` : '');
  const location = get('E2E_HCLOUD_LOCATION', rotatingLocation(Date.now()));
  const timeoutMin = Number(get('E2E_TIMEOUT_MIN', '60'));
  const capEur = Number(get('E2E_COST_CAP_EUR', '0.50'));
  const values = dry
    // well formed, so the real page (a dry run with --page-dir) takes them too
    ? {hcloud: 'e2e-dry-hcloud-token', anthropic: 'sk-ant-e2e-dry-key-00000000000000000000', openai: 'sk-e2e-dry-openai-00000000000000000000', fetch: 'e2e-dry-fetch-token'}
    : {hcloud: get('E2E_HCLOUD_TOKEN'), anthropic: get('E2E_ANTHROPIC_API_KEY', ''), openai: get('E2E_OPENAI_API_KEY', ''), fetch: get('E2E_FETCH_TOKEN', '')};
  // both keys are registered (and masked), whichever one the run uses
  secrets.add('hcloud-token', values.hcloud);
  secrets.add('anthropic-key', values.anthropic);
  secrets.add('openai-key', values.openai);
  secrets.add('fetch-token', values.fetch);
  secrets.add('invalid-anthropic-key', INVALID_ANTHROPIC_KEY);
  const persona = {ownerName: 'Ada Example', ownerTz: 'Europe/Berlin', monthlyLimit: '5'};
  secrets.add('owner-name', persona.ownerName);
  const prerelease = !!values.fetch;
  // One optional key, synthetic and new each run, registered (masked) before the page sees it.
  const extraKeys = {[EXTRA_KEY]: 'e2e-serp-' + createHash('sha256').update(`${runId}:${Math.random()}`).digest('hex').slice(0, 32)};
  for (const [name, value] of Object.entries(extraKeys)) secrets.add(`more-key-${name}`, value);
  const base = {...persona, extraKeys, aiChoice: provider.choice, [provider.field]: values[providerName], ...(prerelease ? {fetchToken: values.fetch} : {})};

  const startedAt = new Date(Date.now() - 1000);
  const tmp = await mkdtemp(path.join(os.tmpdir(), 'setup-e2e-'));
  const closers = [];
  const shots = createShots({dir: get('E2E_SHOTS_DIR', dry ? path.join(tmp, 'shots') : null), secrets, log: out});
  const X = {
    dry: null, knobs: {...dryKnobs}, extraKeys, secrets, out, tmp, runId, location, timeoutMs: timeoutMin * 60_000, closers, vms: [], browser: null, shots,
    answers: {cloud: {...base, hcloudToken: values.hcloud, region: location}, linux: {...base}},
  };
  let client;
  if (dry) {
    const {startFakeHetzner} = await import('../fixtures/fakes.mjs');
    const hetzner = await startFakeHetzner();
    closers.push(hetzner.close);
    X.dry = {hetzner, servers: []};
    if (o.pageDir) X.pageDir = o.pageDir; // the real page, built elsewhere, against the fakes
    client = createClient({token: values.hcloud, base: hetzner.url});
    onDry?.({hetzner, shots, servers: X.dry.servers});
  } else {
    client = createClient({token: values.hcloud, fetch});
  }
  X.client = client;

  let mayHaveCreated = false;
  let tag = null;
  let code = 1;
  const repo = get('GITHUB_REPOSITORY', 'jagajaga/suslik');
  const gh = async (args) => exec('gh', args, {env: ghEnv(env)});
  const cleanUp = async () => {
    let bad = false;
    await X.browser?.close().catch(() => {});
    if (mayHaveCreated) {
      try {
        const res = await cleanupImpl(client, {runId, runStartedAt: startedAt, now: new Date(), ...(dry ? {pollIntervalMs: 50} : {})});
        for (const group of ['failed', 'remaining']) {
          for (const [kind, ids] of Object.entries(res[group])) {
            if (ids.length) {
              err(`cleanup: ${group} ${kind}: ${ids.map((id) => (group === 'failed' && res.why?.[kind]?.[id] ? `${id} (${res.why[kind][id]})` : id)).join(', ')}`);
              bad = true;
            }
          }
        }
      } catch (e) {
        err(`cleanup: ${e.name}: ${e.message}`);
        bad = true;
      }
    }
    if (tag) {
      try {
        await dropRef({gh, repo, tag});
      } catch (e) {
        err(`could not delete release ${tag}: ${e.message}`);
        bad = true;
      }
    }
    for (const c of closers) await c().catch(() => {});
    await rm(tmp, {recursive: true, force: true});
    return bad;
  };
  // One cleanup, whatever asks for it: the normal end, a signal, or a second signal (the runner
  // sends SIGINT, then SIGTERM on cancel). The handlers stay until that cleanup is over, so no
  // signal during it can kill the process half way through.
  let finishing = null;
  const finish = () => (finishing ??= cleanUp());
  let signalled = null;
  const signalCode = (sig) => (sig === 'SIGINT' ? 130 : 143);
  const onSignal = (sig) => () => {
    if (signalled) {
      err(`${sig}: already cleaning up after ${signalled}`);
      return;
    }
    signalled = sig;
    err(`${sig}: cleaning up`);
    aborted ??= `signal ${sig}`;
    (async () => {
      await finish();
      await writeSummary();
      exit(signalCode(sig));
    })();
  };
  const handlers = handleSignals ? [['SIGINT', onSignal('SIGINT')], ['SIGTERM', onSignal('SIGTERM')]] : [];
  for (const [sig, h] of handlers) signals.on(sig, h);

  let phase = 'preflight';

  try {
    try {
      X.pre = await preflight({client, location, timeoutMin, capEur, linuxMinGb: Number(get('E2E_LINUX_MIN_GB', '4')), servers: o.scenarios.length});
    } catch (e) {
      err(`preflight: ${e.name}: ${e.message}`);
      aborted ??= phase;
      return 1;
    }
    mayHaveCreated = true;
    out(`preflight ok (cap ${capEur} EUR, location ${location}, Linux VM ${X.pre.refType.name}, timeout ${timeoutMin} min, AI ${provider.choice}, ${dry ? 'dry run against fakes' : 'live'})`);

    phase = 'assets';
    if (!dry && !o.pageUrl) {
      const assets = path.join(tmp, 'assets');
      await mkdir(assets, {recursive: true});
      X.pageDir = o.pageDir ?? path.join(tmp, 'page');
      await mkdir(X.pageDir, {recursive: true});
      const index = path.join(X.pageDir, 'index.html');
      if (o.source === 'ref') {
        const version = JSON.parse(await readFile(path.join(repoRoot, 'suslik/package.json'), 'utf8')).version;
        tag = `v${version}-e2e.${runId}`; // set first: a crash inside prepareRef still drops the pre-release
        const bytes = await prepareRef({version, runId, repo, repoRoot, outDir: assets, exec, prerelease, env});
        await buildPage({exec, repoRoot, tag: bytes.tag, setupSha256: bytes.setupSha256, setupUrl: bytes.setupUrl, out: index, prerelease, env});
      } else {
        // the exact suslik-setup.html users download, checked against the release's SHA256SUMS
        const rel = o.releaseTag || JSON.parse(await gh(['release', 'view', '--repo', repo, '--json', 'tagName'])).tagName;
        const {pageFile, setupSha256} = await fetchReleasePage({tag: rel, repo, outDir: assets, exec, env});
        await copyFile(pageFile, index);
        out(`testing ${rel}: suslik-setup.html and setup.sh (${setupSha256}) match its SHA256SUMS`);
      }
    } else if (!dry) {
      X.pageUrl = o.pageUrl;
    }

    phase = 'browser';
    const {chromium} = await import('@playwright/test');
    // a real run: Chromium in the Playwright container; a dry run may launch it here
    X.browser = await startBrowser({chromium, env, dry, log: out});
    phase = 'scenarios';
    await Promise.all(o.scenarios.map(async (n) => { results[n] = await runScenario(X, n); }));
    code = o.scenarios.every((n) => results[n].status === 'pass') ? 0 : 1;
  } catch (e) {
    err(`run: ${String(e?.stack ?? e).split('\n').slice(0, 6).join(' | ')}`);
    aborted ??= phase; // where it stopped: building the assets or the page, or starting the browser
    code = 1;
  } finally {
    if (await finish()) code = 1;
    await writeSummary();
    for (const [sig, h] of handlers) signals.removeListener(sig, h);
  }
  return signalled ? signalCode(signalled) : code;
}

if (process.argv[1] === fileURLToPath(import.meta.url)) process.exit(await main(process.argv.slice(2), {handleSignals: true}));
