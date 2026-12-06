// SPDX-License-Identifier: AGPL-3.0-only
// Settings ▸ Connections on a finished server (suslik/docs/API.md "Connections" and "Secrets"), called from outside
// as the paired owner device, the way the apps call it. They switch modules and restart services, so they run after
// the bot answered. Each throws CheckFailed with a detail that has been through the run's Secrets: never a key, token,
// code or response body.
//
//   importsOff      the history imports wait for his yes: Telegram's and WhatsApp's `history` is "off" and their
//                   modules are off, the memory import has fed nothing, and the graph holds no chat or mail episode
//   secretRoundTrip a change signed by this device's key (P-256, set up with the owner's authenticator code) sets an
//                   optional key that restarts nothing; the overview shows it set by name only (no value, no last 4);
//                   the same change unsigned is refused; a signed clear removes it
//   moduleToggle    meeting notes: refused while its keys are missing (needs_keys); with stand-in keys set by signed
//                   changes, switched on, on again (answered at once, no new switch), off, off again; the stand-in
//                   keys are cleared after. A server that cannot switch them on (a release that ships no meetings
//                   image) leaves the row out and refuses the switch (409 unavailable); `meetingsOffered` (a server
//                   built from this commit, which builds the image at setup) demands the row
//   connectorCustom a keyless custom connector (the Open-Meteo example, as `my-weather`) is proposed as the owner, read
//                   on its approval sheet, approved by a signed change, its memory switched on, and waited for until
//                   its episodes are in; then it is switched off and deleted with what it put in memory
//   telegramLogin   the Telegram account sign-in reaches Telegram's tg://login link and its QR code; it is cancelled,
//                   never confirmed, and the module the sign-in switched on is switched back off
//
// What needs a third-party account stays with the unit tests (suslik/test/connect.test.js, tests/test_connector.py):
// the Google consent and code, the WhatsApp token, the Tailscale sign-in, and the bot's real messages.
import {readFileSync} from 'node:fs';
import {generateKeyPairSync, randomBytes, randomInt, sign} from 'node:crypto';
import {context} from './checks.mjs';
import {totp} from './totp.mjs';

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// An optional key that nothing restarts for (scripts/stack-init.py SCOPES: only the run-on-demand Telegram backup
// reads it), short enough that the overview never shows a last 4.
export const SECRET_KEY = 'TG_API_ID';
const TG_LOGIN = /^tg:\/\/login\?token=([A-Za-z0-9_=-]{8,512})$/;
const TRANSIENT = new Set([0, 502, 503, 504]);   // the gateway restarts when meeting notes are switched
const HISTORY_SOURCES = ['telegram', 'groups', 'whatsapp', 'wagroups', 'email'];

// Timings, all overridable (a dry run passes small ones).
const DEFAULTS = {pollMs: 2000, applyTimeoutMs: 4 * 60_000, switchTimeoutMs: 15 * 60_000, loginTimeoutMs: 10 * 60_000, importTimeoutMs: 20 * 60_000, importPollMs: 30_000, sourceTimeoutMs: 5 * 60_000};

/** The paired owner device: its token and, once set up, its change-signing key. */
export function ownerDevice(serverUrl, token, owner) {
  const {privateKey, publicKey} = generateKeyPairSync('ec', {namedCurve: 'P-256'});
  return {
    serverUrl, token, owner, id: null, enrolled: false,
    key: publicKey.export({type: 'spki', format: 'der'}).toString('base64'),
    sign: (payload) => sign('sha256', Buffer.from(payload, 'utf8'), {key: privateKey, dsaEncoding: 'der'}).toString('base64'),
  };
}

