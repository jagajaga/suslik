// SPDX-License-Identifier: AGPL-3.0-only

// Every service as one extension (the one extension standard §6): the /api/v1/connect/ext family and the fields
// GET /api/v1/connect gains (extensions, accounts, destinations, backup), for the owner's signed-in devices.
//
// This server checks who asks (the owner) and the shape of what is asked, then carries it to the stack's connector
// (scripts/connector.py /v1/ext, scripts/extension_api.py), which alone signs in, switches and writes. What comes back
// is passed on in the documented shape only (tests/fixtures/extensions/api/extension.schema.json, which the apps copy):
// a field the connector adds does not reach the apps. Values (a token, a password, a code, a setting) pass through
// once and are never logged. Signed changes (turning one of his own on, deleting it) stay connector.on and
// connector.delete (secrets.js); a backup change arrives with step 2. The old routes are unchanged (aliases, D54).
// Contract: docs/API.md "Extensions".
import { aiControlSocket } from './config.js';
import { readFileSync } from 'node:fs';
import { aiAccount } from './ai-control.js';
import { ConnectError, shapeQr, shapeSummary, text } from './connect.js';
import { SCHEMA_PATH } from './connector-def.js';
import { outcomeFields, runEndFields, shapeOutcome } from './action-outcome.js';

const SCHEMA = JSON.parse(readFileSync(SCHEMA_PATH, 'utf8'));
const enumOf = (name) => new Set(SCHEMA.$defs[name].enum);
const STATES = enumOf('state');
const FACETS = enumOf('facet');
const KINDS = enumOf('authKind');
const ROLES = enumOf('role');
const SETTING_TYPES = new Set(SCHEMA.properties.settings.items.properties.type.enum);
const ID = /^[a-z][a-z0-9-]{1,23}$/;
const LABEL = /^[a-z][a-z0-9_]{0,15}$/;
const RUN = /^[a-z][a-z0-9-]{0,31}$/;
const KEY = /^[A-Z][A-Z0-9_]{0,99}$/;
const FIELD = /^[a-z][a-zA-Z0-9_]{0,31}$/;
const ACTION = /^(signin|on|off|[a-z]+-now)$/;
const HTTPS = /^https:\/\/[^\s]+$/;
const COOKIE = /^[A-Za-z0-9._-]{1,64}$/;
const CHECK = /^[a-z][a-z0-9-]{0,31}$/;
const INPUT = /^[a-z][a-z0-9_]{0,31}$/;
// what a device-link's code says (Telegram's tg://login?token=…, a https page): the connector checks it against the
// description's own `link`; here, that it is one address of a scheme
const LINK = /^[a-z][a-z0-9+.-]{0,31}:\/\/[^\s]{1,2048}$/;
const LOGIN_STATES = new Set(['open_url', 'input', 'qr', 'done']);
const VALUE_MAX = 4096;
const SLOW_MS = 120_000;            // a sign-in may wait for the service (Slack's check, Garmin's code)

const num = (v) => (Number.isFinite(Number(v)) ? Math.trunc(Number(v)) : 0);
const list = (v) => (Array.isArray(v) ? v : []);
const nullable = (v, fn) => (v && typeof v === 'object' ? fn(v) : null);
const atOk = (v) => nullable(v, (x) => ({ at: num(x.at), ok: x.ok === true }));
// a run's last end: when, whether it worked, why not (plain words) and what it did when that is known
const lastRunOf = (v) => nullable(v, (x) => {
  const out = { at: num(x.at), ok: x.ok === true, reason: x.ok === true ? null : (text(x.reason, 300) || 'It did not finish. Try again later.') };
  const r = x.result;
  if (x.ok === true && r && (r.count === null || (Number.isInteger(r.count) && r.count >= 0)) && typeof r.unit === 'string' && r.unit) out.result = { count: r.count, unit: text(r.unit, 40) };
  // the real outcome (done, partial, skipped, failed) with why and how much; reason and result as it says
  const end = runEndFields(x);
  if (!end.state) return out;
  // a done or partial run's count as the old field read it when it is unknown (null) too; skipped and failed have none
  const result = end.state === 'done' || end.state === 'partial' ? end.result ?? out.result ?? null : null;
  return { ...out, ...end, reason: end.reason ?? out.reason, result };
});
const icon = (v) => nullable(v, (x) => ({ sf: text(x.sf, 80), material: text(x.material, 80) }));