function client(check, dev, opts = {}) {
  const c = context(check, opts);
  const t = {...DEFAULTS, ...opts};
  const doFetch = opts.fetch ?? globalThis.fetch;
  c.secrets.add('device-token', dev.token);
  // {status, body}; status 0 when the server did not answer
  async function req(method, p, body) {
    try {
      const res = await doFetch(`${dev.serverUrl}${p}`, {
        method, redirect: 'manual', signal: AbortSignal.timeout(30_000),
        headers: {authorization: `Bearer ${dev.token}`, ...(body !== undefined ? {'content-type': 'application/json'} : {})},
        body: body !== undefined ? JSON.stringify(body) : undefined,
      });
      const text = await res.text();
      let json = null;
      try {
        json = JSON.parse(text);
      } catch {
        // not JSON: body stays null
      }
      return {status: res.status, body: json};
    } catch {
      return {status: 0, body: null};
    }
  }
  const said = (r) => `HTTP ${r.status}${r.body?.code ? ` (${r.body.code})` : ''}`;
  async function must(method, p, body, want = 200) {
    const r = await req(method, p, body);
    if (r.status !== want) c.fail(`${method} ${p} answered ${said(r)}, expected ${want}`);
    if (!r.body || typeof r.body !== 'object') c.fail(`${method} ${p} answered ${want} without a JSON object`);
    return r.body;
  }
  // GET `p` until `test(body)` returns something; a server restarting (no answer, 502-504) is waited out
  async function until(what, p, test, timeoutMs, pollMs = t.pollMs) {
    const deadline = Date.now() + timeoutMs;
    let last = null;
    for (;;) {
      const r = await req('GET', p);
      if (r.status === 200 && r.body && typeof r.body === 'object') {
        last = r.body;
        const out = test(r.body);
        if (out) return out;
      } else if (!TRANSIENT.has(r.status)) {
        c.fail(`${what}: GET ${p} answered ${said(r)}`);
      }
      if (Date.now() > deadline) c.fail(`${what}: not after ${Math.round(timeoutMs / 1000)} s${last ? ` (last: ${describe(last)})` : ''}`);
      await sleep(pollMs);
    }
  }
  return {...c, t, req, must, until, said};
}

// What a connection or a login looked like, in states only (never a link, QR or token).
function describe(b) {
  if (Array.isArray(b?.connections)) {
    return `busy ${b.busy ? b.busy.id : 'none'}; ${b.connections.map((x) => `${x.id} ${x.state}${x.module ? ` module ${x.module.on ? 'on' : 'off'}` : ''}${x.history ? ` history ${x.history.state}` : ''}`).join(', ')}`;
  }
  if (b && typeof b.state === 'string') return `state ${b.state}${b.message ? `: ${String(b.message).slice(0, 160)}` : ''}`;
  return 'an answer without a state';
}

const conn = (overview, id) => overview.connections?.find((x) => x.id === id);

// One signed change (or, with unsigned, the same without its signature): POST, then poll until the host is done
// and, for a key, until it is applied. Returns the final ChangeState.
async function change(C, dev, op, args, {unsigned = false} = {}) {
  const payload = JSON.stringify({
    id: randomBytes(10).toString('hex'), op, args, ts: Date.now(), nonce: randomBytes(12).toString('base64url'), device: dev.id,
  });
  const body = {payload, key: dev.key, ...(unsigned ? {} : {sig: dev.sign(payload)})};
  const r = await C.req('POST', '/api/v1/secrets/changes', body);
  if (unsigned) return r;
  if (r.status !== 200 || !r.body?.id) C.fail(`${op} answered ${C.said(r)}, expected 200 with a change id`);
  const id = r.body.id;
  const settled = (s) => s.state === 'done' && (!s.ok || !s.apply || ['applied', 'failed'].includes(s.apply.state));
  const done = settled(r.body) ? r.body : await C.until(`${op} to be applied`, `/api/v1/secrets/changes/${id}`, (s) => (settled(s) ? s : null), C.t.applyTimeoutMs);
  if (!done.ok) C.fail(`${op} was refused: ${String(done.message ?? '').slice(0, 200)}`);
  if (done.apply && done.apply.state !== 'applied') C.fail(`${op} was saved but not applied: ${String(done.apply.message ?? '').slice(0, 200)}`);
  return done;
}