function shapeField (f) {
  if (!f || typeof f !== 'object' || !FIELD.test(String(f.name))) return null;
  return { name: String(f.name), label: text(f.label, 80), secret: f.secret === true, placeholder: text(f.placeholder, 80),
    pattern: text(f.pattern, 300), hint: text(f.hint, 160) };
}
const fields = (v) => list(v).map(shapeField).filter(Boolean);

// A sign-in under way. qr: the code (connect.js's shape) and its link; input: the one input a device-link asks for
// (a form's are its fields); done: signed in.
function shapeLogin (l) {
  if (!l || typeof l !== 'object' || !KINDS.has(l.kind) || !LOGIN_STATES.has(l.state)) return null;
  const out = { kind: l.kind, state: l.state, detail: text(l.detail, 300), fields: fields(l.fields) };
  if (typeof l.url === 'string' && HTTPS.test(l.url)) out.url = l.url.slice(0, 8192);
  const qr = l.state === 'qr' ? shapeQr(l.qr) : null;
  if (qr) out.qr = qr;
  if (l.state === 'qr' && typeof l.link === 'string' && LINK.test(l.link)) out.link = l.link;
  // the answer comes to his own device (rclone's address): the app takes it there and sends it as this input
  const caught = l.state === 'open_url' ? list(l.catch).filter((x) => COPY_CATCH.has(x)) : [];
  if (caught.length) out.catch = caught;
  const i = l.input;
  if ((l.state === 'input' || caught.length) && i && typeof i === 'object' && INPUT.test(String(i.name)) && typeof i.secret === 'boolean') {
    out.input = { name: String(i.name), label: text(i.label, 80), secret: i.secret };
  }
  return out;
}

/** One way in: its kind's block, an embedded-web way's page and cookie, the key names of a keys way, an oauth2 way's owner client and setup checks. */
function shapeWay (w) {
  const out = { kind: w.kind, label: text(w.label, 80), steps: list(w.steps).slice(0, 8).map((x) => text(x, 300)), fields: fields(w.fields) };
  if (w.kind === 'keys') out.keys = list(w.keys).filter((k) => KEY.test(String(k))).map(String);
  if (w.kind === 'embedded-web' && typeof w.url === 'string' && HTTPS.test(w.url) && COOKIE.test(String(w.cookie))) {
    out.url = w.url.slice(0, 2000);
    out.cookie = String(w.cookie);
  }
  if (w.kind === 'oauth2' && ['owner', 'rclone'].includes(w.client)) out.client = w.client;
  if (w.kind === 'oauth2' && Array.isArray(w.checks)) out.checks = w.checks.filter((c) => c && CHECK.test(String(c.name)) && text(c.label, 80)).map((c) => ({ name: String(c.name), label: text(c.label, 80) }));
  return out;
}

function shapeSignin (s) {
  const v = s && typeof s === 'object' ? s : {};
  return {
    ways: list(v.ways).filter((w) => w && KINDS.has(w.kind)).map(shapeWay),
    login: shapeLogin(v.login),
  };
}