/** Sets this device's key up for changes (device.enroll with the owner's authenticator code), once. */
async function enroll(C, dev) {
  if (dev.enrolled) return;
  const overview = await C.must('GET', '/api/v1/secrets');
  if (!overview.thisDevice?.id && overview.thisDevice?.id !== 0) C.fail('GET /api/v1/secrets names no thisDevice');
  dev.id = overview.thisDevice.id;
  C.secrets.add('owner-totp-uri', dev.owner.totp_uri);
  // Each code is good once, and the owner sign-in just spent this step's: the next step's code (the server allows one
  // step of drift), then, if the clocks disagree, the code of the step after the next boundary.
  for (const at of [Date.now() + 30_000, null]) {
    if (at === null) await sleep(30_000 - (Date.now() % 30_000) + 1000);
    const code = totp(dev.owner.totp_uri, Math.floor((at ?? Date.now()) / 1000));
    C.secrets.add('owner-totp-code', code);
    const payload = JSON.stringify({id: randomBytes(10).toString('hex'), op: 'device.enroll', args: {name: 'setup-e2e', code}, ts: Date.now(), nonce: randomBytes(12).toString('base64url'), device: dev.id});
    const r = await C.req('POST', '/api/v1/secrets/changes', {payload, key: dev.key, sig: dev.sign(payload)});
    if (r.status !== 200 || !r.body?.id) C.fail(`device.enroll answered ${C.said(r)}, expected 200`);
    const s = r.body.state === 'done' ? r.body : await C.until('device.enroll', `/api/v1/secrets/changes/${r.body.id}`, (x) => (x.state === 'done' ? x : null), C.t.applyTimeoutMs);
    if (s.ok) {
      dev.enrolled = true;
      return;
    }
    if (at === null) C.fail(`device.enroll was refused: ${String(s.message ?? '').slice(0, 200)}`);
  }
}

async function secretEntry(C, key) {
  const o = await C.must('GET', '/api/v1/secrets');
  const e = (o.secrets ?? []).find((x) => x.key === key);
  if (!e) C.fail(`GET /api/v1/secrets lists no ${key}`);
  return {overview: o, entry: e};
}

// --- the checks ------------------------------------------------------------------------------------------------

export async function importsOff(dev, opts = {}) {
  const C = client('importsOff', dev, opts);
  const o = await C.must('GET', '/api/v1/connect');
  for (const id of ['telegram', 'whatsapp']) {
    const x = conn(o, id);
    if (!x) C.fail(`GET /api/v1/connect has no ${id}`);
    if (x.history?.state !== 'off') C.fail(`${id} history is ${JSON.stringify(x.history?.state)}, expected "off" before he opts in`);
    if (x.module?.on !== false) C.fail(`${id}'s module is on before he opted in`);
    if (x.state === 'connected') C.fail(`${id} is connected before he opted in`);
  }
  const m = await C.must('GET', '/api/v1/memory-import');
  if (m.state === 'importing') C.fail('the memory import is importing before he opted in');
  if ((m.episodes?.done ?? 0) !== 0) C.fail(`the memory import has fed ${m.episodes.done} episode(s) before he opted in`);
  const fed = (m.sources ?? []).filter((s) => (s.done ?? 0) > 0).map((s) => s.id);
  if (fed.length) C.fail(`the memory import has fed ${fed.join(', ')} before he opted in`);
  const g = await C.must('GET', '/api/v1/graphs');
  if (g.enabled) {
    const h = await C.must('GET', '/api/v1/graphs/health');
    if (!Array.isArray(h.sources)) C.fail('GET /api/v1/graphs/health has no sources');
    const inGraph = h.sources.filter((s) => HISTORY_SOURCES.includes(s.id) && (s.episodes ?? 0) > 0).map((s) => s.id);
    if (inGraph.length) C.fail(`the graph holds ${inGraph.join(', ')} episodes before he opted in`);
  }
}

export async function secretRoundTrip(dev, opts = {}) {
  const C = client('secretRoundTrip', dev, opts);
  const value = String(randomInt(100_000_000, 999_999_999));
  C.secrets.add('test-secret-value', value);
  const before = await secretEntry(C, SECRET_KEY);
  if (before.entry.set) C.fail(`${SECRET_KEY} is set before the test set it`);
  if (!String(before.entry.label ?? '').trim()) C.fail(`${SECRET_KEY} has no label to show`);
  await enroll(C, dev);

  const refused = await change(C, dev, 'secret.set', {key: SECRET_KEY, value}, {unsigned: true});
  if (refused.status !== 401 || refused.body?.code !== 'step_up_required') C.fail(`an unsigned secret.set answered ${C.said(refused)}, expected 401 (step_up_required)`);
  if ((await secretEntry(C, SECRET_KEY)).entry.set) C.fail(`an unsigned secret.set set ${SECRET_KEY}`);

  await change(C, dev, 'secret.set', {key: SECRET_KEY, value});
  const after = await secretEntry(C, SECRET_KEY);
  if (!after.entry.set) C.fail(`${SECRET_KEY} is not set after a signed secret.set was applied`);
  if (after.entry.last4 !== null && after.entry.last4 !== undefined) C.fail(`${SECRET_KEY} shows a last 4 for a value too short to show one`);
  if (JSON.stringify(after.overview).includes(value)) C.fail('GET /api/v1/secrets answers the value it was given');
  if (!after.entry.changed?.by?.startsWith('app:')) C.fail(`${SECRET_KEY} does not say the app changed it`);

  await change(C, dev, 'secret.clear', {key: SECRET_KEY});
  if ((await secretEntry(C, SECRET_KEY)).entry.set) C.fail(`${SECRET_KEY} is still set after a signed secret.clear was applied`);
}

export async function moduleToggle(dev, opts = {}) {
  const C = client('moduleToggle', dev, opts);
  const settledTo = (on) => (o) => {
    const x = conn(o, 'meetings');
    if (o.busy || !x || x.state === 'switching') return null;
    if (x.state === 'failed') C.fail(`switching meeting notes ${on ? 'on' : 'off'} failed: ${String(x.detail ?? '').slice(0, 200)}`);
    return x.module?.on === on ? x : null;
  };
  const start = conn(await C.must('GET', '/api/v1/connect'), 'meetings');
  if (!start && !opts.meetingsOffered) {
    const r = await C.req('PUT', '/api/v1/connect/meetings/module', {on: true});
    if (r.status !== 409 || r.body?.code !== 'unavailable') C.fail(`meeting notes are not listed, but switching them on answered ${C.said(r)}, expected 409 (unavailable)`);
    opts.log?.(`moduleToggle: meeting notes are not offered on this server: ${String(r.body.error ?? '').slice(0, 200)}`);
    return;
  }
  if (!start?.module) C.fail('GET /api/v1/connect has no meetings module');
  if (start.module.on) C.fail('meeting notes are on before the test switched them');

  // its keys first: refused without them, then stand-ins (signed changes), cleared again at the end
  const missing = [...(start.needs ?? [])];
  if (missing.length) {
    const r = await C.req('PUT', '/api/v1/connect/meetings/module', {on: true});
    if (r.status !== 400 || r.body?.code !== 'needs_keys') C.fail(`switching meeting notes on without its keys answered ${C.said(r)}, expected 400 (needs_keys)`);
    if (JSON.stringify([...(r.body.needs ?? [])].sort()) !== JSON.stringify([...missing].sort())) C.fail('the needs_keys refusal names other keys than the connection lists');
    await enroll(C, dev);
    for (const key of missing) {
      const value = `e2e-stand-in-${key.toLowerCase().replaceAll('_', '-')}-${randomBytes(8).toString('hex')}`;
      C.secrets.add(`stand-in-${key}`, value);
      await change(C, dev, 'secret.set', {key, value});
    }
  }
  try {
    const on = await C.must('PUT', '/api/v1/connect/meetings/module', {on: true});
    if (!['switching', 'connected'].includes(on.state)) C.fail(`switching meeting notes on answered state ${on.state}`);
    const x = await C.until('meeting notes to be on', '/api/v1/connect', settledTo(true), C.t.switchTimeoutMs);
    if (x.state !== 'connected') C.fail(`meeting notes are on but in state ${x.state}`);
    const again = await C.must('PUT', '/api/v1/connect/meetings/module', {on: true});
    if (again.state !== 'connected' || again.module?.on !== true) C.fail(`switching meeting notes on again answered state ${again.state}, expected connected at once`);
    if ((await C.must('GET', '/api/v1/connect')).busy) C.fail('switching meeting notes on again started a new switch');

    const off = await C.must('PUT', '/api/v1/connect/meetings/module', {on: false});
    if (!['switching', 'off', 'needs_keys'].includes(off.state)) C.fail(`switching meeting notes off answered state ${off.state}`);
    await C.until('meeting notes to be off', '/api/v1/connect', settledTo(false), C.t.switchTimeoutMs);
    const offAgain = await C.must('PUT', '/api/v1/connect/meetings/module', {on: false});
    if (offAgain.module?.on !== false || offAgain.state === 'switching') C.fail(`switching meeting notes off again answered state ${offAgain.state}, expected off at once`);
    if ((await C.must('GET', '/api/v1/connect')).busy) C.fail('switching meeting notes off again started a new switch');
  } finally {
    for (const key of missing) await change(C, dev, 'secret.clear', {key}).catch(() => {});
  }
  const end = conn(await C.must('GET', '/api/v1/connect'), 'meetings');
  if (JSON.stringify([...(end.needs ?? [])].sort()) !== JSON.stringify([...missing].sort())) C.fail('the stand-in keys for meeting notes were not cleared');
}