/** One extension in the documented shape; null when it is not one (no usable id). `summary` only when sent. */
export function shapeExtension (e) {
  if (!e || typeof e !== 'object' || !ID.test(String(e.id))) return null;
  const memory = nullable(e.memory, (m) => ({ source: text(m.source, 80), on: m.on === true, episodes: Math.max(0, num(m.episodes)), ready: Math.max(0, num(m.ready)) }));
  const backup = nullable(e.backup, (b) => ({ on: b.on === true, schedule: typeof b.schedule === 'string' ? text(b.schedule, 80) : null,
    last: atOk(b.last), destinations: list(b.destinations).filter((d) => ID.test(String(d))).map(String) }));
  const out = {
    id: String(e.id), title: text(e.title, 80), blurb: text(e.blurb, 300), icon: icon(e.icon),
    source: e.source === 'custom' ? 'custom' : 'builtin', account: ID.test(String(e.account)) ? String(e.account) : null,
    order: Number.isInteger(e.order) ? e.order : null, facets: list(e.facets).filter((f) => FACETS.has(f)),
    state: STATES.has(e.state) ? e.state : 'off', detail: text(e.detail, 300), on: e.on === true,
    needs: list(e.needs).filter((n) => KEY.test(String(n?.key))).map((n) => ({ key: String(n.key), label: text(n.label, 80) || 'key' })),
    signin: shapeSignin(e.signin),
    accounts: list(e.accounts).map((a) => ({ label: text(a?.label, 40), name: text(a?.name, 120) })),
    stores: list(e.stores).map((s) => ({ what: text(s?.what, 300), sealed: s?.sealed === true })),
    runs: list(e.runs).filter((r) => RUN.test(String(r?.id))).map((r) => ({ id: String(r.id), role: ROLES.has(r.role) ? r.role : null,
      lastRun: lastRunOf(r.lastRun), running: nullable(r.running, (x) => (Number.isFinite(x.since) ? { since: Math.floor(x.since) } : null)),
      now: shapeOutcome(r.now), next: Number.isInteger(r.next) ? r.next : null })),
    memory, backup,
    settings: list(e.settings).filter((s) => KEY.test(String(s?.key)) && SETTING_TYPES.has(s.type))
      .map((s) => ({ key: String(s.key), label: text(s.label, 80), type: s.type, value: text(s.value, 500) })),
    actions: list(e.actions).filter((a) => ACTION.test(String(a))).map(String),
  };
  if (typeof e.reads === 'string' && e.reads) out.reads = text(e.reads, 300);
  const l = e.link;
  if (l && typeof l === 'object' && typeof l.url === 'string' && HTTPS.test(l.url) && text(l.title, 80)) {
    out.link = { title: text(l.title, 80), url: l.url.slice(0, 2000) };
  }
  if (e.summary) out.summary = shapeSummary(e.summary);
  return out;
}

/** The fields GET /api/v1/connect gains, each only when the connector sent it (an older one sends none). */
export function shapeOverview (st) {
  const out = {};
  if (Array.isArray(st?.extensions)) out.extensions = st.extensions.map(shapeExtension).filter(Boolean);
  if (Array.isArray(st?.accounts)) {
    out.accounts = st.accounts.filter((a) => ID.test(String(a?.id))).map((a) => ({
      id: String(a.id), title: text(a.title, 80), state: STATES.has(a.state) ? a.state : 'off',
      accounts: list(a.accounts).map((x) => ({ label: text(x?.label, 40) })), extensions: list(a.extensions).filter((x) => ID.test(String(x))).map(String),
    }));
  }
  if (Array.isArray(st?.destinations)) {
    out.destinations = st.destinations.filter((d) => ID.test(String(d?.id))).map((d) => ({
      id: String(d.id), title: text(d.title, 80), blurb: text(d.blurb, 300), icon: icon(d.icon), state: STATES.has(d.state) ? d.state : 'off',
    }));
  }
  if (st?.backup && typeof st.backup === 'object') {
    const b = st.backup;
    const v = b.verified && typeof b.verified === 'object' && Number.isInteger(b.verified.at) ? b.verified : null;
    const k = b.vaultKey && typeof b.vaultKey === 'object' ? b.vaultKey : {};
    out.backup = {
      keyExported: b.keyExported === true, offServer: b.offServer === true,
      last: nullable(b.last, (x) => ({ at: num(x.at), ok: x.ok === true, result: LAST_RESULTS.has(x.result) ? x.result : (x.ok === true ? 'ok' : 'failed') })),
      verified: v ? { at: v.at, snapshotAt: typeof v.snapshotAt === 'string' ? text(v.snapshotAt, 40) : null } : null,
      // an older connector says nothing: "unknown", never "no problem"
      problem: b.problem === null ? null : (BACKUP_PROBLEMS.has(b.problem) ? b.problem : 'unknown'),
      vaultKey: {
        state: VAULT_KEY_STATES.has(k.state) ? k.state : 'unknown',
        lostAt: Number.isInteger(k.lostAt) ? k.lostAt : null,
        inBackup: typeof k.inBackup === 'boolean' ? k.inBackup : null,
        exported: k.exported === true,
      },
      // the Backups page (scripts/backup_page.py summary); an older connector says none of them: nothing offered
      restore: nullable(b.restore, (x) => ({ at: intOrNull(x.at), ok: x.ok === true })),
      mirror: nullable(b.mirror, (x) => ({ state: MIRROR_STATES.has(x.state) ? x.state : null, lastOk: intOrNull(x.lastOk), lastFailed: x.lastFailed === true })),
      running: nullable(b.running, (x) => ({ since: intOrNull(x.since) })),
      canBackUpNow: b.canBackUpNow === true,
      backUpNowAfter: intOrNull(b.backUpNowAfter),
      canConfirmKey: b.canConfirmKey === true,
      keyProblem: KEY_PROBLEMS.has(b.keyProblem) ? b.keyProblem : null,
      keyConfirmed: b.keyConfirmed === true,
      keyConfirmedAt: b.keyConfirmed === true ? intOrNull(b.keyConfirmedAt) : null,
      // where backups go (scripts/backup_dest.py describe) and whether the apps may change it; an older connector says
      // neither: no row and no button
      destination: shapeDestination(b.destination),
      canChangeDestination: b.canChangeDestination === true,
    };
    // the copies, the owner's own add-ons (scripts/copies_page.py); an older connector sends none: none are offered
    if (Array.isArray(b.copies)) {
      out.backup.copies = b.copies.map(shapeCopy).filter(Boolean).slice(0, 8);
      out.backup.canAddCopy = b.canAddCopy === true;
      out.backup.copyKinds = list(b.copyKinds).filter((k) => COPY_KINDS.has(k?.kind)).map((k) => ({ kind: k.kind, title: text(k.title, 40) }));
    }
  }
  return out;
}

const COPY_KINDS = new Set(['dropbox', 'drive']);
const COPY_STATES = new Set(['needs_signin', 'signing_in', 'checking', 'ready', 'refused', 'on', 'failed', 'paused']);
const COPY_ACTIONS = new Set(['signin', 'on', 'now', 'pause', 'resume', 'remove']);
const COPY_ID = /^my-copy-[a-z]+(-[2-9])?$/;
// rclone's own redirect addresses: the only ones an app catches (scripts/copies_page.py CATCH)
const COPY_CATCH = new Set(['http://localhost:53682/', 'http://127.0.0.1:53682/']);
const COPY_LOGIN_HOSTS = new Set(['www.dropbox.com', 'accounts.google.com']);