export async function telegramLogin(dev, opts = {}) {
  const C = client('telegramLogin', dev, opts);
  const start = conn(await C.must('GET', '/api/v1/connect'), 'telegram');
  const wasOn = !!start?.module?.on;
  let failure = null;
  try {
    const first = await C.must('POST', '/api/v1/connect/telegram/login', {});
    if (!['starting', 'qr'].includes(first.state)) C.fail(`starting the Telegram sign-in answered state ${first.state}`);
    try {
      const login = await C.until('a Telegram login link', '/api/v1/connect/telegram/login', (l) => {
        if (l.state === 'failed' || l.state === 'cancelled') C.fail(`the Telegram sign-in ended as ${describe(l)}`);
        if (l.state !== 'qr') return null;
        const m = TG_LOGIN.exec(String(l.link ?? ''));
        if (m) C.secrets.add('telegram-login-token', m[1]);
        return l;
      }, C.t.loginTimeoutMs);
      if (!TG_LOGIN.test(String(login.link ?? ''))) C.fail('the Telegram sign-in shows a QR code without a tg://login link');
      const rows = login.qr?.rows;
      if (!Array.isArray(rows) || rows.length < 21 || login.qr.size !== rows.length || !rows.every((r) => typeof r === 'string' && r.length === rows.length && /^[01]+$/.test(r))) {
        C.fail('the Telegram sign-in has no square QR code of 0/1 rows');
      }
      if (!(login.expires > Date.now() / 1000 - 60)) C.fail('the Telegram QR code has no expiry in the future');
      const busy = conn(await C.must('GET', '/api/v1/connect'), 'telegram');
      if (busy.history?.state !== 'connecting') C.fail(`while signing in, Telegram's history is ${JSON.stringify(busy.history?.state)}, expected "connecting"`);
    } finally {
      const cancelled = await C.req('DELETE', '/api/v1/connect/telegram/login');
      if (cancelled.status !== 200 || cancelled.body?.state !== 'cancelled') C.fail(`cancelling the Telegram sign-in answered ${C.said(cancelled)}${cancelled.body?.state ? ` state ${cancelled.body.state}` : ''}`);
    }
    const after = conn(await C.must('GET', '/api/v1/connect'), 'telegram');
    if (after.state === 'connected') C.fail('Telegram is connected after a cancelled sign-in');
    if (after.history?.state !== 'off') C.fail(`after a cancelled sign-in Telegram's history is ${JSON.stringify(after.history?.state)}, expected "off"`);
  } catch (e) {
    failure = e;
  }
  // the sign-in switched the backup's module on; nothing was confirmed, so it goes back off, also after a failure
  // above (else the checks after this one would find a module on that he never switched on)
  try {
    const now = conn(await C.must('GET', '/api/v1/connect'), 'telegram');
    if (!wasOn && now?.module?.on) {
      await C.must('PUT', '/api/v1/connect/telegram/module', {on: false});
      await C.until('the Telegram module to be off', '/api/v1/connect', (o) => {
        const x = conn(o, 'telegram');
        return !o.busy && x && x.state !== 'switching' && x.module?.on === false ? x : null;
      }, C.t.switchTimeoutMs);
    }
  } catch (e) {
    failure ??= e;
  }
  if (failure) throw failure;
}

// --- a custom connector ----------------------------------------------------------------------------------------

export const CONNECTOR_ID = 'my-weather';
const CONNECTOR_SOURCE = `cx-${CONNECTOR_ID}`;
const DEFINITION = JSON.parse(readFileSync(new URL('../fixtures/open-meteo.json', import.meta.url), 'utf8'));
const moreOf = (overview, id) => overview.more?.connectors?.find((x) => x.id === id);