/** One copy as the apps get it: documented fields only, the sign-in's address only to the provider's own page. */
export function shapeCopy (c) {
  if (!c || typeof c !== 'object' || !COPY_ID.test(String(c.id))) return null;
  let login = null;
  const l = c.signin?.login;
  if (l && typeof l === 'object' && l.state === 'open_url') {
    let host = '';
    try { const u = new URL(String(l.url)); host = u.protocol === 'https:' ? u.hostname : ''; } catch { host = ''; }
    if (COPY_LOGIN_HOSTS.has(host)) {
      login = {
        kind: 'oauth2', state: 'open_url', detail: text(l.detail, 300), url: String(l.url).slice(0, 4096),
        catch: list(l.catch).filter((x) => COPY_CATCH.has(x)),
        input: { name: 'redirect', label: text(l.input?.label, 120), secret: true },
      };
    }
  }
  const actions = list(c.actions).filter((a) => COPY_ACTIONS.has(a));
  return {
    id: String(c.id), kind: text(c.kind, 20), title: text(c.title, 60), label: text(c.label, 80), place: text(c.place, 200),
    account: typeof c.account === 'string' ? text(c.account, 254) : null,
    madeBy: ['assistant', 'app', 'adopted'].includes(c.madeBy) ? c.madeBy : 'app',
    state: COPY_STATES.has(c.state) ? c.state : 'failed', detail: text(c.detail, 400),
    lastRun: nullable(c.lastRun, (x) => (Number.isInteger(x.at) ? { at: x.at, ok: x.ok === true } : null)),
    lastOk: intOrNull(c.lastOk),
    running: nullable(c.running, (x) => ({ since: intOrNull(x.since) })),
    copyNowAfter: intOrNull(c.copyNowAfter),
    signin: c.signin && typeof c.signin === 'object' ? { login } : null,
    head: typeof c.head === 'string' && /^[a-f0-9]{12}$/.test(c.head) ? c.head : null,
    grant: typeof c.grant === 'string' ? text(c.grant, 300) : null,
    actions,
    signed: list(c.signed).filter((a) => actions.includes(a) && ['on', 'pause', 'remove'].includes(a)),
  };
}