export async function connectorCustom(dev, opts = {}) {
  const C = client('connectorCustom', dev, opts);
  const log = opts.log ?? (() => {});
  // every failure names the step it happened in
  const step = async (name, fn) => {
    try {
      return await fn();
    } catch (e) {
      if (e?.name === 'CheckFailed') C.fail(`step "${name}": ${e.detail.replace(/^[^:]*: /, '')}`);
      throw e;
    }
  };
  const overview = () => C.must('GET', '/api/v1/connect');
  if (moreOf(await step('start', overview), CONNECTOR_ID)) C.fail(`step "start": ${CONNECTOR_ID} is installed before the test added it`);
  await step('enroll', () => enroll(C, dev));

  const proposal = await step('propose', async () => {
    const p = await C.must('POST', '/api/v1/connect/proposals', {definition: DEFINITION});
    if (typeof p.id !== 'string' || !/^[0-9a-f]{64}$/.test(String(p.digest))) C.fail('the proposal came without an id and a sha256 digest');
    return p;
  });
  await step('read the approval sheet', async () => {
    const sheet = await C.must('GET', `/api/v1/connect/proposals/${encodeURIComponent(proposal.id)}`);
    if (sheet.digest !== proposal.digest) C.fail('the approval sheet carries another digest than the proposal');
    if (!sheet.summary?.domains?.includes('api.open-meteo.com')) C.fail('the summary does not list api.open-meteo.com');
    if (sheet.summary.needs?.length) C.fail(`the summary says it needs ${sheet.summary.needs.length} thing(s), a keyless connector needs nothing`);
  });
  // a keyless connector: neither secret nor secretHash
  await step('approve', () => change(C, dev, 'connector.approve', {id: proposal.id, digest: proposal.digest}));
  await step('wait for it to be on', () => C.until('the connector to be on', '/api/v1/connect', (o) => {
    const x = moreOf(o, CONNECTOR_ID);
    return x?.on === true ? x : null;
  }, C.t.applyTimeoutMs));

  let failure = null;
  try {
    await step('switch memory on', () => C.must('PUT', `/api/v1/connect/more/${CONNECTOR_ID}`, {memory: true}));
    // The connector service lists the source in registry.json a moment after memory is switched on, and the server
    // reads that file: until then the source is unknown (404) and "feed now" has nothing to feed. Both are waited out
    // for a while (sourceTimeoutMs); "feed now" is sent again on each poll until it is accepted (some servers have none
    // for a connector's source, and then the schedule does the feeding). The episodes get the whole import deadline.
    await step('wait for episodes', async () => {
      const started = Date.now();
      const sourcePath = `/api/v1/memory/sources/${CONNECTOR_SOURCE}`;
      let appeared = false;
      let fed = false;
      let last = null;
      for (;;) {
        if (!fed) {
          const f = await C.req('POST', `${sourcePath}/feed-now`, {});
          fed = f.status >= 200 && f.status < 300;
        }
        const r = await C.req('GET', sourcePath);
        if (r.status === 200 && r.body && typeof r.body === 'object') {
          appeared = true;
          last = r.body;
          log(`connector-custom: ${last.episodes ?? 0} episode(s) after ${Math.round((Date.now() - started) / 1000)} s`);
          if (last.episodes > 0) return last;
        } else if (r.status === 404 && !appeared) {
          if (Date.now() - started > C.t.sourceTimeoutMs) C.fail(`the source ${CONNECTOR_SOURCE} is still unknown after ${Math.round(C.t.sourceTimeoutMs / 1000)} s`);
        } else if (!TRANSIENT.has(r.status)) {
          C.fail(`episodes to be imported: GET ${sourcePath} answered ${C.said(r)}`);
        }
        if (Date.now() - started > C.t.importTimeoutMs) {
          C.fail(`episodes to be imported: not after ${Math.round(C.t.importTimeoutMs / 1000)} s${last ? ` (last: ${describe(last)})` : ''}`);
        }
        await sleep(C.t.importPollMs);
      }
    });
    await step('switch off', async () => {
      await C.must('PUT', `/api/v1/connect/more/${CONNECTOR_ID}`, {on: false});
      const x = moreOf(await overview(), CONNECTOR_ID);
      if (!x) C.fail('the connector is gone from the overview after it was switched off');
      if (x.on !== false) C.fail('the connector still shows on after it was switched off');
    });
  } catch (e) {
    failure = e;
  }
  // also after a failure above: the test's own connector and what it put in memory must not stay
  try {
    await step('delete', async () => {
      await change(C, dev, 'connector.delete', {id: CONNECTOR_ID, data: 'forget'});
      if (moreOf(await overview(), CONNECTOR_ID)) C.fail('the connector is still installed after it was deleted');
    });
  } catch (e) {
    failure ??= e;
  }
  if (failure) throw failure;
}