// BackupSummary.problem (scripts/extension_api.py ExtensionApi.backup) and vaultKey.state
const BACKUP_PROBLEMS = new Set(['not_set_up', 'failed', 'restore_failed', 'not_verified', 'out_of_date', 'unknown']);
const VAULT_KEY_STATES = new Set(['ok', 'lost', 'unknown']);
const LAST_RESULTS = new Set(['ok', 'partial', 'failed']);
const MIRROR_STATES = new Set(['ok', 'new', 'refused', 'unchecked']);
const KEY_PROBLEMS = new Set(['no_key', 'unreadable', 'not_text']);
const intOrNull = (v) => (Number.isInteger(v) ? v : null);
const DEST_PROVIDERS = new Set(['hetzner', 'digitalocean', 'aws', 'other']);
const DEST_HOST = /^(?=.{3,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$/;
const DEST_BUCKET = /^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$/;

/** BackupSummary.destination: null (none), {kind: disk|remote}, {kind: storagebox, host} or {kind: s3, provider, host, bucket}. */
function shapeDestination (d) {
  if (!d || typeof d !== 'object') return null;
  // where backups go, not a description's kind: the places of scripts/backup_dest.py describe()
  const place = d.kind;
  if (place === 'disk') return { kind: place };
  // a place made by hand: what the server could tell of it ("Dropbox", "An SFTP server (host)"), if anything
  if (place === 'remote') return typeof d.label === 'string' && d.label.trim() ? { kind: place, label: text(d.label.trim(), 80) } : { kind: place };
  if (place === 'storagebox') return DEST_HOST.test(String(d.host)) ? { kind: 'storagebox', host: d.host } : null;
  if (place !== 's3' || !DEST_HOST.test(String(d.host)) || !DEST_BUCKET.test(String(d.bucket))) return null;
  return { kind: 's3', provider: DEST_PROVIDERS.has(d.provider) ? d.provider : 'other', host: d.host, bucket: d.bucket };
}

const plainObject = (v) => v && typeof v === 'object' && !Array.isArray(v);

/** {name: text} of what a sign-in is given; refused here when it is not that. */
function checkValues (v, what = 'values') {
  if (v === undefined) return undefined;
  if (!plainObject(v)) throw new ConnectError(400, 'bad_request', 'Each value is sent as text');
  for (const [k, x] of Object.entries(v)) {
    if (!FIELD.test(k) || typeof x !== 'string' || x.length > VALUE_MAX) throw new ConnectError(400, 'bad_request', 'Each value is sent as text');
  }
  return { ...v };
}

/** The body of PUT /api/v1/connect/ext/:id: exactly one documented change. */
function checkChange (b) {
  const body = plainObject(b) ? b : {};
  if ([body.on, body.memory, body.settings, body.backup].filter((v) => v !== undefined).length > 1) throw new ConnectError(400, 'bad_request', 'Send one of on, settings, memory or backup.');
  if (typeof body.on === 'boolean') return { on: body.on };
  if (plainObject(body.memory) && typeof body.memory.on === 'boolean') return { memory: { on: body.memory.on } };
  if (plainObject(body.settings) && Object.keys(body.settings).length) {
    for (const [k, v] of Object.entries(body.settings)) {
      if (!KEY.test(k) || typeof v !== 'string' || v.length > 500) throw new ConnectError(400, 'bad_request', 'Each setting is sent as text');
    }
    return { settings: { ...body.settings } };
  }
  if (plainObject(body.backup)) return { backup: { ...body.backup } };
  throw new ConnectError(400, 'bad_request', 'Say what to change: on or off, memory, settings or backup');
}

const id = (v) => {
  if (!ID.test(String(v))) throw new ConnectError(404, 'unknown', 'No such extension');
  return String(v);
};

export class Extensions {
  /** `connect` gives the connector's client; `connectors` the OAuth callback a provider sends the browser back to. */
  constructor ({ connect, connectors = null, log = null }) {
    this.client = connect?.client;
    this.callback = connectors?.callback || '';
    this.log = log || connect?.log || (() => {});
  }

  get enabled () { return !!this.client?.enabled; }

  async one (cid) {
    if (cid === 'suslik-ai' && aiControlSocket()) {
      const account = await aiAccount(this.callback);
      if (!account) throw new ConnectError(503, 'unavailable', 'Reopen Connections to try again.');
      return shapeExtension(account);
    }
    return shapeExtension(await this.client.call('GET', `/v1/ext/${id(cid)}`));
  }

  async change (cid, body) {
    const c = checkChange(body);
    const out = shapeExtension(await this.client.call('PUT', `/v1/ext/${id(cid)}`, c));
    this.log(`extensions: ${cid} ${Object.keys(c)[0]}${c.on !== undefined ? ` ${c.on ? 'on' : 'off'}` : ''}`);
    return out;
  }

  async signin (cid, body, device) {
    id(cid);
    const b = plainObject(body) ? body : {};
    if (typeof b.way !== 'string' || !KINDS.has(b.way)) throw new ConnectError(400, 'bad_request', 'Choose one of its ways to sign in');
    if (b.label !== undefined && (typeof b.label !== 'string' || (b.label && !LABEL.test(b.label)))) throw new ConnectError(400, 'bad_value', 'A name for the account uses small letters, digits and _, and starts with a letter');
    const values = checkValues(b.values);
    const out = { way: b.way, ...(b.label ? { label: b.label } : {}), ...(values ? { values } : {}) };
    if (b.way === 'oauth2') {
      // with rclone's client the answer comes to his own device: the server needs no public address for it
      const own = !this.callback && (await this.one(cid)).signin.ways.some((w) => w.client === 'rclone');
      if (!this.callback && !own) throw new ConnectError(400, 'no_callback', 'This server has no public https address a sign-in could come back to');
      if (!own) Object.assign(out, { device: String(device), redirect: this.callback });
    }
    this.log(`extensions: ${cid} sign-in (${b.way})`);
    return shapeExtension(await this.client.call('POST', `/v1/ext/${id(cid)}/signin`, out, { timeoutMs: SLOW_MS }));
  }

  async login (cid) {
    return shapeSignin(await this.client.call('GET', `/v1/ext/${id(cid)}/signin`));
  }

  async cancel (cid) {
    const out = shapeSignin(await this.client.call('DELETE', `/v1/ext/${id(cid)}/signin`));
    this.log(`extensions: ${cid} sign-in cancelled`);
    return out;
  }

  async input (cid, body) {
    id(cid);
    const values = checkValues(plainObject(body) ? body.values : undefined);
    if (!values) throw new ConnectError(400, 'bad_request', 'Send what the sign-in asks for');
    this.log(`extensions: ${cid} sign-in input`);
    return shapeExtension(await this.client.call('POST', `/v1/ext/${id(cid)}/signin/input`, { values }, { timeoutMs: SLOW_MS }));
  }

  async setup (cid, check) {
    if (!RUN.test(String(check))) throw new ConnectError(404, 'unknown', 'No such check');
    // the check's own answer: done with what it found, or failed with why (a check that says nothing is not passed)
    const r = await this.client.call('POST', `/v1/ext/${id(cid)}/signin/setup/${check}`, {}, { timeoutMs: SLOW_MS });
    const o = shapeOutcome(r);
    if (!o) throw new ConnectError(502, 'connector_error', 'The check gave no answer. Try again in a minute.');
    return { ok: o.state === 'done', ...o };
  }

  async removeAccount (cid, label) {
    if (!LABEL.test(String(label))) throw new ConnectError(404, 'unknown', 'No such account');
    const out = shapeExtension(await this.client.call('DELETE', `/v1/ext/${id(cid)}/accounts/${label}`, undefined, { timeoutMs: SLOW_MS }));
    this.log(`extensions: ${cid} account ${label} removed`);
    return out;
  }

  async run (cid, run) {
    if (!RUN.test(String(run))) throw new ConnectError(404, 'unknown', 'No such run');
    const r = await this.client.call('POST', `/v1/ext/${id(cid)}/run/${run}`, {});
    this.log(`extensions: ${cid} run ${run}`);
    return { ok: true, ...outcomeFields(r) };     // queued or running, since when; the run's `now` follows it to its end
  }
}

/** [method, path, what it does] of every route registerExtensions adds (each is the owner's). */
export const EXTENSION_ROUTES = [
  ['get', '/api/v1/connect/ext/:id', (x, req) => x.one(req.params.id)],
  ['put', '/api/v1/connect/ext/:id', (x, req) => x.change(req.params.id, req.body)],
  ['post', '/api/v1/connect/ext/:id/signin', (x, req) => x.signin(req.params.id, req.body, req.device.id)],
  ['get', '/api/v1/connect/ext/:id/signin', (x, req) => x.login(req.params.id)],
  ['delete', '/api/v1/connect/ext/:id/signin', (x, req) => x.cancel(req.params.id)],
  ['post', '/api/v1/connect/ext/:id/signin/input', (x, req) => x.input(req.params.id, req.body)],
  ['post', '/api/v1/connect/ext/:id/signin/setup/:check', (x, req) => x.setup(req.params.id, req.params.check)],
  ['delete', '/api/v1/connect/ext/:id/accounts/:label', (x, req) => x.removeAccount(req.params.id, req.params.label)],
  ['post', '/api/v1/connect/ext/:id/run/:run', (x, req) => x.run(req.params.id, req.params.run)],
];

/** /api/v1/connect/ext/… for the owner's signed-in devices (user 1); 501 without a connector. */
export function registerExtensions (api, extensions) {
  const run = (fn) => async (req, reply) => {
    reply.header('cache-control', 'no-store');
    try {
      if (!extensions?.enabled) throw new ConnectError(501, 'not_enabled', 'Connections are not set up on this server');
      if (req.device.user_id !== 1) throw new ConnectError(403, 'owner_only', 'Only the owner can connect accounts');
      return await fn(extensions, req);
    } catch (e) {
      if (!(e instanceof ConnectError)) throw e;
      return reply.code(e.status).send({ error: e.message, code: e.code, ...e.extra });
    }
  };
  for (const [method, path, fn] of EXTENSION_ROUTES) api[method](path, { bodyLimit: 16 * 1024 }, run(fn));
}
